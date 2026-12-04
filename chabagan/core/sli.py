"""PERSON 1 — R1 (indicator, exclusions, burn rate, budget).

Everything is driven by the settings dict, never by constants:
objective, window, ladder thresholds and which exclusions are on.
"""

EXCLUSION_ORDER = ["canary", "mesh_rejected", "retried_attempts"]


def _is_excluded(req, rule):
    if rule == "canary":
        return bool(req["is_canary"])
    if rule == "mesh_rejected":
        return bool(req["mesh_rejected"])
    if rule == "retried_attempts":
        return req["attempt"] > 1
    raise ValueError(rule)


def _user_view(requests, rules):
    """Count user-visible requests after applying `rules`.

    If requests carry a request_id, a user request is the group of its
    attempts and its outcome is the final attempt's outcome. Otherwise
    attempt_number == 1 rows stand for the user request (retry rows are
    the extra internal attempts of a request that already failed)."""
    total = failed = 0
    for r in requests:
        if any(_is_excluded(r, rule) for rule in rules):
            continue
        total += 1
        if not r["ok"]:
            failed += 1
    return total, failed


def _group_by_request_id(requests):
    groups = {}
    for r in requests:
        groups.setdefault(r["request_id"], []).append(r)
    merged = []
    for attempts in groups.values():
        attempts.sort(key=lambda a: a["attempt"])
        first, last = attempts[0], attempts[-1]
        merged.append(dict(first, ok=last["ok"], attempt=1,
                           _retries=len(attempts) - 1))
    return merged


def compute_indicator(requests, edge_services, settings):
    """Returns the full R1 picture for one service/edge path."""
    enabled = [r for r in EXCLUSION_ORDER
               if settings["exclusions"].get(r, {}).get("enabled", True)]

    edge = [r for r in requests if not edge_services or r["service"] in edge_services]
    off_edge = len(requests) - len(edge)

    has_request_id = edge and all(r.get("request_id") for r in edge)
    attempts_total = len(edge)
    attempts_failed = sum(1 for r in edge if not r["ok"])
    retry_attempts = sum(1 for r in edge if r["attempt"] > 1)

    base = _group_by_request_id(edge) if has_request_id else edge
    # With request ids the retry rule is applied by grouping, not by row filter.
    rules = [r for r in enabled if not (has_request_id and r == "retried_attempts")]

    raw_total, raw_failed = _user_view(edge, [])
    user_total, user_failed = _user_view(base, rules)

    exclusions = []
    for rule in EXCLUSION_ORDER:
        is_on = rule in enabled
        removed = sum(1 for r in edge if _is_excluded(r, rule))
        removed_failed = sum(1 for r in edge if _is_excluded(r, rule) and not r["ok"])
        others = [x for x in rules if x != rule]
        source = edge if (rule == "retried_attempts") else base
        t, f = _user_view(source, others)
        exclusions.append({
            "rule": rule,
            "enabled": is_on,
            "explain": settings["exclusions"].get(rule, {}).get("explain", ""),
            "removed": removed,
            "removed_failed": removed_failed,
            "error_rate_without_this_exclusion": _rate(f, t),
            "sli_without_this_exclusion": 1 - _rate(f, t),
        })

    canary = [r for r in edge if r["is_canary"]]
    shed = [r for r in edge if r["mesh_rejected"]]
    first_attempts = [r for r in edge if r["attempt"] == 1]

    error_rate = _rate(user_failed, user_total)
    internal_rate = _rate(attempts_failed, attempts_total)
    return {
        "measured_at": "edge request path",
        "edge_services": sorted(edge_services) if edge_services else "all",
        "off_edge_removed": off_edge,
        "raw_total": raw_total,
        "raw_failed": raw_failed,
        "raw_error_rate": _rate(raw_failed, raw_total),
        "user_total": user_total,
        "user_failed": user_failed,
        "error_rate": error_rate,
        "sli": 1 - error_rate,
        "exclusions": exclusions,
        "grouping": "request_id" if has_request_id else "attempt_number",
        "internal": {
            "attempts_total": attempts_total,
            "attempts_failed": attempts_failed,
            "retry_attempts": retry_attempts,
            "internal_error_rate": internal_rate,
            # Part I reading (Section 13 D): ratio of internal to user-visible rates.
            "amplification_rate_ratio": (internal_rate / error_rate) if error_rate else None,
            # Errata #4 reading: attempts per failed user request and load amplification.
            "attempts_per_failed_request": (
                (sum(1 for r in edge if not r["ok"]) / max(1, sum(1 for r in first_attempts if not r["ok"])))
                if retry_attempts else 1.0),
            "load_amplification": attempts_total / max(1, attempts_total - retry_attempts),
        },
        "canary_health": {
            "requests": len(canary),
            "failed": sum(1 for r in canary if not r["ok"]),
            "error_rate": _rate(sum(1 for r in canary if not r["ok"]), len(canary)),
        },
        "shed": {"requests": len(shed), "rate": _rate(len(shed), len(edge))},
    }


def _rate(failed, total):
    return failed / total if total else 0.0


def burn_rate(error_rate, objective):
    budget = 1 - objective
    return error_rate / budget if budget > 0 else float("inf")


def evaluate_ladder(error_rate, objective, observed_span_s, settings):
    """Multi-window multi-burn-rate ladder.

    The fixture only covers `observed_span_s`. For windows longer than the
    data we show BOTH assumptions; settings['long_window_assumption'] decides."""
    decide_by = settings.get("long_window_assumption", "sustained")
    single = burn_rate(error_rate, objective)

    def window_burn(window_s, assumption):
        if window_s <= observed_span_s or assumption == "sustained":
            return single
        # clean prior: the failures we saw are the only failures in the window
        return burn_rate(error_rate * observed_span_s / window_s, objective)

    tiers = []
    for t in settings["burn_ladder"]:
        row = {"tier": t["tier"], "long_s": t["long_s"], "short_s": t["short_s"],
               "threshold": t["threshold"]}
        for assumption in ("sustained", "clean_prior"):
            lb = window_burn(t["long_s"], assumption)
            sb = window_burn(t["short_s"], assumption)
            row[assumption] = {"long_burn": lb, "short_burn": sb,
                               "fires": lb >= t["threshold"] and sb >= t["threshold"]}
        # observed_short: a tier is only evaluated if its SHORT window is covered by real data;
        # the long window is extrapolated as sustained (Appendix C: "if the rate held").
        covered = t["short_s"] <= observed_span_s
        row["observed_short"] = dict(row["sustained"], fires=covered and row["sustained"]["fires"],
                                     evaluable=covered,
                                     note=None if covered else f"needs {t['short_s'] // 60} min of data; fixture has {int(observed_span_s // 60)} min")
        row["fires"] = row[decide_by]["fires"]
        tiers.append(row)

    fired = [t["tier"] for t in tiers if t["fires"]]
    return {
        "objective": objective,
        "allowed_error_rate": 1 - objective,
        "single_window_burn": single,
        "single_window_s": observed_span_s,
        "decided_by_assumption": decide_by,
        "tiers": tiers,
        "fired_tiers": fired,
        "pages": bool(fired),
        "page_reason": (f"tier {fired[0]} fired: long and short windows both >= "
                        f"{tiers[fired[0]-1]['threshold']}x" if fired else "no tier has both windows over threshold"),
    }


def error_budget(user_failed, objective, window_days, rps):
    budget_requests = (1 - objective) * rps * window_days * 86400
    consumed = user_failed / budget_requests if budget_requests else 1.0
    return {
        "window_days": window_days,
        "budget_failed_requests": round(budget_requests),
        "consumed_failed_requests": user_failed,
        "consumed_fraction": consumed,
        "remaining_fraction": max(0.0, 1 - consumed),
        "assumption": "budget fresh at the start of this incident; 30-day request volume at the fixture's request rate",
    }


def metric_path(metrics, settings):
    """Second, independent path to the same answer (Appendix A.3)."""
    def is_counter(m, name):
        return m["name"] == name and m.get("type") != "gauge"

    totals = [m for m in metrics if is_counter(m, "http_requests_total")]
    errors = [m for m in metrics if is_counter(m, "http_requests_errors_total")]
    if not totals:
        return {"available": False, "reason": "no http_requests_total series in the fixture"}

    ex = settings["exclusions"]

    def excluded(m):
        lab = {k: str(v).lower() for k, v in (m.get("labels") or {}).items()}
        if ex.get("canary", {}).get("enabled", True) and (
                lab.get("rollout") == "canary" or lab.get("canary") == "true" or lab.get("subset") == "canary"):
            return "canary"
        if ex.get("mesh_rejected", {}).get("enabled", True) and (
                lab.get("status") == "429" or lab.get("response_code") == "429" or "rl" == lab.get("response_flags")):
            return "mesh_rejected"
        return None

    def split(series):
        labelled = [m for m in series if any(k in (m.get("labels") or {})
                                             for k in ("rollout", "canary", "subset", "status", "response_code"))]
        unlabelled = [m for m in series if m not in labelled]
        return labelled, unlabelled

    tl, tu = split(totals)
    el, eu = split(errors)
    raw_total = sum(m["value"] for m in (tu or tl))
    raw_err = sum(m["value"] for m in (eu or el))
    # Totals may be split by rollout but not by status: only exclude what the label proves.
    f_total = sum(m["value"] for m in (tl or tu) if excluded(m) is None)
    removed_from_total = {}
    for m in (el or eu):
        why = excluded(m)
        if why:
            removed_from_total[why] = removed_from_total.get(why, 0) + m["value"]
    f_err = sum(m["value"] for m in (el or eu) if excluded(m) is None)
    if not tl and removed_from_total.get("mesh_rejected"):
        f_total -= removed_from_total["mesh_rejected"]
    return {
        "available": True,
        "raw_total": raw_total, "raw_errors": raw_err,
        "raw_error_rate": _rate(raw_err, raw_total),
        "filtered_total": f_total, "filtered_errors": f_err,
        "filtered_error_rate": _rate(f_err, f_total),
        "removed_errors_by_rule": removed_from_total,
        "series_used": [m["id"] for m in totals + errors],
    }
