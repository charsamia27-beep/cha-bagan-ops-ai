"""PERSON 1 - live telemetry adapters (R7/R9): Prometheus, Loki and Tempo behind the same ports
as the fixture adapter. Swap by configuration only (settings.telemetry_backend or env
TELEMETRY_BACKEND / METRICS_BACKEND / LOGS_BACKEND / TRACES_BACKEND).

How the data gets there (R7): `python tools/live_load.py all` sends every scenario's metrics, traces
and logs as OTLP to the real OpenTelemetry Collector (stack/otel-collector.yaml). The Collector writes
metrics to Prometheus (remote write), traces to Tempo and logs to Loki. Every data point carries the
attribute chabagan_scenario so several scenarios can live in one stack.

`load(sid)` rebuilds the scenario from the live backends, one signal at a time, and runs it through the
SAME Anti-Corruption Layer as the fixture (`AdvancedFixtureTelemetry.normalise`). Each signal is
labelled with where it came from. When a backend is down (circuit breaker open) that signal - and only
that signal - comes from the stored fixture, labelled "fixture (failover: ...)": never a mix inside one
signal, so nothing is double-counted.

Tempo returns span/trace ids base64-encoded and Loki flattens attribute names (db.system ->
db_system): both are translated back here, at the boundary.
"""
import base64
import math
import binascii
import copy
import json
import re
import time
import urllib.parse
import urllib.request

from chabagan.core.ports import MetricsQueryPort, LogQueryPort, TraceQueryPort, ChangeEventPort

SCN_LABEL = "chabagan_scenario"
KIND_NUM = {"SPAN_KIND_INTERNAL": 1, "SPAN_KIND_SERVER": 2, "SPAN_KIND_CLIENT": 3, "SPAN_KIND_PRODUCER": 4,
            "SPAN_KIND_CONSUMER": 5}
LOKI_META = {"service_name", SCN_LABEL, "severity_text", "severity_number", "trace_id", "span_id", "detected_level",
             "observed_timestamp", "flags", "scope_name", "deployment_environment", "level"}


class CircuitBreaker:
    """Closed -> open after N failures -> half-open after reset_s (one trial call)."""

    def __init__(self, name, failures=2, reset_s=20):
        self.name, self.failures, self.reset_s = name, failures, reset_s
        self.count, self.opened_at, self.last_error = 0, None, None

    def allow(self):
        return self.opened_at is None or time.time() - self.opened_at > self.reset_s

    def ok(self):
        self.count, self.opened_at, self.last_error = 0, None, None

    def fail(self, err):
        self.count += 1
        self.last_error = str(err)[:160]
        if self.count >= self.failures:
            self.opened_at = time.time()

    @property
    def state(self):
        if self.opened_at is None:
            return "closed"
        return "half-open" if time.time() - self.opened_at > self.reset_s else "open"


def http_get(url, timeout):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def hexid(v):
    """Tempo JSON carries ids base64-encoded; OTLP/HTTP JSON uses hex. Normalise to hex."""
    if not v:
        return v
    if re.fullmatch(r"[0-9a-fA-F]{16}|[0-9a-fA-F]{32}", v):
        return v.lower()
    try:
        return binascii.hexlify(base64.b64decode(v)).decode()
    except (binascii.Error, ValueError):
        return v


def scope_promql(q, sid):
    """Add the scenario matcher to every selector, so one stack can hold all scenarios."""
    out, n = re.subn(r'([a-zA-Z_:][\w:]*)\{', lambda m: f'{m.group(1)}{{{SCN_LABEL}="{sid}",', q)
    out = out.replace(",}", "}")
    if n == 0:
        out = re.sub(r'\b([a-zA-Z_:][\w:]*)\b(?!\s*\()', lambda m: f'{m.group(1)}{{{SCN_LABEL}="{sid}"}}', q, count=1)
    return out


def scope_logql(q, sid):
    q = re.sub(r'\bservice\s*=', "service_name=", q)
    m = re.match(r"\s*(\{[^}]*\})(.*)$", q)
    if not m:
        return q
    return f'{m.group(1)}{m.group(2)} | {SCN_LABEL}="{sid}"'


def scope_traceql(q, sid):
    q = q.strip()
    cond = f'resource.chabagan.scenario = "{sid}"'
    if q.startswith("{") and q.endswith("}"):
        inner = q[1:-1].strip()
        return "{ " + (inner + " && " if inner else "") + cond + " }"
    return "{ " + cond + " }"


class LiveTelemetry(MetricsQueryPort, LogQueryPort, TraceQueryPort, ChangeEventPort):
    """Per-signal router: each of metrics/logs/traces is 'live' or 'fixture' by configuration."""

    def __init__(self, fixture, cfg):
        self.fixture = fixture
        cfg = cfg or {}
        pref = cfg.get("preferred", "fixture")
        self.mode = {k: cfg.get(k, pref) for k in ("metrics", "logs", "traces")}
        self.urls = {"metrics": cfg.get("prometheus", "http://localhost:9090").rstrip("/"),
                     "logs": cfg.get("loki", "http://localhost:3100").rstrip("/"),
                     "traces": cfg.get("tempo", "http://localhost:3200").rstrip("/")}
        self.collector = cfg.get("collector", "http://localhost:4318").rstrip("/")
        self.timeout = cfg.get("timeout_s", 3)
        self.breakers = {k: CircuitBreaker(k, cfg.get("breaker_failures", 2), cfg.get("breaker_reset_s", 20))
                         for k in ("metrics", "logs", "traces")}
        self.cache_s = cfg.get("cache_s", 15)
        self._cache = {}
        self.name = "+".join(f"{k}:{v}" for k, v in self.mode.items())
        self._live_q = False
        self.live_source = None     # LiveScenarioSource, attached by wiring (the real-time scenario)

    # ------------------------------------------------------------ catalogue + changes (fixture/git source)
    def list(self):
        items = list(self.fixture.list())
        if self.live_source:
            items = [self.live_source.item()] + items
        return items

    def _is_live(self, sid):
        return self.live_source is not None and str(sid).upper() == "LIVE"

    def _window(self, sid):
        """(start_epoch, end_epoch) of a scenario - the live one moves with the clock."""
        from chabagan.core.timeutil import parse_iso
        if self._is_live(sid):
            w = self.live_source.skeleton()[1]["window"]
        else:
            w = self.fixture.raw(sid)[1]["window"]
        return parse_iso(w["start"]), parse_iso(w["end"])

    def load_live(self):
        """The real-time scenario: every signal MUST come from the live backends (there is nothing stored)."""
        it, raw = self.live_source.skeleton()
        live = copy.deepcopy(raw)
        sources = {"changes": "platform change log (git commits + gitops syncs recorded live)"}
        for sig, fetch in (("metrics", self._fetch_metrics), ("logs", self._fetch_logs), ("traces", self._fetch_traces)):
            try:
                fetch("LIVE", raw, live)
                self.breakers[sig].ok()
                sources[sig] = {"metrics": "prometheus", "logs": "loki", "traces": "tempo"}[sig] + " (live, real time)"
            except Exception as e:
                self.breakers[sig].fail(e)
                if sig == "metrics":
                    raise RuntimeError(f"live metrics unavailable ({str(e)[:120]}): is the Docker stack up and the "
                                       "simulator running?")
                sources[sig] = f"unavailable ({str(e)[:80]}) - incident continues without it (labelled)"
        scn = self.fixture.normalise(it, live)
        scn["sources"] = sources
        return scn

    def list_changes(self, sid):
        if self._is_live(sid):
            return self.load(sid)["changes"]
        return self.fixture.list_changes(sid)

    def any_live(self):
        return any(v == "live" for v in self.mode.values())

    # ------------------------------------------------------------ load one scenario
    def load(self, sid):
        if self._is_live(sid):
            return self.load_live()
        if not self.any_live():
            return self.fixture.load(sid)
        hit = self._cache.get(sid)
        if hit and time.time() - hit[0] < self.cache_s:
            return hit[1]
        it, raw = self.fixture.raw(sid)
        live = copy.deepcopy(raw)
        sources = {"changes": "fixture (git/gitops/audit/flag records)"}
        for sig, fetch in (("metrics", self._fetch_metrics), ("logs", self._fetch_logs), ("traces", self._fetch_traces)):
            if self.mode[sig] != "live":
                sources[sig] = "fixture"
                continue
            if not self.breakers[sig].allow():
                sources[sig] = f"fixture (failover: {sig} breaker open - {self.breakers[sig].last_error})"
                continue
            try:
                fetch(sid, raw, live)
                self.breakers[sig].ok()
                sources[sig] = {"metrics": "prometheus", "logs": "loki", "traces": "tempo"}[sig] + " (live, via the Collector)"
            except Exception as e:          # this signal only falls back; others stay live
                self.breakers[sig].fail(e)
                self._restore(sig, raw, live)
                sources[sig] = f"fixture (failover: {str(e)[:100]})"
        scn = self.fixture.normalise(it, live)
        scn["sources"] = sources
        if self.mode["traces"] == "live" and sources["traces"].startswith("tempo"):
            scn["pipeline_check"] = self.trace_completeness(raw, live)
        self._cache[sid] = (time.time(), scn)
        return scn

    @staticmethod
    def trace_completeness(raw, live):
        """Pipeline accounting (R7): tail sampling keeps EVERY error trace whole. Compare what the replay sent
        with what Tempo returned: an error trace with spans missing means one trace was sampled by two
        Collector replicas (split tail sampler)."""
        def count(doc):
            per, err = {}, set()
            for rs in doc.get("otlp", {}).get("traces", {}).get("resourceSpans", []):
                for ss in rs.get("scopeSpans", []):
                    for sp in ss.get("spans", []):
                        tid = hexid(sp["traceId"])
                        per[tid] = per.get(tid, 0) + 1
                        if (sp.get("status") or {}).get("code") in (2, "STATUS_CODE_ERROR"):
                            err.add(tid)
            return per, err
        sent, sent_err = count(raw)
        got, _ = count(live)
        partial = [t for t in sent_err if 0 < got.get(t, 0) < sent[t]]
        missing = [t for t in sent_err if got.get(t, 0) == 0]
        out = {"error_traces_sent": len(sent_err), "complete": len(sent_err) - len(partial) - len(missing),
               "partial": len(partial), "missing": len(missing),
               "spans_sent": sum(sent.values()), "spans_received": sum(got.values())}
        if partial:
            out["fault"] = ("split tail sampler: %d error trace(s) arrived partial - spans of one trace were sampled by "
                            "different Collector replicas; route spans by trace_id (loadbalancing exporter)" % len(partial))
        elif missing:
            out["fault"] = f"{len(missing)} error trace(s) never arrived (Collector outage or still in the decision wait)"
        return out

    @staticmethod
    def _restore(sig, raw, live):
        if sig == "metrics":
            live["counters"] = copy.deepcopy(raw.get("counters", []))
        elif sig == "logs":
            live.setdefault("otlp", {})["logs"] = copy.deepcopy(raw.get("otlp", {}).get("logs", {}))
        else:
            live.setdefault("otlp", {})["traces"] = copy.deepcopy(raw.get("otlp", {}).get("traces", {}))

    # ------------------------------------------------------------ metrics from Prometheus
    def _fetch_metrics(self, sid, raw, live):
        from chabagan.core.timeutil import parse_iso
        w = raw["window"]
        start, end = parse_iso(w["start"]), parse_iso(w["end"])
        step = int(w.get("step_seconds", 60))
        points = len(raw["counters"][0]["values"]) if raw.get("counters") else int((end - start) / step) + 1
        span_s = points * step + step
        q = f'{{{SCN_LABEL}="{sid}"}}[{span_s}s]'
        url = f"{self.urls['metrics']}/api/v1/query?query={urllib.parse.quote(q)}&time={start + (points - 1) * step + 1}"
        d = http_get(url, self.timeout)
        if d.get("status") != "success":
            raise RuntimeError(f"prometheus: {d.get('error', 'query failed')}")
        result = d["data"]["result"]
        if not result:
            raise RuntimeError(f"prometheus has no series for scenario {sid} (run tools/live_load.py {sid})")
        skeleton = raw.get("counters", [])
        out = []
        for r in result:
            m = dict(r["metric"])
            name = m.pop("__name__", None)
            labels = {k: v for k, v in m.items() if k not in (SCN_LABEL, "job", "instance", "otel_scope_name",
                                                              "otel_scope_version")}
            sk = next((c for c in skeleton if c["name"] == name and c.get("labels", {}) == labels), None)
            vals = [None] * points
            for t, v in r.get("values", []):
                # a cumulative sample belongs to the minute it closes: (i-1, i] -> i, so an increase is
                # never dated before the event that caused it (live samples are not minute-aligned)
                i = math.ceil((float(t) - start) / step - 1e-6)
                if 0 <= i < points:
                    vals[i] = float(v)
            out.append({"name": name, "labels": labels, "values": vals,
                        "type": (sk or {}).get("type") or ("gauge" if not re.search(r"(_total|_bucket|_count|_sum)$", name or "") else "counter")})
        live["counters"] = sorted(out, key=lambda c: (c["name"], json.dumps(c["labels"], sort_keys=True)))

    # ------------------------------------------------------------ logs from Loki
    def _fetch_logs(self, sid, raw, live):
        from chabagan.core.timeutil import parse_iso
        lo = int((parse_iso(raw["window"]["start"]) - 3600) * 1e9)
        hi = int((parse_iso(raw["window"]["end"]) + 3600) * 1e9)
        q = f'{{service_name=~".+"}} | {SCN_LABEL}="{sid}"'
        url = (f"{self.urls['logs']}/loki/api/v1/query_range?query={urllib.parse.quote(q)}"
               f"&start={lo}&end={hi}&limit=5000&direction=forward")
        d = http_get(url, self.timeout)
        if d.get("status") != "success":
            raise RuntimeError(f"loki: {d.get('error', 'query failed')}")
        keymap = {}   # ACL: Loki flattens dots to underscores - map back using the names the producer used
        for rl in raw.get("otlp", {}).get("logs", {}).get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                for lr in sl.get("logRecords", []):
                    for a in lr.get("attributes", []):
                        keymap[re.sub(r"[^\w]", "_", a["key"])] = a["key"]
        by_service = {}
        for st in d["data"]["result"]:
            labels = st.get("stream", {})
            svc = labels.get("service_name", "unknown")
            for v in st.get("values", []):
                ts_ns, line = v[0], v[1]
                meta = dict(labels)
                if len(v) > 2 and isinstance(v[2], dict):      # categorised labels response
                    meta.update(v[2].get("structuredMetadata", {}) or {})
                attrs = [{"key": keymap.get(k, k), "value": {"stringValue": str(val)}}
                         for k, val in sorted(meta.items()) if k not in LOKI_META]
                by_service.setdefault(svc, []).append({
                    "timeUnixNano": str(ts_ns), "severityText": meta.get("severity_text") or meta.get("detected_level", "").upper() or None,
                    "body": {"stringValue": line}, "attributes": attrs, "traceId": hexid(meta.get("trace_id")) or None})
        # no lines is a valid answer (a scenario may have no logs) - Loki being unreachable is the failure
        live.setdefault("otlp", {})["logs"] = {"resourceLogs": [
            {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": svc}}]},
             "scopeLogs": [{"scope": {"name": "loki"}, "logRecords": sorted(recs, key=lambda r: int(r["timeUnixNano"]))}]}
            for svc, recs in sorted(by_service.items())]}

    # ------------------------------------------------------------ traces from Tempo
    def _fetch_traces(self, sid, raw, live):
        # tools/live_load.py shifts span times to "now" before sending (Tempo files blocks by ingestion time)
        # and records the shift in the resource attribute chabagan.time_shift_ns; it is undone here (ACL).
        ids = self._tempo_ids(f'{{ resource.chabagan.scenario = "{sid}" }}', limit=150 if sid == "LIVE" else 1000)
        resource_spans = []
        for tid in ids:
            t = http_get(f"{self.urls['traces']}/api/traces/{tid}", self.timeout)
            batches = t.get("batches") or (t.get("trace") or {}).get("resourceSpans") or t.get("resourceSpans") or []
            for b in batches:
                rattrs = {a["key"]: a.get("value", {}) for a in b.get("resource", {}).get("attributes", [])}
                shift_v = rattrs.get("chabagan.time_shift_ns", {})
                shift = int(shift_v.get("intValue") or shift_v.get("stringValue") or 0)
                rs = {"resource": b.get("resource", {}), "scopeSpans": []}
                for ss in b.get("scopeSpans") or b.get("instrumentationLibrarySpans") or []:
                    spans = []
                    for sp in ss.get("spans", []):
                        sp = dict(sp)
                        for k in ("traceId", "spanId", "parentSpanId"):
                            if sp.get(k):
                                sp[k] = hexid(sp[k])
                        if isinstance(sp.get("kind"), str):
                            sp["kind"] = KIND_NUM.get(sp["kind"], sp["kind"])
                        for k in ("startTimeUnixNano", "endTimeUnixNano"):
                            if sp.get(k):
                                sp[k] = str(int(sp[k]) - shift)
                        spans.append(sp)
                    rs["scopeSpans"].append({"scope": ss.get("scope") or ss.get("instrumentationLibrary") or {}, "spans": spans})
                resource_spans.append(rs)
        # an empty result is a valid answer (traces sampled out) - not a failure
        live.setdefault("otlp", {})["traces"] = {"resourceSpans": resource_spans}

    def _tempo_ids(self, q, limit=1000):
        """Tempo answers recent data from the ingester and older data from blocks; a long range can miss traces
        still in the ingester. Ask the short window first, then widen (max 6 days = under Tempo's 168 h cap)."""
        now = int(time.time())
        for back in (6 * 3600, 48 * 3600, 6 * 86400):
            d = http_get(f"{self.urls['traces']}/api/search?q={urllib.parse.quote(q)}&start={now - back}&end={now + 600}"
                         f"&limit={limit}&spss=1000", self.timeout)
            ids = [t.get("traceID") for t in d.get("traces", []) if t.get("traceID")]
            if ids:
                return ids
        return []

    # ------------------------------------------------------------ ad-hoc evidence queries (R9)
    def _route(self, sig, live_fn, fixture_fn):
        if self._live_q:
            return live_fn()
        if self.mode[sig] == "live" and self.breakers[sig].allow():
            try:
                res = live_fn()
                self.breakers[sig].ok()
                return res
            except Exception as e:
                self.breakers[sig].fail(e)
                res = fixture_fn()
                res["backend"] = "fixture (failover)"
                res["failover_reason"] = f"{sig}: {str(e)[:120]}; breaker {self.breakers[sig].state}"
                return res
        res = fixture_fn()
        if self.mode[sig] == "live":
            res["backend"] = "fixture (failover)"
            res["failover_reason"] = f"{sig} breaker {self.breakers[sig].state}: {self.breakers[sig].last_error}"
        return res

    def query_metrics(self, sid, q):
        self._live_q = self._is_live(sid)
        def live():
            _, end = self._window(sid)
            sq = scope_promql(q, sid)
            d = http_get(f"{self.urls['metrics']}/api/v1/query?query={urllib.parse.quote(sq)}"
                         f"&time={end + 1}", self.timeout)
            if d.get("status") != "success":
                raise RuntimeError(d.get("error", "query failed"))
            res = d["data"]["result"]
            val = sum(float(r["value"][1]) for r in res if d["data"]["resultType"] == "vector")
            return {"query": q, "sent_to_backend": sq, "language": "promql", "series": [r["metric"] for r in res],
                    "value": val, "backend": "prometheus", "link": self.prom_link(sq)}
        return self._route("metrics", live, lambda: self.fixture.query_metrics(sid, q))

    def query_logs(self, sid, q):
        self._live_q = self._is_live(sid)
        def live():
            ws, we = self._window(sid)
            sq = scope_logql(q, sid)
            lo, hi = int((ws - 3600) * 1e9), int((we + 3600) * 1e9)
            d = http_get(f"{self.urls['logs']}/loki/api/v1/query_range?query={urllib.parse.quote(sq)}"
                         f"&start={lo}&end={hi}&limit=500", self.timeout)
            if d.get("status") != "success":
                raise RuntimeError(d.get("error", "query failed"))
            lines = [{"time_ns": int(v[0]), "body": v[1], "labels": s["stream"]} for s in d["data"]["result"] for v in s["values"]]
            return {"query": q, "sent_to_backend": sq, "language": "logql", "lines": lines, "backend": "loki"}
        return self._route("logs", live, lambda: self.fixture.query_logs(sid, q))

    def query_traces(self, sid, q):
        self._live_q = self._is_live(sid)
        def live():
            sq = scope_traceql(q, sid)
            ids = self._tempo_ids(sq, limit=100)
            d = {"traces": [{"traceID": i} for i in ids]}
            return {"query": q, "sent_to_backend": sq, "language": "traceql", "spans": d.get("traces", []), "backend": "tempo"}
        return self._route("traces", live, lambda: self.fixture.query_traces(sid, q))

    def prom_link(self, q):
        return f"{self.urls['metrics']}/graph?g0.expr={urllib.parse.quote(q)}&g0.tab=1"

    # ------------------------------------------------------------ R7 pipeline checks
    def exemplars_present(self, metric="chabagan_agent_steps_total"):
        """Dropped-exemplar fault: our /metrics carries exemplars (trace_id); a backend without
        exemplar storage silently drops them."""
        try:
            now = int(time.time())
            d = http_get(f"{self.urls['metrics']}/api/v1/query_exemplars?query={urllib.parse.quote(metric)}"
                         f"&start={now - 3600}&end={now}", self.timeout)
            n = sum(len(x.get("exemplars", [])) for x in d.get("data", []) or [])
            return {"checked": True, "exemplars": n}
        except Exception as e:
            return {"checked": False, "error": str(e)[:120]}

    def collector_up(self):
        try:
            req = urllib.request.Request(self.collector + "/v1/traces", data=b'{"resourceSpans":[]}',
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=self.timeout).read()
            return True
        except Exception:
            return False

    def health(self):
        return {"mode": self.mode, "breakers": {k: {"state": b.state, "last_error": b.last_error}
                                                for k, b in self.breakers.items()}}


def build_telemetry(fixture, cfg):
    return LiveTelemetry(fixture, cfg or {})


# backwards-compatible name used by earlier tests
FailoverTelemetry = LiveTelemetry
