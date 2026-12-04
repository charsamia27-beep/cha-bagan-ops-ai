#!/usr/bin/env python3
"""R7 - send scenarios through the REAL OpenTelemetry Collector into Prometheus, Loki and Tempo.

    python tools/live_load.py I            # one scenario
    python tools/live_load.py all          # every advanced scenario and variant
    python tools/live_load.py core         # I..Q only (lighter)
    python tools/live_load.py I,M,http2    # a list
    python tools/live_load.py I --split    # fault: alternate spans to a second Collector (split tail sampler)
    python tools/live_load.py I --broken-traceparent   # fault: the callee loses the trace context
    python tools/live_load.py status       # what the backends now hold, per scenario
    python tools/live_load.py status:I,M   # only these

Metrics: each 72 h counter becomes an OTLP cumulative Sum (gauges stay Gauges), with the original
timestamps; the Collector remote-writes them to Prometheus (out-of-order window 30 d). Counter resets
start a new cumulative run; scrape-gap points are left out, so the gap stays visible.
Logs: original timestamps (Loki accepts old samples in stack/loki.yaml).
Traces: shifted to "now" because Tempo files blocks by ingestion time; the shift is recorded in the
resource attribute chabagan.time_shift_ns and undone by the live adapter.
Every record carries chabagan_scenario / chabagan.scenario, so many scenarios share one stack.
Standard library only.
"""
import argparse
import copy
import json
import os
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from chabagan.adapters.advanced_fixture import AdvancedFixtureTelemetry  # noqa: E402
from chabagan.core.timeutil import parse_iso  # noqa: E402

DIRS = ("fixtures/advanced", "fixtures/advanced/variants")


def post(url, body, tries=6):
    """POST with retry: the Collector's memory_limiter answers 503/429 under pressure - back off and resend."""
    data = json.dumps(body).encode()
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                raise RuntimeError(f"{url}: {e} (is the stack up? docker compose -f stack/docker-compose.yml ps)")
            time.sleep(min(2 ** i, 15))


def sattr(k, v):
    return {"key": k, "value": {"stringValue": str(v)}}


def metrics_payloads(sid, raw):
    start = parse_iso(raw["window"]["start"])
    step = int(raw["window"].get("step_seconds", 60))
    res = {"attributes": [sattr("chabagan.scenario", sid), sattr("service.name", "fixture-replay")]}
    for c in raw.get("counters", []):
        attrs = [sattr(k, v) for k, v in sorted(c.get("labels", {}).items())] + [sattr("chabagan_scenario", sid)]
        points, run_start, prev = [], start, None
        for i, v in enumerate(c["values"]):
            if v is None:
                continue
            t = start + i * step
            if c.get("type") != "gauge" and prev is not None and v < prev:
                run_start = t - step              # counter reset: a new cumulative run starts
            prev = v
            dp = {"attributes": attrs, "timeUnixNano": str(int(t * 1e9)), "asDouble": float(v)}
            if c.get("type") != "gauge":
                dp["startTimeUnixNano"] = str(int(run_start * 1e9))
            points.append(dp)
        if c.get("type") == "gauge":
            metric = {"name": c["name"], "gauge": {"dataPoints": points}}
        else:
            metric = {"name": c["name"], "sum": {"aggregationTemporality": 2, "isMonotonic": True, "dataPoints": points}}
        yield {"resourceMetrics": [{"resource": res, "scopeMetrics": [{"scope": {"name": "chabagan-replay"},
                                                                       "metrics": [metric]}]}]}


def tag_resource(block_list, sid, shift_ns=None):
    for r in block_list:
        attrs = r.setdefault("resource", {}).setdefault("attributes", [])
        attrs.append(sattr("chabagan.scenario", sid))
        if shift_ns is not None:
            attrs.append({"key": "chabagan.time_shift_ns", "value": {"intValue": str(shift_ns)}})


def shift_spans(traces, delta):
    for rs in traces.get("resourceSpans", []):
        for ss in rs.get("scopeSpans", []):
            for sp in ss.get("spans", []):
                for k in ("startTimeUnixNano", "endTimeUnixNano"):
                    if sp.get(k):
                        sp[k] = str(int(sp[k]) + delta)


def split(traces):
    a, b, n = {"resourceSpans": []}, {"resourceSpans": []}, 0
    for rs in traces["resourceSpans"]:
        ra, rb = {"resource": rs["resource"], "scopeSpans": []}, {"resource": rs["resource"], "scopeSpans": []}
        for ss in rs["scopeSpans"]:
            sa, sb = [], []
            for sp in ss["spans"]:
                (sa if n % 2 == 0 else sb).append(sp)
                n += 1
            ra["scopeSpans"].append({"scope": ss.get("scope", {}), "spans": sa})
            rb["scopeSpans"].append({"scope": ss.get("scope", {}), "spans": sb})
        a["resourceSpans"].append(ra)
        b["resourceSpans"].append(rb)
    return a, b


def break_traceparent(traces, every=2):
    """Fault: the callee loses the traceparent header, so its SERVER span (and its subtree) starts a new trace."""
    spans = [(rs, sp) for rs in traces.get("resourceSpans", []) for ss in rs["scopeSpans"] for sp in ss["spans"]]
    by_id = {sp["spanId"]: sp for _, sp in spans}
    n = 0
    for _, sp in spans:
        parent = by_id.get(sp.get("parentSpanId") or "")
        if sp.get("kind") in (2, "SPAN_KIND_SERVER") and parent and parent.get("kind") in (3, "SPAN_KIND_CLIENT"):
            n += 1
            if n % every:
                continue
            new_tid = os.urandom(16).hex()
            old_tid = sp["traceId"]
            stack = [sp]
            sp["parentSpanId"] = ""
            while stack:                                   # move the whole subtree to the new trace
                cur = stack.pop()
                cur["traceId"] = new_tid
                stack += [x for _, x in spans if x.get("parentSpanId") == cur["spanId"] and x["traceId"] == old_tid]
    return traces


def load_one(fx, sid, endpoint, endpoint_b=None, do_split=False, broken_traceparent=False):
    it, raw = fx.raw(sid)
    sid = it["id"]
    t0 = time.time()
    n = 0
    for body in metrics_payloads(sid, raw):
        post(endpoint + "/v1/metrics", body)
        n += len(body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0].get("sum", body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0].get("gauge"))["dataPoints"])
    traces = copy.deepcopy(raw.get("otlp", {}).get("traces", {"resourceSpans": []}))
    logs = copy.deepcopy(raw.get("otlp", {}).get("logs", {"resourceLogs": []}))
    end_ns = int(parse_iso(raw["window"]["end"]) * 1e9)
    delta = time.time_ns() - end_ns
    if broken_traceparent:
        break_traceparent(traces)
    shift_spans(traces, delta)
    tag_resource(traces.get("resourceSpans", []), sid, delta)
    tag_resource(logs.get("resourceLogs", []), sid)
    spans = sum(len(ss["spans"]) for rs in traces.get("resourceSpans", []) for ss in rs["scopeSpans"])
    if spans:
        if do_split:
            ta, tb = split(traces)
            post(endpoint + "/v1/traces", ta)
            post(endpoint_b + "/v1/traces", tb)
        else:
            post(endpoint + "/v1/traces", traces)
    nlogs = sum(len(sl["logRecords"]) for rl in logs.get("resourceLogs", []) for sl in rl["scopeLogs"])
    if nlogs:
        post(endpoint + "/v1/logs", logs)
    print(f"{sid:24s} metrics {n:6d} points  traces {spans:4d} spans{' (SPLIT)' if do_split else ''}  "
          f"logs {nlogs:3d}  {time.time() - t0:.1f}s")


def status(fx, prom, loki, tempo, only=None):
    # Tempo refuses a search range longer than its max (168 h by default): we ask for 6 days.
    for it in fx.list():
        sid = it["id"]
        if only and sid not in only:
            continue
        row = [sid]
        try:
            q = f'count({{chabagan_scenario="{sid}"}})'
            d = json.loads(urllib.request.urlopen(f"{prom}/api/v1/query?query={urllib.parse.quote(q)}&time="
                                                  f"{parse_iso(fx.raw(sid)[1]['window']['end'])}", timeout=5).read())
            row.append(f"prometheus series={d['data']['result'][0]['value'][1] if d['data']['result'] else 0}")
        except Exception as e:
            row.append(f"prometheus ERR {str(e)[:40]}")
        w = fx.raw(sid)[1]["window"]
        lo, hi = int((parse_iso(w["start"]) - 7200) * 1e9), int((parse_iso(w["end"]) + 7200) * 1e9)
        try:
            q = f'{{service_name=~".+"}} | chabagan_scenario="{sid}"'
            d = json.loads(urllib.request.urlopen(f"{loki}/loki/api/v1/query_range?query={urllib.parse.quote(q)}"
                                                  f"&start={hi - 4 * 3600 * 10**9}&end={hi}&limit=1000", timeout=10).read())
            row.append(f"loki lines={sum(len(s['values']) for s in d['data']['result'])}")
        except Exception as e:
            row.append(f"loki ERR {str(e)[:40]}")
        try:
            now = int(time.time())
            q = f'{{ resource.chabagan.scenario = "{sid}" }}'
            n = 0
            for back in (6 * 3600, 48 * 3600, 6 * 86400):
                d = json.loads(urllib.request.urlopen(f"{tempo}/api/search?q={urllib.parse.quote(q)}&start={now - back}"
                                                      f"&end={now + 600}&limit=1000", timeout=10).read())
                n = len(d.get("traces", []))
                if n:
                    break
            row.append(f"tempo traces={n}")
        except Exception as e:
            row.append(f"tempo ERR {str(e)[:40]}")
        print("  ".join(row))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario", help="I..Q, a variant name, 'all' or 'status'")
    ap.add_argument("--endpoint", default="http://localhost:4318")
    ap.add_argument("--endpoint-b", default="http://localhost:14318")
    ap.add_argument("--split", action="store_true", help="fault: alternate spans to a second Collector")
    ap.add_argument("--broken-traceparent", action="store_true", help="fault: callee loses the trace context")
    ap.add_argument("--prometheus", default="http://localhost:9090")
    ap.add_argument("--loki", default="http://localhost:3100")
    ap.add_argument("--tempo", default="http://localhost:3200")
    a = ap.parse_args()
    fx = AdvancedFixtureTelemetry(ROOT, DIRS)
    if a.scenario == "status" or a.scenario.startswith("status:"):
        only = a.scenario.split(":", 1)[1].split(",") if ":" in a.scenario else None
        return status(fx, a.prometheus, a.loki, a.tempo, only)
    if a.scenario == "all":
        ids = [it["id"] for it in fx.list()]
    elif a.scenario == "core":             # I..Q only (lighter for an 8 GB laptop)
        ids = [it["id"] for it in fx.list() if len(it["id"]) == 1]
    else:
        ids = a.scenario.split(",")
    for sid in ids:
        load_one(fx, sid, a.endpoint, a.endpoint_b, a.split, a.broken_traceparent)
    print("sent. Traces appear after the tail-sampling decision wait (~10-15 s). Check: python tools/live_load.py status")


if __name__ == "__main__":
    main()
