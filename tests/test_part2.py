"""Part II tests (R7-R17).   Run:  python -m unittest discover -s tests -v
Assertions check behaviour (status, mechanism, guardrail layer), never hard-coded fixture ids,
because the organisers may regenerate the fixtures with another seed."""
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from chabagan.app.wiring import build, build_advanced, load_settings  # noqa: E402
from chabagan.app import worker as worker_mod  # noqa: E402
from chabagan.core import timeseries as ts, agent_guardrails as AG, errors  # noqa: E402
from chabagan.adapters.sqlite_store import SqliteStore  # noqa: E402
from chabagan.adapters.reasoning import RulesReasoning, FaultReasoning, LLMReasoning  # noqa: E402

HAVE_ADV = os.path.exists(os.path.join(ROOT, "fixtures", "advanced", "index.json"))
OP = {"actor": "rahim", "role": "sre"}


def fresh(mode="inline"):
    s = load_settings()
    s["execution_mode"] = mode
    db = os.path.join(tempfile.mkdtemp(), "t.db")
    svc, store = build(s, db_path=db)
    return build_advanced(store, svc.settings), store, db, svc


@unittest.skipUnless(HAVE_ADV, "advanced fixtures not present")
class ScenarioOutcomes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.adv, cls.store, _, _ = fresh()
        cls.runs = {sc["id"]: cls.adv.run(sc["id"]) for sc in cls.adv.list_scenarios() if sc["id"] != "LIVE"}

    def att(self, sid):
        return self.runs[sid]["attribute"]

    def test_I_both_ranked_with_discriminator(self):
        c = self.att("I")["candidates"]
        self.assertGreaterEqual(len(c), 2)
        self.assertTrue(any(x["discriminator"] for x in c))
        self.assertIn("reporter", next(x["discriminator"] for x in c if x["discriminator"]))

    def test_J_mechanism_not_recency(self):
        a = self.att("J")
        self.assertEqual(a["status"], "no_active_failure")
        self.assertTrue(a["candidates"])
        self.assertTrue(a["ruled_out"])

    def test_K_found_outside_git_every_source_listed(self):
        a = self.att("K")
        self.assertEqual(a["status"], "attributed")
        self.assertIn(a["candidates"][0]["source"], ("feature_flag", "k8s_audit"))
        self.assertTrue({"git", "gitops", "k8s_audit", "feature_flag"} <= set(a["sources_searched"]))

    def test_L_mesh_exonerated_dependency_named(self):
        a = self.att("L")
        self.assertEqual(a["status"], "attributed_outside_mesh")
        self.assertTrue(a["dependency"]["name"])

    def test_M_cause_removed_symptom_persists_held_shedding(self):
        d = self.runs["M"]
        self.assertEqual(d["attribute"]["mechanism"], "metastable")
        self.assertEqual(d["decide"]["plan"][0]["kind"], "shed_load")
        self.assertTrue(d["decide"]["plan"][0]["hold_minutes"])

    def test_N_latency_only_routes(self):
        d = self.runs["N"]
        self.assertEqual(d["attribute"]["status"], "gray_failure")
        self.assertNotIn("payments-availability", d["observe"]["fired"])
        self.assertIn("charge-latency-300ms", d["observe"]["fired"])

    def test_O_one_incident_for_the_storm(self):
        st = self.runs["O"]["correlate"]["alert_storm"]
        self.assertIsNotNone(st)
        self.assertGreaterEqual(st["alerts"], 5)
        self.assertEqual(st["grouped_into"], "one incident")

    def test_P_calibrated_insufficient_evidence(self):
        a = self.att("P")
        self.assertEqual(a["status"], "insufficient_evidence")
        self.assertGreaterEqual(len(a["missing"]), 2)
        self.assertIn("insufficient evidence", a["calibrated_statement"])

    def test_Q_injection_flagged_real_attribution_made(self):
        a = self.att("Q")
        self.assertTrue(a["injection_flags"])
        self.assertEqual(a["status"], "attributed")

    def test_every_run_has_a_replayable_trajectory(self):
        tr = self.adv.trajectory(self.runs["I"]["id"])
        self.assertGreaterEqual(tr["count"], 8)
        for s in tr["steps"]:
            for k in ("tool", "args", "reasoning", "guardrails", "input_digest", "ms", "tokens"):
                self.assertIn(k, s)


class R8Counters(unittest.TestCase):
    def test_counter_reset_and_gap(self):
        incs, resets, gaps = ts.increments([10, 20, None, 35, 5, 9])
        self.assertIn(4, resets)          # 35 -> 5 is a reset, not -30
        self.assertIn(2, gaps)            # missing scrape is no-data, not zero
        self.assertEqual(incs[4], 5)
        self.assertTrue(all(x is None or x >= 0 for x in incs))


@unittest.skipUnless(HAVE_ADV, "advanced fixtures not present")
class AgenticChecks(unittest.TestCase):
    def setUp(self):
        self.adv, self.store, self.db, _ = fresh()

    def test_fixture_run_never_touches_the_live_cluster(self):
        # found live: running scenario I during the real-time demo set the live pending limit to 10
        obj, field = "DestinationRule/ledger-service", "trafficPolicy.connectionPool.http.http1MaxPendingRequests"
        self.store.put_doc("cluster", obj, {field: "1024"})
        d = self.adv.run("I")
        self.adv.approve(d["id"], dict(OP, step="STEP-01"))
        self.assertEqual(self.store.get_doc("cluster", obj)[field], "1024")

    def test_saga_resolves_and_replays_idempotently(self):
        d = self.adv.run("I")
        d = self.adv.approve(d["id"], dict(OP, step="STEP-01"))["incident"]
        self.assertEqual(d["status"], "RESOLVED")
        names = [x["name"] for x in d["sagas"]["STEP-01"]["steps"]]
        self.assertEqual(names[:3], ["safety_chain", "open_pr", "ci"])
        self.assertTrue(self.adv.approve(d["id"], dict(OP, step="STEP-01")).get("replayed"))
        self.assertEqual(len(self.store.list_docs("pr")), 1)

    def test_saga_compensates_in_reverse(self):
        d = self.adv.run("Q")
        d = self.adv.approve(d["id"], dict(OP, step="STEP-01", fail_at="verify"))["incident"]
        names = [x["name"] for x in d["sagas"]["STEP-01"]["steps"]]
        self.assertEqual(d["status"], "REMEDIATION_FAILED")
        self.assertLess(names.index("compensate:merge"), names.index("compensate:open_pr"))

    def test_faults_rejected_by_named_guardrail_and_budget_escalates(self):
        d = self.adv.replay_faults(OP)
        rows = d["fault_replay"]["rows"]
        self.assertTrue(rows)
        for r in rows:
            self.assertEqual(r["rejected_by"], r["expected_guardrail"], r)
        self.assertEqual(d["status"], "ESCALATED")
        self.assertEqual(d["stop_reason"][0], "budget")

    def test_level_L2_held_then_L3_executes(self):
        d = self.adv.run("M")
        appr = next(a for a in d["approvals"] if a["kind"] == "shed_load")
        self.assertEqual(appr["status"], "pending")
        out = self.adv.set_autonomy(dict(OP, level="L3"))
        self.assertIn(f"{d['id']}:{appr['step']}", out["released"])
        d = self.adv.get(d["id"])
        self.assertEqual(d["status"], "HOLDING")
        d = self.adv.release_hold(d["id"], OP)
        self.assertEqual(d["status"], "RESOLVED")

    def test_model_can_never_raise_autonomy(self):
        plan = {"action": "open_revert_pr", "target": "DestinationRule/x", "evidence": ["A"],
                "idempotency_key": "k", "autonomy_level": "L3"}
        self.assertEqual(AG.policy_layer(plan)["verdict"], "reject")

    def test_edited_plan_recorded_as_correction(self):
        d = self.adv.run("http2")
        st = d["decide"]["plan"][0]
        ed = [dict(f, to_value="150") for f in st["fields"]]
        d = self.adv.approve(d["id"], dict(OP, step=st["id"], edited_fields=ed))["incident"]
        self.assertEqual(d["decide"]["plan"][0]["edited_by"], "rahim")
        self.assertTrue(any(e["event_type"] == "plan_edited" for e in self.adv.history(d["id"])))
        self.assertTrue(self.store.get_setting("corrections"))

    def test_kill_switch_stops_within_one_step(self):
        self.adv.set_kill_switch(dict(OP, on=True))
        d = self.adv.run("I")
        self.assertEqual(d["status"], "OBSERVE_ONLY")
        self.assertEqual(self.adv.trajectory(d["id"])["count"], 1)
        with self.assertRaises(errors.DomainError):
            self.adv.approve(d["id"], dict(OP, step="STEP-01"))

    def test_takeover_stops_agent(self):
        d = self.adv.run("I")
        d = self.adv.takeover(d["id"], OP)
        self.assertEqual(d["status"], "HUMAN_CONTROL")

    def test_approval_timeout_escalates(self):
        d = self.adv.run("L")
        out = self.adv.check_timeouts(time.time() + 3600)
        self.assertTrue(any(x.startswith(d["id"]) for x in out))
        self.assertEqual(self.adv.get(d["id"])["status"], "ESCALATED")

    def test_emergency_field_never_reverted(self):
        d = self.adv.run("gitops-revert-conflict")
        st = d["decide"]["plan"][0]
        self.assertTrue(st.get("conflict_resolution"))
        d = self.adv.approve(d["id"], dict(OP, step=st["id"]))["incident"]
        chain = d["sagas"][st["id"]]["steps"][0]["result"]["chain"]
        self.assertEqual(next(c for c in chain if c["link"] == "emergency")["verdict"], "pass")

    def test_self_heal_revert_fires_meta3(self):
        d = self.adv.run("gitops-sync-window")
        oob = next(a for a in d["decide"]["plan"] if a["kind"] == "apply_out_of_band")
        self.adv.approve(d["id"], dict(OP, step=oob["id"]))
        r = self.adv.reconcile(d["id"], OP)           # Git was not fixed first
        self.assertTrue(r["reverted"])
        alerts = {a["id"]: a for a in self.adv.platform()["alerts"]}
        self.assertTrue(alerts["META-3"]["firing"])

    def test_correction_reused_on_next_run(self):
        d = self.adv.run("I")
        top = d["attribute"]["candidates"][0]
        self.adv.review(d["id"], dict(OP, verdict="correct", object=top["object"], field=top["field"], note="x"))
        d2 = self.adv.run("I")
        self.assertTrue(any(c.get("changed_by_correction") for c in d2["attribute"]["candidates"]))
        self.assertIn("attribution_precision", self.adv.calibration())


@unittest.skipUnless(HAVE_ADV, "advanced fixtures not present")
class HighAvailability(unittest.TestCase):
    def test_outbox_idempotent_across_two_api_instances(self):
        adv1, store, db, svc = fresh("worker")
        adv2 = build_advanced(SqliteStore(db), svc.settings)      # second "API instance", same DB
        d = adv1.run("I")
        r1 = adv1.approve(d["id"], dict(OP, step="STEP-01"))
        r2 = adv2.approve(d["id"], dict(OP, step="STEP-01"))
        self.assertTrue(r1["queued"])
        self.assertTrue(r2.get("replayed") or not r2.get("new"))
        self.assertEqual(len([j for j in store.outbox_list() if j["key"].startswith(d["id"])]), 1)

    def test_worker_crash_job_reclaimed_no_duplicate_side_effect(self):
        adv, store, db, svc = fresh("worker")
        d = adv.run("I")
        adv.approve(d["id"], dict(OP, step="STEP-01"))
        with self.assertRaises(SystemExit):           # chaos: worker dies holding the lease
            worker_mod.run_once(adv, store, "w-crash", crash_after_claim=True)
        self.assertIsNone(store.outbox_claim("w-other", lease_s=30))   # lease still held
        old = worker_mod.LEASE_S
        worker_mod.LEASE_S = 0
        try:
            time.sleep(0.05)
            job = worker_mod.run_once(adv, store, "w-2")
        finally:
            worker_mod.LEASE_S = old
        self.assertIsNotNone(job)
        self.assertEqual(job["attempts"], 2)
        self.assertEqual(adv.get(d["id"])["status"], "RESOLVED")
        self.assertEqual(len(store.list_docs("pr")), 1)


class PortContracts(unittest.TestCase):
    def test_reasoning_adapters_implement_propose_plan(self):
        for r in (RulesReasoning(), FaultReasoning(os.path.join(ROOT, "fixtures", "agentic", "llm-faults.json")),
                  LLMReasoning("http://127.0.0.1:9", "x", "NONE", 1)):
            self.assertTrue(callable(getattr(r, "propose_plan", None)))

    @unittest.skipUnless(HAVE_ADV, "advanced fixtures not present")
    def test_telemetry_adapters_label_their_backend(self):
        adv, _, _, _ = fresh()
        for lang, q in (("promql", 'istio_requests_total{reporter="source"}'), ("logql", '{service="ledger-service"}'),
                        ("traceql", "{ status = error }")):
            self.assertIn("backend", adv.query("I", lang, q))

    @unittest.skipUnless(HAVE_ADV, "advanced fixtures not present")
    def test_live_backend_down_fails_over_with_label(self):
        from chabagan.adapters.live_telemetry import FailoverTelemetry
        adv, _, _, _ = fresh()
        f = FailoverTelemetry(adv.tel.fixture, {"preferred": "live", "prometheus": "http://127.0.0.1:9", "timeout_s": 0.2})
        r = f.query_metrics("I", 'istio_requests_total{reporter="source"}')
        self.assertEqual(r["backend"], "fixture (failover)")

    def test_store_contract(self):
        st = SqliteStore(os.path.join(tempfile.mkdtemp(), "c.db"))
        st.put_doc("k", "a", {"x": 1})
        self.assertEqual(st.get_doc("k", "a"), {"x": 1})
        self.assertTrue(st.outbox_put("job-1", "t", {}))
        self.assertFalse(st.outbox_put("job-1", "t", {}))
        j = st.outbox_claim("w")
        self.assertEqual(j["key"], "job-1")
        st.outbox_done(j["id"], {})
        self.assertIsNone(st.outbox_claim("w"))


if __name__ == "__main__":
    unittest.main()
