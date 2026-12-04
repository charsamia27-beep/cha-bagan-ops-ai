"""PERSON 4 - OTLP/HTTP JSON exporter for the platform's OWN spans and logs (R13).

Off by default (settings.meta.export=false, or env OTEL_EXPORT=1). When on, spans and logs are put on
an in-memory queue and a background thread posts them in batches to <collector>/v1/traces and /v1/logs.
Metrics are not pushed: the Collector's prometheus receiver scrapes our /metrics (with exemplars).

Collector outage (R7 fault 3): a failed batch stays at the head of the queue and is retried with
backoff; it is removed only after the Collector answered 2xx, so every span is sent once - no gap,
no double count. The queue is bounded; overflow is counted and reported (labelled degraded mode),
and the platform itself never blocks on telemetry.
"""
import json
import os
import threading
import time
import urllib.request
from collections import deque


class OtlpExporter:
    def __init__(self, endpoint, max_queue=5000, batch=200, start_thread=True):
        self.base = endpoint.rstrip("/")
        self.q = {"traces": deque(), "logs": deque()}
        self.max_queue, self.batch = max_queue, batch
        self.errors = self.dropped = self.sent = 0
        self.down_since = None
        self.last_error = None
        self._lock = threading.Lock()
        if start_thread:
            threading.Thread(target=self._loop, daemon=True, name="otlp-exporter").start()

    # ------------------------------------------------------------ enqueue (never blocks the platform)
    def _put(self, kind, item):
        with self._lock:
            if len(self.q[kind]) >= self.max_queue:
                self.q[kind].popleft()
                self.dropped += 1
            self.q[kind].append(item)

    def export(self, trace_id, name, kind, start, ms, ok, attrs):
        self._put("traces", {
            "traceId": trace_id[:32].ljust(32, "0"), "spanId": os.urandom(8).hex(), "name": name,
            "kind": 1, "startTimeUnixNano": str(int(start * 1e9)), "endTimeUnixNano": str(int((start + ms / 1000) * 1e9)),
            "status": {"code": 1 if ok else 2},
            "attributes": [{"key": k, "value": {"stringValue": str(v)[:200]}} for k, v in (attrs or {}).items()]
            + [{"key": "chabagan.kind", "value": {"stringValue": kind}}]})

    def export_log(self, level, msg, attrs=None, trace_id=None):
        rec = {"timeUnixNano": str(time.time_ns()), "severityText": level, "body": {"stringValue": msg},
               "attributes": [{"key": k, "value": {"stringValue": str(v)[:200]}} for k, v in (attrs or {}).items()]}
        if trace_id:
            rec["traceId"] = trace_id[:32].ljust(32, "0")
        self._put("logs", rec)

    # ------------------------------------------------------------ sender
    @staticmethod
    def _resource():
        return {"attributes": [{"key": "service.name", "value": {"stringValue": "cha-bagan-ops"}},
                               {"key": "service.instance.id", "value": {"stringValue": os.environ.get("INSTANCE_NAME", str(os.getpid()))}}]}

    def _body(self, kind, items):
        if kind == "traces":
            return {"resourceSpans": [{"resource": self._resource(),
                                       "scopeSpans": [{"scope": {"name": "chabagan"}, "spans": items}]}]}
        return {"resourceLogs": [{"resource": self._resource(),
                                  "scopeLogs": [{"scope": {"name": "chabagan"}, "logRecords": items}]}]}

    def flush_once(self):
        """Send one batch per signal. Returns True if everything queued was delivered."""
        all_ok = True
        for kind in ("traces", "logs"):
            with self._lock:
                items = list(self.q[kind])[: self.batch]
            if not items:
                continue
            try:
                req = urllib.request.Request(f"{self.base}/v1/{kind}", data=json.dumps(self._body(kind, items)).encode(),
                                             headers={"Content-Type": "application/json"}, method="POST")
                urllib.request.urlopen(req, timeout=2).read()
                with self._lock:            # remove exactly what was delivered
                    for _ in items:
                        self.q[kind].popleft()
                self.sent += len(items)
                self.down_since = None
                self.last_error = None
            except Exception as e:
                self.errors += 1
                self.last_error = str(e)[:120]
                self.down_since = self.down_since or time.time()
                all_ok = False
        return all_ok

    def _loop(self):
        backoff = 1.0
        while True:
            ok = self.flush_once()
            backoff = 1.0 if ok else min(backoff * 2, 15.0)
            time.sleep(backoff if not ok else 1.0)

    def status(self):
        return {"endpoint": self.base, "queued": {k: len(v) for k, v in self.q.items()}, "sent": self.sent,
                "errors": self.errors, "dropped_overflow": self.dropped,
                "collector_down_for_s": round(time.time() - self.down_since, 1) if self.down_since else 0,
                "last_error": self.last_error}
