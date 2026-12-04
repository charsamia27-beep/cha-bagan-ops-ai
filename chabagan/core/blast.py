"""PERSON 1 — R3 (blast radius, internal vs user-visible, severity).

Severity comes from measured impact and burn rate, never from how many
error lines a service logged."""


def blast_radius(scn, indicator, attribution):
    edge = set(scn["context"]["edge_services"])
    routes = {}
    for r in scn["requests"]:
        if r["attempt"] != 1:
            continue
        key = (r["service"], r["route"])
        d = routes.setdefault(key, {"service": r["service"], "route": r["route"],
                                    "requests": 0, "failed": 0, "on_edge": (not edge) or r["service"] in edge})
        d["requests"] += 1
        if not r["ok"]:
            d["failed"] += 1
    affected_routes = [dict(v, error_rate=v["failed"] / v["requests"]) for v in routes.values() if v["failed"]]

    services = sorted({r["service"] for r in affected_routes})
    upstream = attribution.get("upstream")
    if upstream and upstream not in services:
        services.append(upstream)

    subset = None
    mode = attribution.get("mode")
    if mode == "pod_crash" and attribution.get("cause"):
        subset = {"kind": "pod", "name": attribution["cause"]["object"]}
    elif mode == "canary_failure":
        subset = {"kind": "canary", "name": "canary subset",
                  "requests": indicator["canary_health"]["requests"]}
    elif mode == "rate_limited":
        subset = {"kind": "shed requests", "name": "local rate limiter",
                  "requests": indicator["shed"]["requests"]}

    return {
        "services": services,
        "routes": sorted(affected_routes, key=lambda x: -x["failed"]),
        "subset": subset,
        "user_visible_requests": indicator["user_total"],
        "user_visible_failed": indicator["user_failed"],
        "user_visible_error_rate": indicator["error_rate"],
        "internal_error_rate": indicator["internal"]["internal_error_rate"],
        "retry_amplification": indicator["internal"],
        "budget_charged_on": "user-visible failures only (retried attempts are not charged twice)",
    }


def severity(indicator, ladder, attribution, blast):
    """SEV-1 page / SEV-2 subset / SEV-3 no user impact / UNATTRIBUTED."""
    mode = attribution.get("mode")
    if ladder["pages"]:
        tier = ladder["fired_tiers"][0]
        return "SEV-1", (f"user-visible error rate {indicator['error_rate']:.2%} = "
                         f"{ladder['tiers'][tier-1][ladder['decided_by_assumption']]['short_burn']:.1f}x burn "
                         f"(assumption: {ladder['decided_by_assumption']}); "
                         f"{ladder['page_reason']}")
    if attribution.get("status") == "declined":
        return "UNATTRIBUTED", "anomaly detected but the evidence does not support a specific cause"
    if blast.get("subset"):
        s = blast["subset"]
        return "SEV-2", (f"degradation confined to a subset ({s['kind']}: {s['name']}); "
                         f"user-visible burn {ladder['single_window_burn']:.2f}x is below every page threshold")
    if indicator["user_failed"] and ladder["single_window_burn"] >= 1:
        return "SEV-2", (f"user-visible burn {ladder['single_window_burn']:.2f}x above 1x on one route set "
                         "but no tier fires on both windows")
    return "SEV-3", "configuration or health anomaly with no measured user-visible impact"


def is_anomaly(indicator, attribution):
    return bool(indicator["raw_failed"] or attribution.get("mode"))
