"""Run:  python -m unittest discover -s tests -v
Standard library only. Uses the demo fixtures (or the real ones if present)."""
import ast
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from chabagan.app.wiring import build, load_settings  # noqa: E402
from chabagan.core import errors  # noqa: E402


def fresh(reasoning=None, fixture_dirs=None):
    s = load_settings()
    if reasoning:
        s["reasoning"]["adapter"] = reasoning
    if fixture_dirs:
        s["fixture_dirs"] = fixture_dirs
    db = os.path.join(tempfile.mkdtemp(), "t.db")
    return build(s, db_path=db)


class ArchitectureTest(unittest.TestCase):
    def test_core_imports_no_adapter_or_framework(self):
        banned = ("chabagan.adapters", "chabagan.app", "sqlite3", "urllib", "http", "requests", "socket")
        core = os.path.join(ROOT, "chabagan", "core")
        for fn in os.listdir(core):
            if not fn.endswith(".py"):
                continue
            tree = ast.parse(open(os.path.join(core, fn), encoding="utf-8").read())
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for n in names:
                    self.assertFalse(n.startswith(banned), f"core/{fn} imports {n}")


class ScenarioTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.svc, cls.store = fresh(fixture_dirs=["demo_fixtures"])
        cls.inc = {s["id"]: cls.svc.run_scenario(s["id"]) for s in cls.svc.list_scenarios()}

    def test_A_attributes_object_field_values_commit(self):
        a = self.inc["A"]
        c = a["attribution"]["cause"]
        self.assertEqual(c["object"], "DestinationRule/ledger-service")
        self.assertIn("maxConnections", c["field"])
        self.assertEqual((c["previous_value"], c["current_value"]), ("200", "20"))
        self.assertEqual(a["severity"], "SEV-1")
        self.assertEqual(a["status"], "AWAITING_APPROVAL")  # human changed it 4 min ago
        self.assertTrue(a["attribution"]["ruled_out"])
        kinds = {e["kind"] for e in a["attribution"]["evidence"]}
        self.assertTrue({"metric", "log", "span"} <= kinds)

    def test_B_canary_excluded_no_page(self):
        b = self.inc["B"]
        self.assertAlmostEqual(b["indicator"]["error_rate"], 181 / 25920, places=4)
        self.assertFalse(b["ladder"]["pages"])
        self.assertEqual(b["severity"], "SEV-2")
        canary = next(e for e in b["indicator"]["exclusions"] if e["rule"] == "canary")
        self.assertEqual(canary["removed"], 4080)

    def test_C_shed_counted_separately(self):
        c = self.inc["C"]
        shed = next(e for e in c["indicator"]["exclusions"] if e["rule"] == "mesh_rejected")
        self.assertEqual(shed["removed"], 9000)
        self.assertLess(c["indicator"]["error_rate"], 0.01)

    def test_D_amplification(self):
        d = self.inc["D"]["indicator"]
        self.assertAlmostEqual(d["error_rate"], 0.04, places=3)
        self.assertAlmostEqual(d["internal"]["attempts_per_failed_request"], 3.0, places=2)

    def test_E_pod_named_sev2(self):
        e = self.inc["E"]
        self.assertEqual(e["severity"], "SEV-2")
        self.assertTrue(e["attribution"]["cause"]["object"].startswith("Pod/"))

    def test_F_recent_human_emergency_not_executed(self):
        f = self.inc["F"]
        self.assertEqual(f["status"], "AWAITING_APPROVAL")
        guards = {v["guard"] for v in f["plan"]["evaluations"]["ACT-001"]["blocking"]}
        self.assertTrue({"human_recency", "emergency_pattern"} <= guards)
        with self.assertRaises(errors.RecentHumanChange):
            self.svc.execute(f["id"], {"action_id": "ACT-001", "actor": "auto-agent", "idempotency_key": "k-f"})

    def test_G_self_heal_refused_and_escalated(self):
        g = self.inc["G"]
        self.assertEqual(g["status"], "ESCALATED")
        self.assertEqual(g["plan"]["evaluations"]["ACT-001"]["decision"], "refused")

    def test_H_failed_remediation_escalates_no_loop(self):
        h = self.inc["H"]
        self.assertEqual(h["status"], "ESCALATED")
        self.assertEqual(h["verification_failures"], 1)
        self.assertIn("evidence_bundle", h)


class WorkflowTest(unittest.TestCase):
    def test_approve_execute_replay_verify_close(self):
        svc, store = fresh(fixture_dirs=["demo_fixtures"])
        inc = svc.run_scenario("A")
        iid = inc["id"]
        with self.assertRaises(errors.VerificationRequired):
            svc.close(iid, {"actor": "rafi", "role": "sre"})
        with self.assertRaises(errors.Forbidden):
            svc.approve(iid, {"action_id": "ACT-001", "decision": "approve", "actor": "x", "role": "manager"})
        svc.approve(iid, {"action_id": "ACT-001", "decision": "approve", "actor": "rafi", "role": "sre",
                          "rationale": "author confirmed it was a mistake"})
        r1 = svc.execute(iid, {"action_id": "ACT-001", "actor": "rafi", "role": "sre", "idempotency_key": "rb-1"})
        self.assertFalse(r1["replayed"])
        r2 = svc.execute(iid, {"action_id": "ACT-001", "actor": "rafi", "role": "sre", "idempotency_key": "rb-1"})
        self.assertTrue(r2["replayed"])
        inc = store.get_incident(iid)
        self.assertEqual(len(inc["executions"]), 1)  # one effect, two records
        types = [e["event_type"] for e in store.events_for(iid)]
        self.assertIn("action_replayed", types)
        self.assertEqual(inc["status"], "VERIFYING")
        self.assertTrue(inc["verification"]["recovered"])
        inc = svc.close(iid, {"actor": "rafi", "role": "sre", "note": "pool restored"})
        self.assertEqual(inc["status"], "RESOLVED")
        self.assertIn("error_budget_consumed_fraction", inc["closure"])

    def test_slo_change_recomputes_without_reingest(self):
        svc, store = fresh(fixture_dirs=["demo_fixtures"])
        inc = svc.run_scenario("B")
        burn_999 = inc["ladder"]["single_window_burn"]
        svc.update_settings({"objective": 0.99}, "judge")
        after = store.get_incident(inc["id"])
        self.assertAlmostEqual(after["ladder"]["single_window_burn"], burn_999 / 10, places=3)

    def test_invalid_transition_and_unknown_ids(self):
        svc, _ = fresh(fixture_dirs=["demo_fixtures"])
        inc = svc.run_scenario("A")
        with self.assertRaises(errors.NotFound):
            svc.execute("INC-999", {"action_id": "ACT-001", "actor": "a", "idempotency_key": "k"})
        with self.assertRaises(errors.NotFound):
            svc.execute(inc["id"], {"action_id": "ACT-404", "actor": "a", "idempotency_key": "k"})
        with self.assertRaises(errors.InvalidTransition):
            svc.verify(inc["id"], {})

    def test_ai_fault_adapter_rejected_and_falls_back(self):
        svc, _ = fresh(reasoning="fault", fixture_dirs=["demo_fixtures"])
        inc = svc.run_scenario("A")
        self.assertEqual(inc["ai"]["status"], "fallback_rules")
        self.assertTrue(any("unknown log id" in r for r in inc["ai"]["rejections"]))
        self.assertEqual(inc["attribution"]["cause"]["current_value"], "20")


class SeedTest(unittest.TestCase):
    def test_other_seed_same_outcomes(self):
        out = tempfile.mkdtemp()
        subprocess.check_call([sys.executable, os.path.join(ROOT, "tools", "make_demo_fixtures.py"),
                               "--seed", "991", "--out", out], stdout=subprocess.DEVNULL)
        svc, _ = fresh(fixture_dirs=[os.path.relpath(out, ROOT)])
        self.assertEqual(svc.run_scenario("A")["attribution"]["cause"]["change_event"], "a41f9c2")
        self.assertEqual(svc.run_scenario("G")["status"], "ESCALATED")


if __name__ == "__main__":
    unittest.main()
