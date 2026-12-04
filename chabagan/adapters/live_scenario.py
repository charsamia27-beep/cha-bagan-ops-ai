"""PERSON 1 - the LIVE scenario source (real-time incident).

A replayed fixture carries its own window, context and change history. The LIVE scenario has none of
that on disk: its window is "the last 6 hours up to now", its change history is what really happened
on this platform (the change events recorded when someone pushed a config change), and its counters,
logs and traces are read from Prometheus, Loki and Tempo by the live adapter - where the traffic
simulator (app/simulator.py) is sending them through the OpenTelemetry Collector right now.
"""
import datetime
import time

LIVE = "LIVE"
CONTEXT = {"mesh_mode": "sidecar", "protocol": "HTTP/1.1",
           "controllers": [{"name": "argocd", "app": "infra-mesh", "path": "infra/mesh", "auto_sync": True,
                            "self_heal": False}],
           "proxy_stats_matcher": {"inclusionRegexps": [".*upstream_cx_.*", ".*upstream_rq_pending.*",
                                                        ".*upstream_rq_retry.*", ".*upstream_rq_active.*",
                                                        ".*outlier_detection.*"]}}
TZ = datetime.timezone(datetime.timedelta(hours=6))   # Asia/Dhaka (BST), like the fixtures


def iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, TZ).isoformat(timespec="seconds")


class LiveScenarioSource:
    def __init__(self, store, hours=6):
        self.store, self.hours = store, hours

    def item(self):
        return {"id": LIVE, "title": "Real-time incident (live traffic through the Collector)",
                "requirement": "R7-R17 end to end", "source": "live"}

    def changes(self):
        return (self.store.get_doc("live", "changes") or {"events": []})["events"]

    def skeleton(self):
        end = int(time.time() // 60 * 60)
        start = end - self.hours * 3600
        raw = {"scenario": LIVE, "title": self.item()["title"],
               "window": {"start": iso(start), "end": iso(end), "step_seconds": 60,
                          "points": self.hours * 60 + 1},
               "context": CONTEXT, "notes": ["live: counters, logs and traces read from Prometheus, Loki and Tempo now"],
               "counters": [], "otlp": {"traces": {"resourceSpans": []}, "logs": {"resourceLogs": []}},
               "change_events": self.changes()}
        return self.item(), raw
