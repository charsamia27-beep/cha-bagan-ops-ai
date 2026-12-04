"""Live-adapter contract tests and chaos tests (R7, R9, R13, Section 19).
The fake stack speaks the Prometheus/Loki/Tempo/Collector HTTP shapes; with Docker running, the same
adapters talk to the real stack (stack/docker-compose.yml) - see EVIDENCE.md for what was run where."""
import importlib.util
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from chabagan.app.wiring import build, build_advanced, load_settings  # noqa: E402
from chabagan.adapters.otlp_export import OtlpExporter  # noqa: E402
from chabagan.adapters.reasoning import BreakerReasoning, RulesReasoning  # noqa: E402
from fake_stack import FakeStack  # noqa: E402

HAVE_ADV = os.path.exists(os.path.join(ROOT, "fixtures", "advanced", "index.json"))
OP = {"actor": "rahim", "role": "sre"}

spec = importlib.util.spec_from_file_location("live_load", os.path.join(ROOT, "tools", "live_load.py"))
live_load = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live_load)


def service(backend_url=None, preferred="fixture", **extra):
    s = load_settings()
    s["telemetry_backend"] = dict(s["telemetry_backend"], preferred=preferred, timeout_s=2, cache_s=0, **extra)
    if backend_url:
        s["telemetry_backend"].update(prometheus=backend_url, loki=backend_url, tempo=backend_url, collector=backend_url)
    svc, store = build(s, db_path=os.path.join(tempfile.mkdtemp(), "t.db"))
    return build_advanced(store, lambda: s), store


def outcome(d):
    a = d["attribute"]
    top = (a.get("candidates") or [{}])[0]
    return (d["status"], a["status"], a["mechanism"], top.get("object"), top.get("field"))


@unittest.skipUnless(HAVE_ADV, "advanced fixtures not present")
class LiveAdapters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = FakeStack()
        fx = live_load.AdvancedFixtureTelemetry(ROOT, live_load.DIRS)
        for sid in ("I", "M", "P", "N"):
            live_load.load_one(fx, sid, cls.stack.url)

    @classmethod
    def tearDownClass(cls):
        cls.stack.stop()

    def test_same_incident_same_answer_after_swapping_to_live(self):
        """Swap live: configuration only, same incident, same attribution."""
        fixture_adv, _ = service()
        live_adv, _ = service(self.stack.url, preferred="live")
        for sid in ("I", "M", "P", "N"):
            f, l = fixture_adv.run(sid), live_adv.run(sid)
            self.assertEqual(outcome(f), outcome(l), sid)
            self.assertTrue(l["sources"]["metrics"].startswith("prometheus"), l["sources"])
            self.assertTrue(l["sources"]["logs"].startswith("loki"), l["sources"])
            self.assertTrue(l["sources"]["traces"].startswith("tempo"), l["sources"])

    def test_one_port_swapped_alone(self):
        adv, _ = service(self.stack.url, preferred="fixture", metrics="live")
        d = adv.run("I")
        self.assertTrue(d["sources"]["metrics"].startswith("prometheus"))
        self.assertEqual(d["sources"]["logs"], "fixture")

    def test_acl_translates_tempo_base64_ids_and_loki_names(self):
        adv, _ = service(self.stack.url, preferred="live")
        scn = adv.tel.load("I")
        fx = adv.tel.fixture.load("I")
        self.assertEqual({s["span_id"] for s in scn["spans"]}, {s["span_id"] for s in fx["spans"]})
        self.assertEqual(sorted(l["body"] for l in scn["logs"]), sorted(l["body"] for l in fx["logs"]))
        self.assertEqual(scn["pipeline_check"]["partial"], 0)

    def test_scoped_queries_hit_the_backend(self):
        adv, _ = service(self.stack.url, preferred="live")
        r = adv.query("I", "promql", 'sum(increase(istio_requests_total{response_flags="UO"}[5m]))')
        self.assertEqual(r["backend"], "prometheus")
        self.assertIn('chabagan_scenario="I"', r["sent_to_backend"])

    def test_split_sampler_noticed(self):
        st = FakeStack(drop_error_span_of_first_trace=True)
        try:
            live_load.load_one(live_load.AdvancedFixtureTelemetry(ROOT, live_load.DIRS), "I", st.url)
            adv, _ = service(st.url, preferred="live")
            chk = adv.tel.load("I")["pipeline_check"]
            self.assertGreaterEqual(chk["partial"], 1)
            self.assertIn("split tail sampler", chk["fault"])
        finally:
            st.stop()

    def test_backend_down_fails_over_labelled_without_mixing(self):
        st = FakeStack()
        st.down = True
        try:
            adv, _ = service(st.url, preferred="live")
            d = adv.run("I")
            for sig in ("metrics", "logs", "traces"):
                self.assertTrue(d["sources"][sig].startswith("fixture (failover"), d["sources"])
            self.assertEqual(outcome(d), outcome(service()[0].run("I")))
            self.assertTrue(adv.platform()["degraded"]["degraded"])
        finally:
            st.stop()

    def test_broken_traceparent_noticed(self):
        st = FakeStack()
        try:
            live_load.load_one(live_load.AdvancedFixtureTelemetry(ROOT, live_load.DIRS), "I", st.url,
                               broken_traceparent=True)
            adv, _ = service(st.url, preferred="live")
            d = adv.run("I")
            faults = [f["fault"] for f in d["correlate"]["join"]["pipeline_faults"]]
            self.assertIn("broken traceparent", faults)
        finally:
            st.stop()


class ChaosCollectorAndLLM(unittest.TestCase):
    def test_collector_outage_spans_queued_and_sent_once(self):
        st = FakeStack()
        try:
            ex = OtlpExporter(st.url, start_thread=False)
            st.down = True
            for i in range(5):
                ex.export("a" * 32, f"stage-{i}", "stage", 1.0, 2.0, True, {})
            self.assertFalse(ex.flush_once())
            self.assertEqual(ex.status()["queued"]["traces"], 5)
            self.assertGreater(ex.status()["collector_down_for_s"] + 1, 0)
            st.down = False
            self.assertTrue(ex.flush_once())
            self.assertEqual(ex.sent, 5)
            self.assertTrue(ex.flush_once())          # nothing left: no duplicate send
            self.assertEqual(ex.sent, 5)
            self.assertEqual(sum(len(v) for v in st.spans.values()), 5)
        finally:
            st.stop()

    def test_llm_down_mid_incident_breaker_falls_back_no_action_lost(self):
        class DeadLLM(RulesReasoning):
            name = "llm:dead"

            def propose_plan(self, context):
                raise ConnectionError("LLM adapter killed")
        rules = RulesReasoning()
        br = BreakerReasoning(DeadLLM(), rules, failures=1, reset_s=60)
        s = load_settings()
        svc, store = build(s, db_path=os.path.join(tempfile.mkdtemp(), "t.db"))
        adv = build_advanced(store, lambda: s, reasoning=br)
        adv.meta.attach(telemetry=adv.tel, reasoning=br)
        d = adv.run("I")
        self.assertEqual(br.breaker.state, "open")
        self.assertIn("fallback", d["proposal"]["decisions"][0]["reason"] + br.name)
        d = adv.approve(d["id"], dict(OP, step="STEP-01"))["incident"]
        self.assertEqual(d["status"], "RESOLVED")
        self.assertEqual(len(store.list_docs("pr")), 1)
        self.assertTrue(any("LLM" in r for r in adv.platform()["degraded"]["reasons"]))


if __name__ == "__main__":
    unittest.main()
