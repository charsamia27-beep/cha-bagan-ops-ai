"""PERSON 2 - Fixture adapters for the Part II telemetry ports (R7/R9/R10).

One loaded advanced fixture serves four ports:
  MetricsQuery  (72 h counters, mini-PromQL)
  LogQuery      (OTLP logs, mini-LogQL)
  TraceQuery    (OTLP traces, mini-TraceQL)
  ChangeEvent   (git, gitops, k8s_audit, feature_flag)
This is also the Anti-Corruption Layer: Envoy's http.status_code and the
SDK's http.response.status_code are merged, Service_Name -> service.name,
OTLP nested values flattened. The live adapters (live_backends.py) answer
the same queries from Prometheus, Loki and Tempo.
"""
import glob
import hashlib
import json
import os
import re

from chabagan.core import timeseries as ts
from chabagan.core import changes as chg
from chabagan.core.errors import NotFound, ValidationError
from chabagan.core.ports import MetricsQueryPort, LogQueryPort, TraceQueryPort, ChangeEventPort
from chabagan.core.timeutil import parse_iso

KIND = {1: "INTERNAL", 2: "SERVER", 3: "CLIENT", 4: "PRODUCER", 5: "CONSUMER"}


def _val(v):
    if not isinstance(v, dict):
        return v
    for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if k in v:
            x = v[k]
            return int(x) if k == "intValue" else x
    return json.dumps(v)


def _attrs(lst):
    out = {}
    for a in lst or []:
        out[a["key"]] = _val(a.get("value"))
    # ACL: old/new semantic conventions -> one name
    if "http.status_code" in out and "http.response.status_code" not in out:
        out["http.response.status_code"] = out["http.status_code"]
    if "Service_Name" in out and "service.name" not in out:
        out["service.name"] = out["Service_Name"]
    return out


class AdvancedFixtureTelemetry(MetricsQueryPort, LogQueryPort, TraceQueryPort, ChangeEventPort):
    name = "fixture"

    def __init__(self, root, dirs=("fixtures/advanced", "fixtures/advanced/variants")):
        self.root = root
        self.dirs = dirs
        self._cache = {}

    # ------------------------------------------------ discovery
    def list(self):
        out = []
        for d in self.dirs:
            idx = os.path.join(self.root, d, "index.json")
            titles = {}
            if os.path.exists(idx):
                data = json.load(open(idx, encoding="utf-8"))
                for it in data.get("scenarios", []) + data.get("variants", []):
                    titles[os.path.basename(it["file"])] = (it["id"], it.get("title"), it.get("requirement"))
            for f in sorted(glob.glob(os.path.join(self.root, d, "*.json"))):
                base = os.path.basename(f)
                if base == "index.json":
                    continue
                sid, title, req = titles.get(base, (base.replace("scenario-", "").replace(".json", ""), base, None))
                out.append({"id": sid, "title": title, "requirement": req, "source": os.path.relpath(f, self.root)})
        return out

    def item(self, sid):
        for it in self.list():
            if it["id"].lower() == str(sid).lower():
                return it
        raise NotFound(f"advanced scenario {sid!r} not found", "see GET /api/advanced/scenarios")

    def raw(self, sid):
        """The stored fixture document (the source the live replay also sends through the Collector)."""
        it = self.item(sid)
        with open(os.path.join(self.root, it["source"]), encoding="utf-8") as fh:
            return it, json.load(fh)

    def load(self, sid):
        if sid in self._cache:
            return self._cache[sid]
        it, raw = self.raw(sid)
        scn = self._normalise(it, raw)
        scn["sources"] = {"metrics": "fixture", "logs": "fixture", "traces": "fixture", "changes": "fixture"}
        self._cache[sid] = scn
        return scn

    def normalise(self, it, raw):
        return self._normalise(it, raw)

    # ------------------------------------------------ translation (ACL)
    def _normalise(self, it, raw):
        w = raw["window"]
        start, end = parse_iso(w["start"]), parse_iso(w["end"])
        step = int(w.get("step_seconds", 60))
        series = []
        for c in raw.get("counters", []):
            key = c["name"] + json.dumps(c.get("labels", {}), sort_keys=True)
            sid = "MET-" + hashlib.sha1(key.encode()).hexdigest()[:8]
            incs, resets, gaps = ts.increments(c["values"])
            if c.get("type") == "gauge":
                incs = [None if v is None else v for v in c["values"]]
                resets = []
            series.append({"id": sid, "name": c["name"], "labels": c.get("labels", {}), "type": c.get("type", "counter"),
                           "values": c["values"], "incs": incs, "resets": resets, "gaps": gaps,
                           "promql": ts.selector_to_promql({"name": c["name"], "labels": c.get("labels", {})})})
        spans = []
        for rs in raw.get("otlp", {}).get("traces", {}).get("resourceSpans", []):
            rattr = _attrs(rs.get("resource", {}).get("attributes"))
            for ss in rs.get("scopeSpans", []):
                for sp in ss.get("spans", []):
                    a = _attrs(sp.get("attributes"))
                    st = sp.get("status", {}).get("code", 0)
                    st = 2 if st in (2, "STATUS_CODE_ERROR") else (1 if st in (1, "STATUS_CODE_OK") else 0)
                    spans.append({"id": f"SPN-{sp['spanId'][:8]}", "trace_id": sp["traceId"], "span_id": sp["spanId"],
                                  "parent_span_id": sp.get("parentSpanId") or None, "name": sp.get("name"),
                                  "kind": KIND.get(sp.get("kind"), str(sp.get("kind"))),
                                  "service": rattr.get("service.name"), "status": {0: "unset", 1: "ok", 2: "error"}[st],
                                  "start_ns": int(sp.get("startTimeUnixNano", 0)),
                                  "duration_ms": (int(sp.get("endTimeUnixNano", 0)) - int(sp.get("startTimeUnixNano", 0))) / 1e6,
                                  "attributes": a})
        logs = []
        n = 0
        for rl in raw.get("otlp", {}).get("logs", {}).get("resourceLogs", []):
            rattr = _attrs(rl.get("resource", {}).get("attributes"))
            for sl in rl.get("scopeLogs", []):
                for lr in sl.get("logRecords", []):
                    n += 1
                    a = _attrs(lr.get("attributes"))
                    body = _val(lr.get("body"))
                    logs.append({"id": f"LOG-{n:03d}", "time_ns": int(lr.get("timeUnixNano", 0)),
                                 "severity": lr.get("severityText"), "body": body if isinstance(body, str) else json.dumps(body),
                                 "service": rattr.get("service.name") or a.get("service.name"),
                                 "trace_id": lr.get("traceId") or None, "attributes": a})
        ctx = raw.get("context", {})
        changes = [chg.normalise(e, i) for i, e in enumerate(raw.get("change_events", []), start=1)]
        controllers = []
        for c in ctx.get("controllers", []):
            interval = c.get("interval")
            interval_s = int(interval[:-1]) * (60 if interval.endswith("m") else 1) if isinstance(interval, str) and interval[:-1].isdigit() else None
            controllers.append({"name": c.get("name"), "kind": c.get("kind", "gitops"), "paths": [c.get("path")] if c.get("path") else [],
                                "repository": c.get("path"), "objects": [], "self_heal": bool(c.get("self_heal")) or c.get("name") == "flux" and bool(c.get("prune")),
                                "auto_sync": c.get("auto_sync"), "interval_s": interval_s,
                                "revert_seconds": interval_s or 30})
        sync_windows = []
        for wdw in ctx.get("sync_windows", []):
            sync_windows.append({"name": wdw.get("name", "window"), "kind": wdw.get("kind", "deny"),
                                 "start": parse_iso(wdw["start"]) if wdw.get("start") else 0,
                                 "end": parse_iso(wdw["end"]) if wdw.get("end") else 0, "raw": wdw})
        return {"id": it["id"], "title": it["title"], "requirement": it.get("requirement"), "source": it["source"],
                "kind": "advanced", "window": {"start": w["start"], "end": w["end"], "start_epoch": start,
                                               "end_epoch": end, "step_s": step, "points": len(raw["counters"][0]["values"]) if raw.get("counters") else 0},
                "context": {"mesh_mode": ctx.get("mesh_mode", "sidecar"), "protocol": ctx.get("protocol", "HTTP/1.1"),
                            "controllers": controllers, "sync_windows": sync_windows, "waypoints": ctx.get("waypoints", []),
                            "proxy_stats_matcher": ctx.get("proxy_stats_matcher", {}), "raw": ctx},
                "notes": raw.get("notes", []), "series": series, "spans": spans, "logs": logs, "changes": changes}

    # ------------------------------------------------ ports
    def query_metrics(self, sid, promql, at_idx=None):
        """Mini-PromQL: sum(increase(name{matchers}[Nm])) or a bare selector."""
        scn = self.load(sid)
        m = re.match(r"\s*(?:sum\()?\s*(?:(increase|rate)\()?\s*([a-zA-Z_:][\w:]*)\s*(\{[^}]*\})?\s*(?:\[(\d+)([mh])\])?\s*\)?\s*\)?\s*$", promql)
        if not m:
            raise ValidationError("unsupported query", "supported: sum(increase(metric{label=\"v\"}[5m])) or a bare selector")
        fn, name, matchers, n, unit = m.groups()
        labels, absent = {}, []
        for k, op, v in re.findall(r'([\w.]+)\s*(=~|=)\s*"([^"]*)"', matchers or ""):
            if op == "=" and v == "":
                absent.append(k)
            else:
                labels[k] = ("~" + v) if op == "=~" else v
        sel = {"name": name, "labels": labels, "absent": absent}
        hits = [s for s in scn["series"] if ts.matches(s, sel)]
        end = len(scn["series"][0]["values"]) - 1 if at_idx is None else at_idx
        minutes = int(n) * (60 if unit == "h" else 1) if n else 1
        total = 0.0
        for s in hits:
            seg = s["incs"][max(0, end - minutes + 1):end + 1] if s["type"] != "gauge" else [s["values"][end]]
            total += sum(x for x in seg if x)
        if fn == "rate":
            total = total / (minutes * 60)
        return {"query": promql, "language": "promql", "series": [s["id"] for s in hits], "value": total,
                "window_minutes": minutes, "backend": self.name}

    def query_logs(self, sid, logql):
        scn = self.load(sid)
        m = re.match(r'\s*\{([^}]*)\}\s*(?:\|=\s*"([^"]*)")?\s*$', logql)
        if not m:
            raise ValidationError("unsupported LogQL", 'supported: {service_name="x"} |= "text"')
        sel, text = m.groups()
        want = dict(re.findall(r'([\w.]+)\s*=\s*"([^"]*)"', sel))
        out = []
        for l in scn["logs"]:
            if "service_name" in want and l["service"] != want["service_name"]:
                continue
            if "severity" in want and (l["severity"] or "").lower() != want["severity"].lower():
                continue
            if text and text.lower() not in l["body"].lower():
                continue
            out.append(l)
        return {"query": logql, "language": "logql", "lines": out, "backend": self.name}

    def query_traces(self, sid, traceql):
        scn = self.load(sid)
        conds = re.findall(r'([\w.:]+)\s*(=|!=)\s*"?([^"&}|]+)"?', traceql)
        out = []
        for sp in scn["spans"]:
            ok = True
            for k, op, v in conds:
                v = v.strip()
                key = k.replace("span.", "")
                have = {"status": sp["status"], "kind": sp["kind"].lower(), "name": sp["name"],
                        "resource.service.name": sp["service"], "service": sp["service"],
                        "trace:id": sp["trace_id"]}.get(key, sp["attributes"].get(key))
                eq = str(have).lower() == v.lower()
                ok = ok and (eq if op == "=" else not eq)
            if ok:
                out.append(sp)
        return {"query": traceql, "language": "traceql", "spans": out, "backend": self.name}

    def list_changes(self, sid):
        return self.load(sid)["changes"]
