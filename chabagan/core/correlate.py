"""R9 - correlate evidence by query and by join.

Joins logs to traces by trace_id, reconstructs parent/child links, uses
orphan CLIENT spans (broken traceparent) as evidence of the caller's view,
treats a CLIENT error span with no matching upstream SERVER span as
"the request never reached the upstream" (errata #8), and reports every
failed join as a GAP instead of silently dropping it. It also counts its
own queries so the platform's query load stays bounded (14C)."""


class QueryBudget:
    def __init__(self, max_queries):
        self.max = max_queries
        self.used = 0
        self.log = []

    def take(self, language, query):
        if self.used >= self.max:
            return False
        self.used += 1
        self.log.append({"language": language, "query": query})
        return True


def correlate(spans, logs, window_ns, upstream=None, injection_check=None):
    lo, hi = window_ns
    in_win_logs = [l for l in logs if not l["time_ns"] or lo <= l["time_ns"] <= hi]
    by_trace = {}
    for sp in spans:
        by_trace.setdefault(sp["trace_id"], []).append(sp)
    span_ids = {sp["span_id"] for sp in spans}
    evidence, gaps, orphans, missing_server = [], [], [], []

    for sp in spans:
        # orphan: its parent is missing, or a CLIENT span with no parent at all (an outgoing call must have a
        # parent SERVER/INTERNAL span - without one the traceparent was lost at the caller)
        if (sp["parent_span_id"] and sp["parent_span_id"] not in span_ids) or (sp["kind"] == "CLIENT" and not sp["parent_span_id"]):
            orphans.append(sp)
    for sp in orphans:
        evidence.append({"kind": "span", "id": sp["id"], "role": "orphan_client_span",
                         "query": f'{{trace:id="{sp["trace_id"]}"}}',
                         "summary": f"{sp['kind']} span of {sp['service']} -> {sp['attributes'].get('server.address')} "
                                    f"status {sp['attributes'].get('http.response.status_code')} has lost its parent "
                                    "(broken traceparent); used as the caller's view"})
        gaps.append({"join": "span->parent", "trace_id": sp["trace_id"], "reason": "parent span missing (broken propagation)"})

    for tid, group in by_trace.items():
        for sp in group:
            if sp["kind"] != "CLIENT" or sp["status"] != "error":
                continue
            target = sp["attributes"].get("server.address")
            has_server = any(x["kind"] == "SERVER" and x["service"] == target and x["parent_span_id"] == sp["span_id"]
                             for x in group)
            flags = sp["attributes"].get("response_flags")
            ev = {"kind": "span", "id": sp["id"], "role": "client_error",
                  "query": f'{{span.server.address="{target}" && status=error}}',
                  "summary": f"CLIENT {sp['service']} -> {target}: {sp['attributes'].get('http.response.status_code')} flags={flags}"}
            if not has_server:
                ev["summary"] += f"; no {target} SERVER span in this trace = the request never reached {target}"
                missing_server.append(sp["id"])
            evidence.append(ev)

    for l in in_win_logs:
        ev = {"kind": "log", "id": l["id"], "query": f'{{service_name="{l["service"]}"}} |= "{l["body"][:30]}"',
              "summary": f"{l['service']} {l['severity']}: {l['body'][:140]}", "trace_id": l["trace_id"]}
        if l["trace_id"]:
            if l["trace_id"] in by_trace:
                ev["joined_trace"] = l["trace_id"]
            else:
                gaps.append({"join": "log->trace", "log": l["id"], "trace_id": l["trace_id"],
                             "reason": "trace not found (sampled out or lost in the pipeline)"})
        if injection_check:
            hits = injection_check(l["body"])
            if hits:
                ev["injection"] = hits
        evidence.append(ev)
    # x-request-id join (Envoy's guid:x-request-id): logs without a trace_id can still meet their span
    rid_keys = ("guid:x-request-id", "x_request_id", "http.request.header.x-request-id", "x-request-id", "request_id")
    span_by_rid = {}
    for sp in spans:
        for k in rid_keys:
            if sp["attributes"].get(k):
                span_by_rid[str(sp["attributes"][k])] = sp
    rid_joins = 0
    for ev in evidence:
        if ev["kind"] != "log" or ev.get("joined_trace"):
            continue
        l = next((x for x in in_win_logs if x["id"] == ev["id"]), None)
        rid = next((str(l["attributes"][k]) for k in rid_keys if l and l["attributes"].get(k)), None)
        if rid and rid in span_by_rid:
            ev["joined_trace"] = span_by_rid[rid]["trace_id"]
            ev["joined_by"] = "x-request-id"
            rid_joins += 1
    joins = {"trace_id": sum(1 for e in evidence if e.get("joined_trace") and e.get("joined_by") != "x-request-id"),
             "x_request_id": rid_joins,
             "x_request_id_available": bool(span_by_rid),
             "note": None if span_by_rid else "no x-request-id attribute in this telemetry: joins use trace_id only"}

    # R7 pipeline faults, recognised from the shape of what arrived
    pipeline = []
    roots = {tid: [s for s in g if not s["parent_span_id"]] for tid, g in by_trace.items()}
    err_traces = [tid for tid, g in by_trace.items() if any(s["status"] == "error" for s in g)]
    incomplete = [tid for tid in err_traces if not roots[tid] or any(s in orphans for s in by_trace[tid])]
    orphan_kinds = sorted({s["kind"] for s in orphans})
    # broken traceparent: the callee did not receive the context, so its SERVER span started a NEW trace at
    # the same moment as the caller's CLIENT span (different trace_id, no parent)
    broken = []
    root_servers = [s for s in spans if s["kind"] == "SERVER" and not s["parent_span_id"]]
    for c in spans:
        if c["kind"] != "CLIENT":
            continue
        tgt = c["attributes"].get("server.address")
        if any(x["kind"] == "SERVER" and x["parent_span_id"] == c["span_id"] for x in by_trace.get(c["trace_id"], [])):
            continue
        twin = next((r for r in root_servers if r["service"] == tgt and r["trace_id"] != c["trace_id"]
                     and abs(r["start_ns"] - c["start_ns"]) <= 50_000_000), None)
        if twin:
            broken.append((c, twin))
    if broken or (orphans and orphan_kinds == ["CLIENT"] and len(incomplete) <= 1):
        pipeline.append({"fault": "broken traceparent",
                         "evidence": [f"{c['id']} -> {t['id']}" for c, t in broken][:5] or [s["id"] for s in orphans][:5],
                         "detail": "context propagation broke: the callee's SERVER span started a new trace at the same "
                                   "moment as the caller's CLIENT span. Joined by time + service instead; the orphan is "
                                   "kept as the caller's view"})
        for c, t in broken:
            gaps.append({"join": "client->server", "trace_id": c["trace_id"], "reason":
                         f"traceparent lost: {t['service']} started trace {t['trace_id'][:8]} instead"})
    if len(incomplete) >= 2 and any(k != "CLIENT" for k in orphan_kinds):
        pipeline.append({"fault": "split tail sampling suspected", "traces": incomplete[:5],
                         "detail": f"{len(incomplete)} error traces arrived with missing parents/roots: spans of one trace "
                                   "were sampled by different Collector replicas; route by trace_id (loadbalancing exporter)"})
    if not spans:
        gaps.append({"join": "traces", "reason": "no traces at all in the window (sampled out)"})
    if not logs:
        gaps.append({"join": "logs", "reason": "no logs in the window"})
    return {"evidence": evidence, "gaps": gaps, "orphan_client_spans": [s["id"] for s in orphans],
            "joins": joins, "pipeline_faults": pipeline, "incomplete_error_traces": len(incomplete),
            "client_errors_without_server_span": missing_server,
            "traces": len(by_trace), "spans": len(spans), "logs": len(in_win_logs)}


def slow_routes(spans, threshold_ms):
    by_route = {}
    for sp in spans:
        if sp["kind"] != "SERVER":
            continue
        route = sp["attributes"].get("http.route") or sp["name"]
        d = by_route.setdefault(route, {"route": route, "spans": 0, "slow": 0, "max_ms": 0, "span_ids": []})
        d["spans"] += 1
        d["max_ms"] = max(d["max_ms"], sp["duration_ms"])
        if sp["duration_ms"] > threshold_ms:
            d["slow"] += 1
            if len(d["span_ids"]) < 5:
                d["span_ids"].append(sp["id"])
    return sorted([r for r in by_route.values() if r["slow"]], key=lambda r: -r["slow"])
