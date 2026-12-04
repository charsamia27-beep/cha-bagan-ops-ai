"""A small in-process stand-in for Collector + Prometheus + Loki + Tempo, used by the contract tests.

It speaks the same HTTP shapes the live adapters expect from the real backends:
  Collector  POST /v1/metrics|/v1/traces|/v1/logs   (OTLP/HTTP JSON)
  Prometheus GET /api/v1/query (range selector -> matrix with raw samples), /api/v1/query_exemplars
  Loki       GET /loki/api/v1/query_range  (attributes flattened to underscores, as Loki does)
  Tempo      GET /api/search, /api/traces/<id>  (span ids base64-encoded, kinds as SPAN_KIND_* strings)
It is NOT a replacement for the real stack - it lets CI check the adapters' parsing and the ACL.
"""
import base64
import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KIND = {1: "SPAN_KIND_INTERNAL", 2: "SPAN_KIND_SERVER", 3: "SPAN_KIND_CLIENT"}


def _v(x):
    for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if k in (x or {}):
            return x[k]
    return None


class FakeStack:
    def __init__(self, drop_error_span_of_first_trace=False):
        self.metrics = {}      # key -> {"labels": {...}, "samples": [(t, v)]}
        self.logs = []         # (ts_ns, line, labels)
        self.spans = {}        # trace_id hex -> [ (resource, scope, span) ]
        self.drop = drop_error_span_of_first_trace
        self.down = False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()

    # ------------------------------------------------------------ ingest (what the Collector would do)
    def ingest(self, path, body):
        if path == "/v1/metrics":
            for rm in body["resourceMetrics"]:
                job = next((_v(a["value"]) for a in rm["resource"]["attributes"] if a["key"] == "service.name"), None)
                for sm in rm["scopeMetrics"]:
                    for m in sm["metrics"]:
                        pts = (m.get("sum") or m.get("gauge"))["dataPoints"]
                        for p in pts:
                            labels = {a["key"]: _v(a["value"]) for a in p["attributes"]}
                            labels["__name__"] = m["name"]
                            if job:
                                labels["job"] = job
                            key = json.dumps(labels, sort_keys=True)
                            self.metrics.setdefault(key, {"labels": labels, "samples": []})["samples"].append(
                                (int(p["timeUnixNano"]) / 1e9, p["asDouble"]))
        elif path == "/v1/logs":
            for rl in body["resourceLogs"]:
                r = {a["key"]: _v(a["value"]) for a in rl["resource"]["attributes"]}
                for sl in rl["scopeLogs"]:
                    for lr in sl["logRecords"]:
                        labels = {"service_name": r.get("service.name", "unknown")}
                        for k, v in r.items():
                            if k != "service.name":
                                labels[re.sub(r"[^\w]", "_", k)] = v
                        for a in lr.get("attributes", []):
                            labels[re.sub(r"[^\w]", "_", a["key"])] = _v(a["value"])
                        if lr.get("severityText"):
                            labels["severity_text"] = lr["severityText"]
                        if lr.get("traceId"):
                            labels["trace_id"] = lr["traceId"]
                        self.logs.append((lr["timeUnixNano"], _v(lr["body"]), labels))
        elif path == "/v1/traces":
            first = None
            for rs in body["resourceSpans"]:
                for ss in rs["scopeSpans"]:
                    for sp in ss["spans"]:
                        if self.drop and (sp.get("status") or {}).get("code") == 2 and sp["kind"] == 3:
                            first = first or sp["traceId"]
                            if sp["traceId"] == first:
                                continue          # simulate a split sampler losing part of an error trace
                        self.spans.setdefault(sp["traceId"], []).append((rs["resource"], ss.get("scope", {}), sp))

    # ------------------------------------------------------------ query APIs
    @staticmethod
    def _match(labels, matchers):
        for k, op, v in matchers:
            have = labels.get(k, "")
            if op == "=" and have != v:
                return False
            if op == "=~" and not re.fullmatch(v, have):
                return False
        return True

    def prom_query(self, q, t):
        inc = re.fullmatch(r'sum\(increase\(([a-zA-Z_:][\w:]*)\{(.*)\}\[(\d+)([smhd])\]\)\)', q)
        if inc:
            name, body = inc.group(1), inc.group(2)
            mins = int(inc.group(3)) * {"s": 1 / 60, "m": 1, "h": 60, "d": 1440}[inc.group(4)]
            matchers = re.findall(r'(\w+)(=~|=)"([^"]*)"', body)
            total = 0.0
            for s in self.metrics.values():
                if s["labels"].get("__name__") != name or not self._match(s["labels"], matchers):
                    continue
                pts = sorted(x for x in s["samples"] if t - mins * 60 < x[0] <= t)
                if len(pts) >= 2:
                    total += max(0.0, pts[-1][1] - pts[0][1])
            return {"status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [t, str(total)]}]}}
        m = re.fullmatch(r'\{chabagan_scenario="([^"]+)"\}\[(\d+)s\]', q)
        if not m:
            return {"status": "success", "data": {"resultType": "vector", "result": []}}
        sid, span = m.group(1), int(m.group(2))
        res = []
        for s in self.metrics.values():
            if s["labels"].get("chabagan_scenario") != sid:
                continue
            vals = [[ts, str(v)] for ts, v in s["samples"] if t - span < ts <= t]
            res.append({"metric": s["labels"], "values": vals})
        return {"status": "success", "data": {"resultType": "matrix", "result": res}}

    def loki_query(self, q):
        m = re.search(r'chabagan_scenario="([^"]+)"', q)
        sid = m.group(1) if m else None
        streams = {}
        for ts, line, labels in self.logs:
            if sid and labels.get("chabagan_scenario") != sid:
                continue
            key = json.dumps(labels, sort_keys=True)
            streams.setdefault(key, {"stream": labels, "values": []})["values"].append([ts, line])
        return {"status": "success", "data": {"resultType": "streams", "result": list(streams.values())}}

    def tempo_search(self, q):
        m = re.search(r'resource\.chabagan\.scenario = "([^"]+)"', q)
        sid = m.group(1) if m else None
        out = []
        for tid, items in self.spans.items():
            if any(_v(a["value"]) == sid for r, _, _ in items for a in r["attributes"] if a["key"] == "chabagan.scenario"):
                out.append({"traceID": tid})
        return {"traces": out}

    def tempo_trace(self, tid):
        batches = {}
        for r, scope, sp in self.spans.get(tid, []):
            key = json.dumps(r, sort_keys=True)
            b = batches.setdefault(key, {"resource": r, "scopeSpans": [{"scope": scope, "spans": []}]})
            sp = dict(sp)
            for k in ("traceId", "spanId", "parentSpanId"):
                if sp.get(k):
                    sp[k] = base64.b64encode(bytes.fromhex(sp[k])).decode()
            sp["kind"] = KIND.get(sp.get("kind"), sp.get("kind"))
            b["scopeSpans"][0]["spans"].append(sp)
        return {"batches": list(batches.values())}

    def _handler(self):
        stack = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj, code=200):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                if stack.down:
                    return self._send({"error": "down"}, 503)
                n = int(self.headers.get("Content-Length") or 0)
                stack.ingest(self.path, json.loads(self.rfile.read(n) or b"{}"))
                self._send({})

            def do_GET(self):
                if stack.down:
                    return self._send({"error": "down"}, 503)
                path, _, qs = self.path.partition("?")
                q = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items()}
                if path == "/api/v1/query":
                    return self._send(stack.prom_query(q["query"], float(q.get("time", 0))))
                if path == "/api/v1/query_exemplars":
                    return self._send({"status": "success", "data": []})
                if path == "/loki/api/v1/query_range":
                    return self._send(stack.loki_query(q["query"]))
                if path == "/api/search":
                    return self._send(stack.tempo_search(q.get("q", "")))
                if path.startswith("/api/traces/"):
                    return self._send(stack.tempo_trace(path.rsplit("/", 1)[1]))
                self._send({"error": "no route"}, 404)
        return H
