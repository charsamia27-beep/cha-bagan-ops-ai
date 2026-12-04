"""PERSON 4 - Kolapata Pay traffic simulator (the "production" the platform watches in real time).

A separate process, like a real service. Every few seconds it:
  1. reads the LIVE mesh config from the shared store (what GitOps last applied to the cluster),
  2. serves simulated payment traffic payments-api -> ledger-service through Envoy-like proxies:
     when DestinationRule/ledger-service http1MaxPendingRequests is too small for the load, the
     CALLER's sidecar rejects requests (503, response_flags=UO, reporter=source) and the pending
     overflow counter grows - exactly the mechanism the platform must find,
  3. sends cumulative counters, traces and logs as OTLP to the real OpenTelemetry Collector
     (chabagan_scenario="LIVE"), which writes them to Prometheus, Tempo and Loki.
Nothing here knows about incidents. When the platform's revert PR is merged and synced, the config in
the store changes and the errors stop on the next tick - recovery is real, not simulated.

Run:  python -m chabagan.app.simulator        (needs the Docker stack: stack/docker-compose.yml)
"""
import json
import os
import random
import sys
import time
import urllib.request

from chabagan.app.wiring import build, load_settings

OBJ = "DestinationRule/ledger-service"
FIELD = "trafficPolicy.connectionPool.http.http1MaxPendingRequests"
DECLARED = "1024"
CLUSTER = "outbound|8080||ledger-service.payments.svc.cluster.local"
RPS = float(os.environ.get("SIM_RPS", "50"))          # charge requests per second through payments-api
TICK = float(os.environ.get("SIM_TICK_S", "10"))
PEAK_PENDING = 50                                     # pending requests the ledger pool must absorb at peak

SERIES = [  # (name, labels, kind)
    ("istio_requests_total", {"reporter": "destination", "destination_service": "payments-api", "response_code": "200", "response_flags": "-"}, "good"),
    ("istio_requests_total", {"reporter": "destination", "destination_service": "payments-api", "response_code": "500", "response_flags": "-"}, "base_err"),
    ("istio_requests_total", {"reporter": "source", "source_workload": "payments-api", "destination_service": "ledger-service", "response_code": "503", "response_flags": "UO"}, "uo"),
    ("istio_requests_total", {"reporter": "source", "source_workload": "payments-api", "destination_service": "ledger-service", "response_code": "503", "response_flags": "UH"}, "zero"),
    ("istio_requests_total", {"reporter": "source", "source_workload": "payments-api", "destination_service": "ledger-service", "response_code": "503", "response_flags": "-"}, "zero"),
    ("istio_requests_total", {"reporter": "destination", "destination_service": "ledger-service", "response_code": "503", "response_flags": "-"}, "zero"),
    ("payments_requests_total", {"merchant": "M-1007", "outcome": "success"}, "m_ok"),
    ("payments_requests_total", {"merchant": "M-1007", "outcome": "error"}, "m_err"),
    ("istio_requests_total", {"reporter": "destination", "destination_service": "payments-api", "route": "/v1/payments/payout", "response_code": "200"}, "payout"),
    ("istio_requests_total", {"reporter": "destination", "destination_service": "payments-api", "route": "/v1/payments/payout", "response_code": "503"}, "zero"),
    ("envoy_cluster_upstream_cx_overflow", {"cluster": CLUSTER, "workload": "payments-api"}, "cx_over"),
    ("envoy_cluster_upstream_rq_pending_overflow", {"cluster": CLUSTER, "workload": "payments-api"}, "uo"),
    ("envoy_cluster_upstream_rq_active_overflow", {"cluster": CLUSTER, "workload": "payments-api"}, "zero"),
    ("envoy_cluster_outlier_detection_ejections_active", {"cluster": CLUSTER, "workload": "payments-api"}, "gauge0"),
    ("istio_request_duration_milliseconds_bucket", {"reporter": "destination", "destination_service": "payments-api", "route": "/v1/payments/charge", "le": "100"}, "b100"),
    ("istio_request_duration_milliseconds_bucket", {"reporter": "destination", "destination_service": "payments-api", "route": "/v1/payments/charge", "le": "300"}, "b300"),
    ("istio_request_duration_milliseconds_bucket", {"reporter": "destination", "destination_service": "payments-api", "route": "/v1/payments/charge", "le": "1000"}, "b1000"),
    ("istio_request_duration_milliseconds_bucket", {"reporter": "destination", "destination_service": "payments-api", "route": "/v1/payments/charge", "le": "+Inf"}, "all"),
    ("istio_request_duration_milliseconds_count", {"reporter": "destination", "destination_service": "payments-api", "route": "/v1/payments/charge"}, "all"),
]


def sattr(k, v):
    return {"key": k, "value": {"stringValue": str(v)}}


def iattr(k, v):
    return {"key": k, "value": {"intValue": str(v)}}


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status


def fail_fraction(limit):
    """Share of calls the caller's sidecar rejects when the pending queue is smaller than the peak load."""
    try:
        limit = int(float(limit))
    except (TypeError, ValueError):
        limit = int(DECLARED)
    if limit >= PEAK_PENDING:
        return 0.0
    return 0.3 * (PEAK_PENDING - limit) / PEAK_PENDING


class Simulator:
    def __init__(self, store, collector):
        self.store, self.collector = store, collector.rstrip("/")
        self.start_ns = time.time_ns()
        self.cum = [0.0] * len(SERIES)
        self.sent = 0

    def limit(self):
        doc = self.store.get_doc("cluster", OBJ) or {}
        if FIELD not in doc:                         # first start: the cluster holds what Git declares
            doc[FIELD] = DECLARED
            self.store.put_doc("cluster", OBJ, doc)
        return doc[FIELD]

    def tick(self):
        lim = self.limit()
        n = max(1, int(random.gauss(RPS * TICK, RPS * TICK * 0.03)))
        ff = fail_fraction(lim)
        fails = int(round(n * ff * random.uniform(0.9, 1.1)))
        base_err = 1 if random.random() < n * 0.0002 else 0
        inc = {"good": n - fails - base_err, "base_err": base_err, "uo": fails, "zero": 0,
               "m_ok": int(n * 0.03) - int(fails * 0.03), "m_err": int(fails * 0.03), "payout": max(1, int(TICK * 0.25)),
               "cx_over": int(fails * 1.1), "b100": int(n * 0.94), "b300": int(n * 0.99), "b1000": int(n * 0.998),
               "all": n}
        now = time.time_ns()
        metrics = []
        for i, (name, labels, kind) in enumerate(SERIES):
            attrs = [sattr(k, v) for k, v in labels.items()] + [sattr("chabagan_scenario", "LIVE")]
            if kind == "gauge0":
                metrics.append({"name": name, "gauge": {"dataPoints": [{"attributes": attrs, "timeUnixNano": str(now), "asDouble": 0.0}]}})
                continue
            self.cum[i] += inc.get(kind, 0)
            metrics.append({"name": name, "sum": {"aggregationTemporality": 2, "isMonotonic": True, "dataPoints": [
                {"attributes": attrs, "startTimeUnixNano": str(self.start_ns), "timeUnixNano": str(now), "asDouble": self.cum[i]}]}})
        res = {"attributes": [sattr("service.name", "kolapata-mesh"), sattr("chabagan.scenario", "LIVE")]}
        post(self.collector + "/v1/metrics", {"resourceMetrics": [{"resource": res, "scopeMetrics": [{"scope": {"name": "kolapata-sim"}, "metrics": metrics}]}]})
        self._traces_and_logs(now, min(fails, 4), 1)
        self.store.put_doc("live", "simulator", {"at": time.time(), "limit": lim, "requests": n, "fails": fails,
                                                 "fail_fraction": round(ff, 4), "pid": os.getpid()})
        self.sent += 1
        return n, fails, lim

    def _traces_and_logs(self, now, n_fail, n_ok):
        api, ledger, logs = [], [], []
        for k in range(n_fail + n_ok):
            failed = k < n_fail
            tid, root, kyc, cl = os.urandom(16).hex(), os.urandom(8).hex(), os.urandom(8).hex(), os.urandom(8).hex()
            t0 = now - random.randint(0, int(TICK * 1e9))
            ms = lambda x: str(t0 + int(x * 1e6))
            api.append({"traceId": tid, "spanId": root, "parentSpanId": "", "name": "POST /v1/payments/charge", "kind": 2,
                        "startTimeUnixNano": ms(0), "endTimeUnixNano": ms(35 if failed else 60),
                        "status": {"code": 2 if failed else 0},
                        "attributes": [sattr("http.route", "/v1/payments/charge"), iattr("http.response.status_code", 503 if failed else 200)]})
            api.append({"traceId": tid, "spanId": kyc, "parentSpanId": root, "name": "kyc-service", "kind": 3,
                        "startTimeUnixNano": ms(1), "endTimeUnixNano": ms(9), "status": {"code": 0},
                        "attributes": [sattr("server.address", "kyc-service"), sattr("response_flags", "-"), iattr("http.response.status_code", 200)]})
            api.append({"traceId": tid, "spanId": cl, "parentSpanId": root, "name": "ledger-service", "kind": 3,
                        "startTimeUnixNano": ms(10), "endTimeUnixNano": ms(11 if failed else 50),
                        "status": {"code": 2 if failed else 0},
                        "attributes": [sattr("server.address", "ledger-service"), sattr("upstream_cluster", CLUSTER),
                                       sattr("response_flags", "UO" if failed else "-"), iattr("http.response.status_code", 503 if failed else 200)]})
            if not failed:          # an overflowed request never reaches the ledger: no SERVER span there
                ledger.append({"traceId": tid, "spanId": os.urandom(8).hex(), "parentSpanId": cl, "name": "POST /ledger/entries",
                               "kind": 2, "startTimeUnixNano": ms(12), "endTimeUnixNano": ms(48), "status": {"code": 0},
                               "attributes": [sattr("http.route", "/ledger/entries"), iattr("http.response.status_code", 200)]})
            else:
                logs.append({"timeUnixNano": ms(11), "severityText": "WARN", "traceId": tid,
                             "body": {"stringValue": "upstream connect error or disconnect/reset before headers. reset reason: overflow"},
                             "attributes": [sattr("upstream_cluster", CLUSTER)]})
        rs = lambda svc, spans: {"resource": {"attributes": [sattr("service.name", svc), sattr("chabagan.scenario", "LIVE")]},
                                 "scopeSpans": [{"scope": {"name": "kolapata-sim"}, "spans": spans}]}
        post(self.collector + "/v1/traces", {"resourceSpans": [rs("payments-api", api)] + ([rs("ledger-service", ledger)] if ledger else [])})
        if logs:
            post(self.collector + "/v1/logs", {"resourceLogs": [{"resource": {"attributes": [sattr("service.name", "payments-api"), sattr("chabagan.scenario", "LIVE")]},
                                                                 "scopeLogs": [{"scope": {"name": "kolapata-sim"}, "logRecords": logs}]}]})


def main():
    s = load_settings()
    _, store = build(s)
    collector = s.get("telemetry_backend", {}).get("collector", "http://localhost:4318")
    sim = Simulator(store, collector)
    print(f"Kolapata Pay simulator -> {collector}  ({RPS:.0f} req/s, tick {TICK:.0f}s). Ctrl+C to stop.")
    while True:
        t = time.time()
        try:
            n, fails, lim = sim.tick()
            print(f"{time.strftime('%H:%M:%S')}  {OBJ} {FIELD.split('.')[-1]}={lim:>5}  requests={n:5d}  "
                  f"503 UO={fails:4d}  ({100.0 * fails / n:4.1f}%)")
        except Exception as e:
            print(f"{time.strftime('%H:%M:%S')}  send failed: {str(e)[:120]} (is the Docker stack up?)")
        time.sleep(max(0.5, TICK - (time.time() - t)))


if __name__ == "__main__":
    sys.exit(main())
