"""PERSON 2 — R2 (attribute to object, field, old value, new value, change).

Rule of this module: attribute by MECHANISM, not by recency or by name
similarity. A revision is a candidate only if it touches the exact upstream
object (exact name, after normalisation) AND a field that can produce the
observed failure mode. If evidence is missing we decline and say what is
missing.
"""
import re

MODES = {
    "pool_overflow": "upstream connection-pool / pending-request overflow (flag UO) - the upstream is rejecting us because of a limit WE configured",
    "ejection": "caller's outlier detection ejected upstream hosts (flag UH)",
    "deadline": "request exceeded its route timeout (504, flag UT)",
    "retry_exhausted": "retries exhausted / retry budget overflow (flag URX)",
    "rate_limited": "mesh local rate limiter shed the request (429, flag RL) - not an application failure",
    "connection_termination": "upstream connection terminated (flag UC)",
    "upstream_error": "the upstream itself returned an error (no proxy flag, 5xx at both reporters)",
    "canary_failure": "failures confined to an active canary subset",
    "pod_crash": "a single replica is crash-looping",
}

FLAG_TO_MODE = {"UO": "pool_overflow", "UH": "ejection", "UT": "deadline",
                "URX": "retry_exhausted", "RL": "rate_limited", "UC": "connection_termination"}

METRIC_TO_MODE = [
    ("upstream_rq_pending_overflow", "pool_overflow"),
    ("upstream_cx_overflow", "pool_overflow"),
    ("upstream_cx_pool_overflow", "pool_overflow"),
    ("upstream_rq_active_overflow", "pool_overflow"),
    ("outlier_detection_ejections_active", "ejection"),
    ("upstream_rq_retry_overflow", "retry_exhausted"),
    ("upstream_rq_retry_limit_exceeded", "retry_exhausted"),
    ("upstream_rq_retry", "retry_exhausted"),
    ("retries_total", "retry_exhausted"),
    ("upstream_rq_timeout", "deadline"),
    ("local_rate_limited", "rate_limited"),
    ("restarts_total", "pod_crash"),
]

FIELD_KEYWORDS = {
    "pool_overflow": ["connectionpool", "maxconnections", "http1maxpendingrequests", "maxrequests", "maxpendingrequests"],
    # A bad release makes hosts fail health checks -> ejection / upstream errors.
    # Hosts are ejected when they fail: a bad release, or a config the upstream refuses (maxConnections=0 panic).
    "ejection": ["outlierdetection", "consecutive", "ejection", "image", "version", "tag", "release", "replicas",
                 "maxconnections", "connectionpool"],
    "upstream_error": ["image", "version", "tag", "release", "replicas", "env", "configmap"],
    "deadline": ["timeout"],
    "retry_exhausted": ["retries", "retry", "attempts"],
    "rate_limited": ["ratelimit", "rate_limit", "token", "local_rate", "fill"],
    "canary_failure": ["canary", "setweight", "weight", "image", "subset", "steps"],
    "connection_termination": ["connectionpool", "idletimeout", "maxrequestsperconnection"],
}

LABEL_KEYS = ["cluster_name", "upstream_cluster", "destination_service", "destination_service_name",
              "cluster", "service", "peer.service", "server.address", "net.peer.name", "upstream"]


def normalise_service(raw, known):
    """'outbound|8080||ledger-service.payments.svc.cluster.local' -> 'ledger-service'.
    Exact match only: fx-rates-cache never becomes fx-rates-service."""
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if "|" in text:
        text = [p for p in text.split("|") if p][-1]
    text = text.split(":")[0].split(".")[0]
    for prefix in ("destinationrule/", "service/", "deployment/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text if text in known else None


def _upstream_from(labels_or_attrs, known):
    for k in LABEL_KEYS:
        if k in (labels_or_attrs or {}):
            s = normalise_service(labels_or_attrs[k], known)
            if s:
                return s
    return None


def _mode_from_log_text(message):
    """Deterministic fallback when a log has no response_flags field."""
    m = (message or "")
    for flag, mode in FLAG_TO_MODE.items():
        if re.search(rf"(?<![A-Z]){flag}(?![A-Z])", m):
            return mode
    low = m.lower()
    if "overflow" in low or "pending" in low and "limit" in low:
        return "pool_overflow"
    if "no healthy upstream" in low or "eject" in low:
        return "ejection"
    if "timeout" in low or "deadline" in low:
        return "deadline"
    if "rate limit" in low or "ratelimit" in low or "429" in low:
        return "rate_limited"
    if "connection termination" in low:
        return "connection_termination"
    if "back-off" in low or "crashloop" in low or "restarting failed container" in low:
        return "pod_crash"
    return None


def collect_signals(scn, indicator, ai_log_modes):
    """Gather every piece of evidence and the failure mode it supports."""
    known = set(scn["context"]["service_ids"])
    sig = {}

    def add(mode, kind, rid, summary, upstream=None):
        s = sig.setdefault(mode, {"evidence": [], "upstreams": {}})
        s["evidence"].append({"kind": kind, "id": rid, "summary": summary})
        if upstream:
            s["upstreams"][upstream] = s["upstreams"].get(upstream, 0) + 1

    for m in scn["metrics"]:
        name = m["name"].lower()
        lab = {k: str(v).lower() for k, v in (m.get("labels") or {}).items()}
        if "canary" in (lab.get("rollout"), lab.get("subset"), lab.get("canary")) and "error" in name \
                and (m.get("value") or 0) > 0:
            add("canary_failure", "metric", m["id"], f"{m['name']} = {m['value']} {m.get('labels')}")
            continue
        for needle, mode in METRIC_TO_MODE:
            if needle in name and (m.get("value") or 0) > 0:
                add(mode, "metric", m["id"], f"{m['name']} = {m['value']} {m.get('labels') or ''}",
                    _upstream_from(m.get("labels"), known))
                break

    for log in scn["logs"]:
        mode = None
        flags = (log.get("response_flags") or "").strip()
        if flags and flags != "-":
            mode = FLAG_TO_MODE.get(flags.split(",")[0])
        if not mode:
            mode = ai_log_modes.get(log["id"]) or _mode_from_log_text(log.get("message"))
        if not mode and "canary" in (log.get("message") or "").lower():
            mode = "canary_failure"
        if mode:
            up = normalise_service(log.get("upstream_cluster"), known) or _upstream_from_text(log.get("message"), known)
            add(mode, "log", log["id"], (log.get("message") or "")[:160], up)

    for sp in scn["spans"]:
        attrs = sp.get("attributes") or {}
        code = str(sp.get("status_code") or attrs.get("http.response.status_code") or "")
        flags = str(attrs.get("response_flags") or attrs.get("envoy.response_flags") or "")
        mode = FLAG_TO_MODE.get(flags.split(",")[0]) if flags else None
        if not mode and (code == "429" or "x-envoy-ratelimited" in str(attrs).lower()):
            mode = "rate_limited"
        if not mode and code == "504":
            mode = "deadline"
        http_code = str(attrs.get("http.response.status_code") or attrs.get("http.status_code") or "")
        is_err = (code.startswith("5") or http_code.startswith("5")
                  or code.upper() in ("ERROR", "STATUS_CODE_ERROR", "2"))
        if code.upper() in ("ERROR", "STATUS_CODE_ERROR", "2") and http_code:
            code = http_code
        span_text = (str(attrs) + " " + str(sp.get("service")) + " " + str(sp.get("span_id"))).lower()
        if not mode and is_err and "canary" in span_text:
            mode = "canary_failure"
        if not mode and is_err:
            # A 503 on a CLIENT span means "this call was rejected", not "callee crashed".
            mode = _dominant_metric_mode(sig) or "upstream_error"
        if mode:
            add(mode, "span", sp["id"],
                f"{sp.get('span_kind')} span of {sp.get('service')} status {code} {flags}".strip(),
                _upstream_from(attrs, known))

    # Canary: failures confined to the canary subset.
    ch = indicator["canary_health"]
    if ch["requests"] and ch["error_rate"] >= 0.5:
        s = sig.setdefault("canary_failure", {"evidence": [], "upstreams": {}})
        s["evidence"].insert(0, {"kind": "requests", "id": "canary-subset",
                                 "summary": f"{ch['failed']}/{ch['requests']} canary requests failed ({ch['error_rate']:.1%})"})
    # Shedding
    if indicator["shed"]["requests"]:
        s = sig.setdefault("rate_limited", {"evidence": [], "upstreams": {}})
        s["evidence"].insert(0, {"kind": "requests", "id": "mesh-rejected",
                                 "summary": f"{indicator['shed']['requests']} requests shed by local limiter ({indicator['shed']['rate']:.1%})"})
    # Pods from context
    bad = [p for p in scn["context"]["pods"] if not p["ready"] or "crash" in p["status"].lower()]
    if bad and len(bad) < len(scn["context"]["pods"]):
        s = sig.setdefault("pod_crash", {"evidence": [], "upstreams": {}})
        for p in bad:
            s["evidence"].insert(0, {"kind": "context", "id": f"pod:{p['name']}",
                                     "summary": f"pod {p['name']} ({p['service']}) status {p['status']}, ready={p['ready']}"})
    return sig


def _upstream_from_text(text, known):
    low = (text or "").lower()
    hits = [s for s in known if re.search(rf"(?<![a-z0-9-]){re.escape(s)}(?![a-z0-9-])", low)]
    return max(hits, key=len) if hits else None


def _dominant_metric_mode(sig):
    best = None
    for mode, s in sig.items():
        if any(e["kind"] == "metric" for e in s["evidence"]):
            if best is None or len(s["evidence"]) > len(sig[best]["evidence"]):
                best = mode
    return best


PRECEDENCE = ["pod_crash", "canary_failure", "rate_limited", "pool_overflow", "ejection",
              "deadline", "retry_exhausted", "connection_termination", "upstream_error"]


def choose_mode(sig, indicator):
    if not sig:
        return None
    # Canary / shed only lead when they explain the bulk of the raw failures.
    raw_failed = max(1, indicator["raw_failed"])
    scores = {}
    for mode, s in sig.items():
        kinds = {e["kind"] for e in s["evidence"]}
        score = len(kinds) * 10 + len(s["evidence"])
        if mode == "canary_failure":
            score += 100 * indicator["canary_health"]["failed"] / raw_failed
        if mode == "rate_limited":
            score += 100 * indicator["shed"]["requests"] / raw_failed
        if mode == "pod_crash" and any(e["kind"] == "context" for e in s["evidence"]):
            score += 50
        scores[mode] = score
    return rank_modes(scores)[0]


def rank_modes(scores):
    return sorted(scores, key=lambda m: (scores[m], -PRECEDENCE.index(m) if m in PRECEDENCE else -99), reverse=True)


def mode_scores(sig, indicator):
    raw_failed = max(1, indicator["raw_failed"])
    scores = {}
    for mode, s in sig.items():
        kinds = {e["kind"] for e in s["evidence"]}
        score = len(kinds) * 10 + len(s["evidence"])
        if mode == "canary_failure":
            score += 100 * indicator["canary_health"]["failed"] / raw_failed
        if mode == "rate_limited":
            score += 100 * indicator["shed"]["requests"] / raw_failed
        if mode == "pod_crash" and any(e["kind"] == "context" for e in s["evidence"]):
            score += 50
        scores[mode] = score
    return scores


LOWER_IS_WORSE = {"pool_overflow", "rate_limited", "deadline", "connection_termination"}


def _num(v):
    try:
        return float(str(v).strip().rstrip("smSM"))
    except (TypeError, ValueError):
        return None


def direction_ok(mode, revision):
    """A limit that went UP cannot cause an overflow. Unknown direction is kept."""
    old, new = _num(revision.get("previous_value")), _num(revision.get("current_value"))
    if old is None or new is None:
        return True, ""
    if mode in LOWER_IS_WORSE and new >= old:
        return False, f"value went {old:g} -> {new:g} (up); a raised limit cannot cause '{mode}'"
    if mode == "retry_exhausted" and new <= old:
        return False, f"retries went {old:g} -> {new:g}; fewer retries cannot amplify load"
    return True, ""


def field_matches(mode, revision):
    hay = (str(revision.get("field", "")) + " " + str(revision.get("path", ""))).lower().replace("_", "")
    return any(k.replace("_", "") in hay for k in FIELD_KEYWORDS.get(mode, []))


def object_matches(mode, revision, upstream, caller_services, known):
    name = str(revision.get("object_name", "")).lower()
    if mode == "canary_failure":
        base = name[:-len("-canary")] if name.endswith("-canary") else name
        return base in known and (base == upstream or base in caller_services or "canary" in name
                                  or revision.get("object_kind", "").lower() == "rollout")
    if mode == "rate_limited":
        return True if field_matches(mode, revision) else False
    if normalise_service(name, known) == upstream:
        return True
    # Route objects are named caller-to-callee, e.g. VirtualService/payments-to-ledger -> ledger-service
    if revision.get("object_kind", "").lower() == "virtualservice" and upstream and "-to-" in name:
        callee = name.split("-to-")[-1]
        return callee == upstream or f"{callee}-service" == upstream
    return False


def attribute(scn, indicator, ai_log_modes, ai_intent):
    """Try failure modes strongest-first. A mode is only accepted if a recorded
    change can explain it; symptoms (e.g. ejections after a pool collapse) fall
    through to the mode that has a causal change behind it."""
    sig = collect_signals(scn, indicator, ai_log_modes)
    if not sig:
        return _attribute_for(scn, indicator, sig, None, ai_intent)
    ranked = rank_modes(mode_scores(sig, indicator))
    first = None
    for mode in ranked:
        res = _attribute_for(scn, indicator, sig, mode, ai_intent)
        if first is None:
            first = res
        if res.get("cause"):
            if mode != ranked[0]:
                res["ruled_out"] = [f"'{ranked[0]}' signals: a symptom with no recorded change behind it"] + res["ruled_out"]
                res["considered_modes"] = ranked
            return res
    return first


def _attribute_for(scn, indicator, sig, mode, ai_intent):
    known = set(scn["context"]["service_ids"])
    callers = {r["service"] for r in scn["requests"] if not r["ok"]}
    result = {"mode": mode, "mode_meaning": MODES.get(mode), "signals": {
        k: {"evidence_count": len(v["evidence"]), "upstreams": v["upstreams"]} for k, v in sig.items()}}

    if not mode:
        return dict(result, status="declined", cause=None, evidence=[],
                    missing=["no failure signal in metrics, logs or spans"],
                    ruled_out=[], candidates=[])

    s = sig[mode]
    upstream = max(s["upstreams"], key=s["upstreams"].get) if s["upstreams"] else None
    evidence = s["evidence"]
    kinds = {e["kind"] for e in evidence}

    # --- pod crash: the pod is the object, the service is NOT the cause ---
    if mode == "pod_crash":
        pname = _crashing_pod_name(scn, evidence)
        if not pname:
            return dict(result, status="declined", upstream=None, cause=None, evidence=evidence,
                        candidates=[], ruled_out=[],
                        missing=["the name of the crashing pod (not in context, metric labels or logs)"])
        cause = {"object": f"Pod/{pname}", "field": "status.containerStatuses[0].state",
                 "previous_value": "Running (Ready)", "current_value": "CrashLoopBackOff",
                 "change_event": "pod restarts (no configuration change)", "commit": None}
        return dict(result, status="attributed", upstream=None, cause=cause, evidence=evidence,
                    candidates=[], missing=_missing(kinds, need_trace=False),
                    ruled_out=[f"{_svc_of_pod(scn, pname)} as a whole: other replicas Ready and serving",
                               "configuration change: no revision touches this workload in the window"])

    revisions = scn["revisions"]
    latest = {}
    for rev in sorted(revisions, key=lambda r: r.get("committed_at") or 0):
        latest[(rev.get("object_kind"), rev.get("object_name"), rev.get("field"))] = rev["id"]
    candidates, rejected = [], []
    for rev in revisions:
        obj_ok = object_matches(mode, rev, upstream, callers, known)
        fld_ok = field_matches(mode, rev)
        dir_ok, dir_why = direction_ok(mode, rev)
        current = latest[(rev.get("object_kind"), rev.get("object_name"), rev.get("field"))] == rev["id"]
        if obj_ok and fld_ok and dir_ok and current:
            candidates.append(rev)
        else:
            why = []
            if not obj_ok:
                why.append(f"object {rev.get('object_kind')}/{rev.get('object_name')} is not the {upstream or 'implicated'} upstream")
            if not fld_ok:
                why.append(f"field {rev.get('field')} cannot produce '{mode}'")
            if not dir_ok:
                why.append(dir_why)
            if not current:
                why.append("superseded by a later commit on the same field (not the live value)")
            rejected.append(f"{rev.get('id')} ({rev.get('commit_sha')}, {rev.get('object_kind')}/{rev.get('object_name')}): "
                            + "; ".join(why))

    ruled_out = list(rejected)
    ruled_out += _generic_ruled_out(scn, mode, sig, upstream, known)

    missing = _missing(kinds, need_trace=True)
    if not candidates:
        return dict(result, status="declined", upstream=upstream, cause=None, evidence=evidence,
                    candidates=[], ruled_out=ruled_out,
                    missing=missing + [f"no configuration revision on {upstream or 'the implicated object'} "
                                       f"touches a field that can cause '{mode}'"])

    # Group by commit: the same commit may change several fields (errata #3).
    by_commit = {}
    for rev in candidates:
        by_commit.setdefault(rev.get("commit_sha"), []).append(rev)
    commits = sorted(by_commit.items(), key=lambda kv: -len(kv[1]))
    if len(commits) > 1:
        return dict(result, status="needs_review", upstream=upstream, cause=None, evidence=evidence,
                    candidates=[_cause_from(c[1]) for c in commits], ruled_out=ruled_out, missing=missing,
                    question="Several commits change a field that can cause this. Which one should be attributed?")

    cause = _cause_from(commits[0][1])
    cause["intent_reading"] = ai_intent.get(commits[0][1][0]["id"])
    evidence = evidence + _corroborating(scn, cause, evidence)
    kinds = {e["kind"] for e in evidence}
    missing = _missing(kinds, need_trace=True)
    evidence = evidence + [{"kind": "revision", "id": r["id"],
                            "summary": f"{r['commit_sha']} by {r['author']}: {r['message']}"} for r in commits[0][1]]
    status = "attributed" if not missing else "needs_review"
    out = dict(result, upstream=upstream, cause=cause, evidence=evidence, candidates=[],
               ruled_out=ruled_out, missing=missing, status=status)
    if missing:
        out["question"] = "Evidence supports only a correlation. Confirm or correct the cause."
        out["correlated_only"] = True
    return out


def _cause_from(revs):
    main = revs[0]
    return {
        "object": f"{main.get('object_kind')}/{main.get('object_name')}",
        "field": main.get("field"),
        "previous_value": main.get("previous_value"),
        "current_value": main.get("current_value"),
        "change_event": main.get("commit_sha"),
        "revision_id": main.get("id"),
        "author": main.get("author"),
        "committed_at": main.get("committed_at"),
        "message": main.get("message"),
        "repository": main.get("repository"),
        "also_changed_in_same_commit": [
            {"field": r.get("field"), "previous_value": r.get("previous_value"), "current_value": r.get("current_value")}
            for r in revs[1:]],
    }


def _missing(kinds, need_trace):
    miss = []
    if "metric" not in kinds and "requests" not in kinds:
        miss.append("metric series")
    if "log" not in kinds:
        miss.append("log line")
    if need_trace and "span" not in kinds:
        miss.append("trace span (may be sampled out)")
    return miss


def _generic_ruled_out(scn, mode, sig, upstream, known):
    out = []
    pods = scn["context"]["pods"]
    if pods and all(p["ready"] for p in pods):
        out.append(f"pod failure: {len(pods)}/{len(pods)} pods Ready, none crash-looping")
    if mode != "deadline" and "deadline" not in sig:
        out.append("deadline exceeded: no 504 / UT flag in logs or spans")
    if mode != "ejection" and "ejection" not in sig:
        out.append("host ejection: no outlier ejections or UH flag")
    if mode == "pool_overflow":
        out.append("upstream down: overflow counters show the proxy refusing connections, the upstream is not crashing")
    if upstream:
        stem = "-".join(upstream.split("-")[:2])
        for s in known:
            if s != upstream and s.startswith(stem):
                out.append(f"{s}: near-identical name, separate object and owner; no evidence names it")
    return out


def _svc_of_pod(scn, pname):
    for p in scn["context"]["pods"]:
        if p["name"] == pname:
            return p["service"]
    return "service"


def _crashing_pod_name(scn, evidence):
    """Pod name from context first, then metric labels, then log text."""
    for e in evidence:
        if e["kind"] == "context" and e["id"].startswith("pod:"):
            return e["id"].split(":", 1)[1]
    ids = {e["id"] for e in evidence}
    for m in scn["metrics"]:
        if m["id"] in ids:
            lab = m.get("labels") or {}
            for k in ("pod", "pod_name", "k8s.pod.name", "kubernetes_pod_name"):
                if lab.get(k):
                    return str(lab[k])
    for log in scn["logs"]:
        if log["id"] in ids or "back-off" in (log.get("message") or "").lower():
            m = re.search(r"pod[ /:=\"']+([a-z0-9][a-z0-9-]{5,})", log.get("message") or "", re.I)
            if m:
                return m.group(1)
    for sp in scn["spans"]:
        pod = (sp.get("attributes") or {}).get("k8s.pod.name")
        if sp["id"] in ids and pod:
            return str(pod)
    return None


def _corroborating(scn, cause, evidence):
    """Impact metric (failed requests) and log lines that name the exact cause
    object. Exact object name only: 'ledger-service' never matches 'ledger-service-canary'."""
    have = {e["id"] for e in evidence}
    out = []
    if not any(e["kind"] in ("metric", "requests") for e in evidence):
        for m in scn["metrics"]:
            if m["id"] not in have and "error" in m["name"].lower() and (m.get("value") or 0) > 0:
                out.append({"kind": "metric", "id": m["id"], "summary": f"impact: {m['name']} = {m['value']} {m.get('labels')}"})
                break
    obj = cause["object"].lower()
    name = obj.split("/", 1)[-1]
    for log in scn["logs"]:
        msg = (log.get("message") or "").lower()
        if log["id"] in have:
            continue
        if obj in msg or re.search(rf"(?<![a-z0-9-]){re.escape(name)}(?![a-z0-9-])", msg) and \
                (cause.get("field") or "").split(".")[-1].lower() in msg:
            out.append({"kind": "log", "id": log["id"], "summary": "names the cause object: " + (log.get("message") or "")[:140]})
    return out
