"""Real-time incident, end to end, on a fake clock and the HTTP fake of Collector+Prometheus+Loki+Tempo:
traffic healthy -> bad Git change pushed and synced -> errors in live telemetry -> watcher opens the
incident by itself -> agent attributes the pushed commit -> human approves the revert PR -> saga merges
and syncs -> traffic recovers -> watcher measures recovery and resolves. Nothing is replayed."""
import os
import sys
import tempfile
import time as _time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from chabagan.app.wiring import build, build_advanced, load_settings  # noqa: E402
from chabagan.app import simulator as simmod, live as livemod  # noqa: E402
from chabagan.adapters import live_scenario as lsmod  # noqa: E402
from chabagan.core import advanced_service as asmod  # noqa: E402
from fake_stack import FakeStack  # noqa: E402


class FakeClock:
    def __init__(self, start):
        self.t = start

    def time(self):
        return self.t

    def time_ns(self):
        return int(self.t * 1e9)

    def sleep(self, s):
        self.t += s

    def strftime(self, *a):
        return _time.strftime(*a)

    def gmtime(self, *a):
        return _time.gmtime(*a)


class RealTimeIncident(unittest.TestCase):
    def test_end_to_end_real_time(self):
        clock = FakeClock(_time.time() - 3 * 3600)
        for mod in (simmod, livemod, lsmod, asmod):
            mod.time = clock
        stack = FakeStack()
        try:
            s = load_settings()
            s["telemetry_backend"] = dict(s["telemetry_backend"], preferred="live", prometheus=stack.url, loki=stack.url,
                                          tempo=stack.url, collector=stack.url, cache_s=0)
            svc, store = build(s, db_path=os.path.join(tempfile.mkdtemp(), "rt.db"))
            adv = build_advanced(store, lambda: s)
            ctl = livemod.LiveControl(adv, store, lambda: s, "api-test")
            ctl.ensure_seed()
            sim = simmod.Simulator(store, stack.url)
            for _ in range(90):                       # 15 healthy minutes
                sim.tick()
                clock.sleep(10)
            self.assertTrue(ctl.watch_once().startswith("quiet"))
            st = ctl.inject({"value": "1", "author": "farhana.akter@kolapata.example"})
            for _ in range(18):                       # 3 minutes of real failures
                sim.tick()
                clock.sleep(10)
            msg = ctl.watch_once()
            self.assertTrue(msg.startswith("opened"), msg)
            d = adv.get(ctl._state()["incident"])
            self.assertEqual(d["status"], "AWAITING_APPROVAL", (d["attribute"].get("status"), d["attribute"].get("reason"), d["attribute"].get("calibrated_statement"), [(c.get("change"), c.get("sha")) for c in d["attribute"].get("candidates", [])], [(r["change"], r["reason"]) for r in d["attribute"].get("ruled_out", [])]))
            top = d["attribute"]["candidates"][0]
            self.assertEqual(top["sha"], st["change"]["sha"])          # the commit that was really pushed
            self.assertEqual(d["attribute"]["mechanism"], "pool_overflow")
            self.assertIn("live", d["sources"]["metrics"])
            d = adv.approve(d["id"], {"step": "STEP-01", "actor": "rahim", "role": "sre"})["incident"]
            self.assertEqual(d["status"], "VERIFYING")
            self.assertEqual(store.get_doc("cluster", livemod.OBJ)[livemod.FIELD], "1024")
            for _ in range(18):                       # traffic after the merge + sync
                sim.tick()
                clock.sleep(10)
            msg = ctl.watch_once()
            self.assertTrue(msg.startswith("resolved"), msg)
            d = adv.get(d["id"])
            self.assertEqual(d["status"], "RESOLVED")
            self.assertTrue(d["verify"]["measured"]["error_ratio_2m"] <= 0.001)
            stt = ctl._state()
            self.assertGreater(stt["mttr_s"], stt["mttd_s"])
            status = ctl.status()
            self.assertTrue(status["timeline"])
            self.assertGreater(status["impact"]["failed_payments"], 0)
            self.assertEqual(len(status["map"]["edges"]), 4)
            ans = adv.ask(d["id"], {"question": "what caused this?", "actor": "rahim"})
            self.assertIn(st["change"]["sha"], ans["answer"])

            # second fault type, same live loop: kubectl drift (no Git commit) -> re-sync from Git, not a revert PR
            for _ in range(25):                       # let the first outage leave the window (CALM_S)
                sim.tick()
                clock.sleep(10)
            st2 = ctl.inject({"value": "2", "kind": "kubectl", "author": "nadia.islam@kolapata.example"})
            for _ in range(18):
                sim.tick()
                clock.sleep(10)
            msg = ctl.watch_once()
            self.assertTrue(msg.startswith("opened"), msg)
            d2 = adv.get(ctl._state()["incident"])
            self.assertEqual(d2["attribute"]["candidates"][0]["source"], "k8s_audit")
            self.assertEqual(d2["decide"]["plan"][0]["kind"], "sync_gitops")
            self.assertTrue(d2["memory"])                       # it remembers the first live incident
            self.assertEqual(d2["memory"][0]["id"], d["id"])
            d2 = adv.approve(d2["id"], {"step": d2["decide"]["plan"][0]["id"], "actor": "rahim", "role": "sre"})["incident"]
            self.assertEqual(store.get_doc("cluster", livemod.OBJ)[livemod.FIELD], "1024")
            for _ in range(18):
                sim.tick()
                clock.sleep(10)
            self.assertTrue(ctl.watch_once().startswith("resolved"))
            self.assertIn("wait", ctl.inject({"value": "3"})["error"])      # too soon: would merge with the last outage
            for _ in range(25):
                sim.tick()
                clock.sleep(10)

            # demo reset during an outage: the 2 m window still holds failures, but the watcher must not page
            # again on a cause that was just reverted (that incident would find nothing to blame)
            ctl.inject({"value": "3"})
            for _ in range(18):
                sim.tick()
                clock.sleep(10)
            self.assertTrue(ctl.watch_once().startswith("opened"))
            ctl.reset({"actor": "rafi"})
            for _ in range(3):
                sim.tick()
                clock.sleep(10)
            msg = ctl.watch_once()
            self.assertTrue(msg.startswith("draining"), msg)
            for _ in range(18):
                sim.tick()
                clock.sleep(10)
            msg = ctl.watch_once()
            self.assertTrue(msg.startswith("quiet"), msg)
        finally:
            stack.stop()
            for mod in (simmod, livemod, lsmod, asmod):
                mod.time = _time


if __name__ == "__main__":
    unittest.main()
