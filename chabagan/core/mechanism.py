"""R10 - classify every 5xx/429 by response_flags x reporter, then rank
candidate changes from all four sources BY MECHANISM (never by recency).
Every non-chosen change is ruled out with a reason; every source searched is
listed. Pure functions over normalised data."""
from .attribution import normalise_service

# (reporter, flags, code-class) -> mechanism
def classify_series(s):
    lab = s.get("labels") or {}
    if s["name"] != "istio_requests_total":
        return None
    code = str(lab.get("response_code", ""))
    if not (code.startswith("5") or code == "429"):
        return None
    flags, rep = lab.get("response_flags", "-"), lab.get("reporter", "")
    if code == "429" or flags == "RL":
        return "rate_limited"
    if flags == "UO":
        return "pool_overflow_waypoint" if rep == "waypoint" else "pool_overflow"
    if flags == "UH":
        return "ejection_full"
    if flags == "UT":
        return "deadline"
    if flags == "URX":
        return "retry_exhausted"
    if flags == "UC":
        return "connection_termination"
    if flags in ("-", "", None):
        return "upstream_error_" + rep  # needs both reporters to call it genuine
    return None


MECH_TEXT = {
    "pool_overflow": "503 UO reported by the CALLER's sidecar (reporter=source): the caller's own connection-pool breaker rejected the request - a limit we configured, upstream healthy",
    "pool_overflow_waypoint": "503 UO at the shared ambient waypoint: the pool limit is enforced once for ALL callers of the upstream, so scaling one caller will not help",
    "http2_active_overflow": "HTTP/2 upstream: requests multiplex on few connections, so http2MaxRequests (upstream_rq_active_overflow) is the binding limit; maxConnections is a red herring",
    "ejection_full": "503 UH 'no healthy upstream': outlier detection ejected every host",
    "ejection_partial": "some hosts ejected: no 503s, but load concentrates on remaining hosts and latency rises",
    "upstream_genuine": "the upstream itself returned 503 - seen at BOTH reporters (source and destination) with no proxy flag",
    "metastable": "the cause was removed but retries keep the upstream overloaded (metastable state)",
    "latency_only": "gray failure: latency SLI breached while availability is healthy",
    "rate_limited": "the local rate limiter shed requests (429/RL)",
    "deadline": "deadline exceeded (504 UT)", "retry_exhausted": "retries exhausted (URX)",
    "connection_termination": "upstream connection terminated (UC)",
}

FIELDS = {
    "pool_overflow": ["http1maxpendingrequests", "maxconnections", "maxrequests"],
    "pool_overflow_waypoint": ["http1maxpendingrequests", "maxconnections", "maxrequests"],
    "http2_active_overflow": ["http2maxrequests"],
    "ejection_full": ["outlierdetection"],
    "ejection_partial": ["outlierdetection"],
    "upstream_genuine": [],     # mesh fields cannot produce a genuine app 503
    "metastable": ["maxconnections", "http1maxpendingrequests"],
    "latency_only": ["outlierdetection", "image", "replicas"],
}
LOWER_IS_WORSE = {"pool_overflow", "pool_overflow_waypoint", "http2_active_overflow", "metastable"}


def _num(v):
    try:
        return float(str(v).rstrip("sm%"))
    except (TypeError, ValueError):
        return None


def window_increase(s, start_idx, end_idx):
    tot = 0
    for x in s["incs"][start_idx:end_idx + 1]:
        if x:
            tot += x
    return tot


def signals(series, start_idx, end_idx, context):
    """Increases per mechanism in the incident window, plus supporting metrics."""
    by_mech, evidence = {}, []
    rep_sets = {}
    for s in series:
        m = classify_series(s)
        inc = window_increase(s, start_idx, end_idx)
        if m and inc > 0:
            if m.startswith("upstream_error_"):
                rep_sets.setdefault((s["labels"].get("destination_service"), s["labels"].get("response_code")), {})[
                    s["labels"].get("reporter")] = (inc, s)
                continue
            by_mech[m] = by_mech.get(m, 0) + inc
            evidence.append({"kind": "metric", "id": s["id"], "mechanism": m, "increase": inc,
                             "query": s["promql"], "summary": f"{s['name']}{s['labels']} +{inc:g}"})
    for (svc, code), reps in rep_sets.items():
        if "source" in reps and "destination" in reps:
            inc = reps["source"][0]
            by_mech["upstream_genuine"] = by_mech.get("upstream_genuine", 0) + inc
            for rep, (n, s) in reps.items():
                evidence.append({"kind": "metric", "id": s["id"], "mechanism": "upstream_genuine", "increase": n,
                                 "query": s["promql"], "summary": f"{rep} reports {code} on {svc} (no flag) +{n:g}"})
        # 5xx seen by only one reporter is background noise (a handful of 500s), not a mechanism
    stats = {}
    for s in series:
        if s["name"].startswith("envoy_cluster_"):
            short = s["name"].replace("envoy_cluster_", "")
            stats[short] = stats.get(short, 0) + (window_increase(s, start_idx, end_idx) if s.get("type") != "gauge"
                                                  else max([x for x in s["values"][start_idx:end_idx + 1] if x is not None] or [0]))
            if stats[short] > 0:
                evidence.append({"kind": "metric", "id": s["id"], "mechanism": "stat", "increase": stats[short],
                                 "query": s["promql"], "summary": f"{s['name']} {s['labels']} = {stats[short]:g}"})
    # HTTP/2: active overflow is the binding limit
    if context.get("protocol", "").upper().startswith("HTTP/2") and stats.get("upstream_rq_active_overflow", 0) > 0 \
            and "pool_overflow" in by_mech:
        by_mech["http2_active_overflow"] = by_mech.pop("pool_overflow")
    if stats.get("outlier_detection_ejections_active", 0) > 0 and "ejection_full" not in by_mech:
        by_mech.setdefault("ejection_partial", stats["outlier_detection_ejections_active"])
    missing_stats = []
    incl = " ".join((context.get("proxy_stats_matcher") or {}).get("inclusionRegexps", []))
    if "pool_overflow" in by_mech and "upstream_rq_pending" not in incl:
        missing_stats.append("upstream_rq_pending_overflow is not exported (proxyStatsMatcher excludes it); "
                             "attribution rests on the UO flag at reporter=source and upstream_cx_overflow")
    return by_mech, evidence, stats, missing_stats


def field_ok(mech, ch):
    f = (ch.get("field") or "").lower().replace("_", "")
    return any(k in f for k in FIELDS.get(mech, []))


def object_ok(mech, ch, upstream):
    obj = (ch.get("object") or "")
    name = obj.split("/", 1)[-1].lower()
    return name == (upstream or "").lower() or normalise_service(name, {upstream}) == upstream


def direction_ok(mech, ch):
    a, b = _num(ch.get("previous")), _num(ch.get("current"))
    if a is None or b is None or mech not in LOWER_IS_WORSE:
        return True, ""
    return (b < a), (f"{ch['field']} went {a:g} -> {b:g} (up)" if b >= a else "")


ONSET_BUCKET_S = 60


def rank(mech, changes, upstream, onset_epoch, settings_window_h=72):
    """Returns (ranked candidates, ruled_out, sources_searched)."""
    searched = {}
    for c in changes:
        searched[c["source"]] = searched.get(c["source"], 0) + 1
    cands, ruled = [], []
    reverted_ids = set()
    for c in changes:
        for d in changes:
            if d is not c and d["at"] and c["at"] and d["at"] > c["at"] and \
                    d["object"] == c["object"] and d["field"] == c["field"] and \
                    str(d["current"]) == str(c["previous"]) and str(d["previous"]) == str(c["current"]):
                reverted_ids.add(c["id"])
    for c in changes:
        reasons = []
        if not c["is_mutation"]:
            reasons.append(f"read-only {c['verb']} - changes nothing")
        if c["is_mutation"] and c.get("field") and c.get("previous") is not None and \
                str(c.get("previous")) == str(c.get("current")):
            reasons.append(f"no-op: {c['field']} was already {c['current']} - this change set it to the same value")
        if c["is_mutation"] and c.get("field") and c["at"] and any(
                d is not c and d.get("is_mutation") and d["at"] and d["at"] > c["at"]
                and (not onset_epoch or d["at"] <= onset_epoch + ONSET_BUCKET_S)
                and d.get("object") == c.get("object") and d.get("field") == c.get("field")
                and d.get("previous") is not None for d in changes):
            reasons.append("superseded: a later change set the same field again before the onset")
        if c.get("history_rewritten"):
            reasons.append("history rewritten (force-push): object, field and values unknown")
        # onset is the START of a 1-minute bucket: a change inside that same minute cannot be called "after"
        if onset_epoch and c["at"] and c["at"] > onset_epoch + ONSET_BUCKET_S:
            reasons.append("landed AFTER the failures started")
        if mech and not object_ok(mech, c, upstream) and FIELDS.get(mech):
            reasons.append(f"{c['object']} is not the failing upstream ({upstream})")
        if mech and FIELDS.get(mech) and not field_ok(mech, c):
            reasons.append(f"field {c['field']} cannot produce this mechanism")
        if mech and not FIELDS.get(mech) and c["source"] == "git" and c["repo"] == "infra/mesh":
            reasons.append("mesh configuration cannot produce a genuine application 503 at both reporters")
        ok_dir, why = direction_ok(mech, c)
        if not ok_dir:
            reasons.append(why)
        if c["source"] == "gitops" and c.get("event") in ("sync", "reconcile") and not c.get("image"):
            reasons.append("sync of an already-listed revision, not a new change")
        if reasons:
            ruled.append({"change": c["id"], "object": c["object"], "field": c["field"], "at": c["at_iso"],
                          "source": c["source"], "reason": "; ".join(reasons)})
            continue
        score = 100
        f = (c.get("field") or "").lower()
        if mech in ("pool_overflow", "pool_overflow_waypoint") and "http1maxpendingrequests" in f:
            score += 10   # errata #3: the pending limit is what turns queueing into fast 503s
        if c["id"] in reverted_ids:
            score -= 30
        if c.get("emergency"):
            score -= 20   # deliberate, human-owned mitigation: contributes, but is never the revert target
        cands.append(dict(c, score=score, reverted_later=c["id"] in reverted_ids))
    cands.sort(key=lambda c: (-c["score"], -(c["at"] or 0)))
    return cands, ruled, searched


def app_changes_for(service, changes, onset_epoch):
    """Non-mesh changes that touch the failing app: flag flips, configmap patches, image syncs."""
    out = []
    for c in changes:
        if not c["is_mutation"] or (onset_epoch and c["at"] and c["at"] > onset_epoch):
            continue
        o = (c["object"] or "").lower()
        f = (c["field"] or "").lower()
        hit = (service and (service.split("-")[0] in o or service.split("-")[0] in f))
        if c["source"] in ("feature_flag", "k8s_audit") and hit:
            out.append(c)
        elif c["source"] == "gitops" and c.get("image") and service.split("-")[0] in c["image"]:
            out.append(c)
    return out
