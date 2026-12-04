"""R8 - SLO evaluation over 72 h of 1-minute cumulative counters.

Handles: counter resets (a drop means the process restarted; the new value
is the increase), scrape gaps (None points -> no-data alert, never treated
as zero), the four burn tiers on REAL long windows, a latency SLI from
histogram buckets, a per-merchant SLI, a low-traffic guard, and both
budgeting methods (occurrences and timeslices). Everything is pure
arithmetic over lists; the series come through the MetricsQuery port.
"""
import re


# ---------------------------------------------------------------- selectors
def matches(series, sel):
    """sel = {"name": str, "labels": {k: v or "~regex"}, "absent": [label, ...]}"""
    if series["name"] != sel["name"]:
        return False
    lab = series.get("labels") or {}
    for k, want in (sel.get("labels") or {}).items():
        have = lab.get(k)
        if have is None:
            return False
        if isinstance(want, str) and want.startswith("~"):
            if not re.fullmatch(want[1:], str(have)):
                return False
        elif str(have) != str(want):
            return False
    return not any(a in lab for a in sel.get("absent", []))


def selector_to_promql(sel, window="5m", fn="increase"):
    parts = []
    for k, v in (sel.get("labels") or {}).items():
        parts.append(f'{k}=~"{v[1:]}"' if isinstance(v, str) and v.startswith("~") else f'{k}="{v}"')
    for a in sel.get("absent", []):
        parts.append(f'{a}=""')
    return f'sum({fn}({sel["name"]}{{{",".join(parts)}}}[{window}]))'


# ---------------------------------------------------------------- increments
def increments(values):
    """Cumulative counter -> per-step increase. Returns (incs, resets, gaps).
    incs[i] is the increase INTO point i (incs[0] = None)."""
    incs = [None] * len(values)
    resets, gaps = [], []
    prev = None
    for i, v in enumerate(values):
        if v is None:
            gaps.append(i)
            incs[i] = None
            continue
        if prev is None:
            incs[i] = None if i == 0 else None  # first point after a gap: unknown increase
        elif v < prev:
            resets.append(i)
            incs[i] = v           # restarted from zero
        else:
            incs[i] = v - prev
        prev = v
    return incs, resets, gaps


def sum_incs(series_list):
    """Element-wise sum of several series' increments (None if all None)."""
    if not series_list:
        return []
    n = len(series_list[0]["incs"])
    out = [None] * n
    for s in series_list:
        for i, x in enumerate(s["incs"]):
            if x is not None:
                out[i] = (out[i] or 0) + x
    return out


class Prefix:
    """O(1) window sums over a per-minute list with gaps."""

    def __init__(self, xs):
        self.s = [0.0]
        self.missing = [0]
        for x in xs:
            self.s.append(self.s[-1] + (x or 0))
            self.missing.append(self.missing[-1] + (1 if x is None else 0))

    def window(self, end_idx, minutes):
        """sum over points (end_idx-minutes, end_idx]"""
        lo = max(0, end_idx - minutes + 1)
        return self.s[end_idx + 1] - self.s[lo], self.missing[end_idx + 1] - self.missing[lo], end_idx - lo + 1


# ---------------------------------------------------------------- evaluator
def evaluate_slo(slo, series, end_idx, ladder, objective_override=None):
    """slo: {"id","kind": availability|latency|ratio, "good": [sel], "bad": [sel], "total": [sel],
             "objective", "min_events_per_hour"}"""
    objective = objective_override or slo["objective"]
    budget = 1 - objective
    pick = lambda sels: [s for s in series if any(matches(s, sel) for sel in sels)]
    good_s, bad_s, total_s = pick(slo.get("good", [])), pick(slo.get("bad", [])), pick(slo.get("total", []))
    good, bad = sum_incs(good_s), sum_incs(bad_s)
    if slo["kind"] == "latency":
        total = sum_incs(total_s)
        bad = [None if (t is None or g is None) else max(0, t - g) for t, g in zip(total, good)]
    else:
        total = [None if (g is None and b is None) else (g or 0) + (b or 0) for g, b in zip(good, bad)]
    P_bad, P_tot = Prefix(bad), Prefix(total)

    tiers = []
    for t in ladder:
        lm, sm = t["long_s"] // 60, t["short_s"] // 60
        lb, lmiss, _ = P_bad.window(end_idx, lm)
        lt, _, _ = P_tot.window(end_idx, lm)
        sb, smiss, _ = P_bad.window(end_idx, sm)
        st, _, _ = P_tot.window(end_idx, sm)
        lr, sr = (lb / lt if lt else 0.0), (sb / st if st else 0.0)
        lburn, sburn = lr / budget, sr / budget
        low_traffic = slo.get("min_events_per_hour") and lt < slo["min_events_per_hour"] * (lm / 60)
        fires = lburn >= t["threshold"] and sburn >= t["threshold"] and not low_traffic
        tiers.append({"tier": t["tier"], "long_min": lm, "short_min": sm, "threshold": t["threshold"],
                      "long_burn": lburn, "short_burn": sburn, "long_events": lt, "short_events": st,
                      "missing_points_long": lmiss, "missing_points_short": smiss,
                      "low_traffic_guard": bool(low_traffic), "fires": fires})
    # timeslices: a minute is bad if its own ratio breaks the objective
    slices = good_slices = 0
    for b, t in zip(bad[max(0, end_idx - 30 * 1440 + 1):end_idx + 1], total[max(0, end_idx - 30 * 1440 + 1):end_idx + 1]):
        if t:
            slices += 1
            if (b or 0) / t <= budget:
                good_slices += 1
    occ_bad, _, _ = P_bad.window(end_idx, len(bad))
    occ_tot, _, _ = P_tot.window(end_idx, len(total))
    resets = sorted({r for s in good_s + bad_s + total_s for r in s["resets"]})
    gaps = sorted({g for s in good_s + bad_s + total_s for g in s["gaps"]})
    return {
        "slo_id": slo["id"], "kind": slo["kind"], "objective": objective, "description": slo.get("description", ""),
        "series_used": [s["id"] for s in good_s + bad_s + total_s],
        "queries": {"good": [selector_to_promql(x) for x in slo.get("good", [])],
                    "bad": [selector_to_promql(x) for x in slo.get("bad", [])],
                    "total": [selector_to_promql(x) for x in slo.get("total", [])]},
        "tiers": tiers, "fired_tiers": [t["tier"] for t in tiers if t["fires"]],
        "occurrences": {"bad": occ_bad, "total": occ_tot, "sli": 1 - (occ_bad / occ_tot if occ_tot else 0)},
        "timeslices": {"good_minutes": good_slices, "minutes": slices,
                       "sli": good_slices / slices if slices else 1.0},
        "budgeting_method": slo.get("budgeting_method", "occurrences"),
        "counter_resets_handled": resets, "scrape_gaps": gaps,
        "bad_per_minute": bad, "total_per_minute": total,
    }


def alert_timeline(slo_eval, ladder_tiers=(1,), step_s=60, start_epoch=0, budget=None):
    """Walk every minute and report when page alerts fire/clear (tier 1 by default)."""
    bad, total = slo_eval["bad_per_minute"], slo_eval["total_per_minute"]
    budget = budget or (1 - slo_eval["objective"])
    Pb, Pt = Prefix(bad), Prefix(total)
    events, firing = [], False
    for i in range(len(bad)):
        lb, _, _ = Pb.window(i, 60)
        lt, _, _ = Pt.window(i, 60)
        sb, _, _ = Pb.window(i, 5)
        st, _, _ = Pt.window(i, 5)
        on = lt and st and (lb / lt) / budget >= 14.4 and (sb / st) / budget >= 14.4
        if on and not firing:
            events.append({"at": start_epoch + i * step_s, "event": "fired", "idx": i})
        if firing and not on:
            events.append({"at": start_epoch + i * step_s, "event": "cleared", "idx": i})
        firing = bool(on)
    return events


def no_data_alerts(gaps, start_epoch, step_s=60):
    """Group consecutive gap points into no-data alerts that fire and clear."""
    out = []
    for g in gaps:
        if out and g == out[-1]["last_idx"] + 1:
            out[-1]["last_idx"] = g
        else:
            out.append({"first_idx": g, "last_idx": g})
    for a in out:
        a["fired_at"] = start_epoch + a["first_idx"] * step_s
        a["cleared_at"] = start_epoch + (a["last_idx"] + 1) * step_s
        a["minutes"] = a["last_idx"] - a["first_idx"] + 1
        a["condition"] = "no samples for the SLI series (scrape gap); not counted as zero"
    return out


def first_bad_minute(per_minute_bad, per_minute_total, budget, start_idx=0):
    for i in range(start_idx, len(per_minute_bad)):
        b, t = per_minute_bad[i], per_minute_total[i]
        if t and (b or 0) / t > budget * 10:
            return i
    return None


def openslo_yaml(slo, service="payments-api"):
    method = "Timeslices" if slo.get("budgeting_method") == "timeslices" else "Occurrences"
    good = selector_to_promql(slo["good"][0], "1m", "rate") if slo.get("good") else ""
    tot_sel = slo.get("total") or slo.get("good", []) + slo.get("bad", [])
    total = " + ".join(selector_to_promql(s, "1m", "rate") for s in tot_sel)
    return (f"apiVersion: openslo/v1\nkind: SLO\nmetadata:\n  name: {slo['id']}\nspec:\n  service: {service}\n"
            f"  description: \"{slo.get('description', '')}\"\n  budgetingMethod: {method}\n"
            f"  timeWindow:\n    - duration: 30d\n      isRolling: true\n"
            f"  objectives:\n    - target: {slo['objective']}\n  indicator:\n    metadata:\n      name: {slo['id']}-sli\n"
            f"    spec:\n      ratioMetric:\n        good:\n          metricSource:\n            type: Prometheus\n"
            f"            spec:\n              query: '{good}'\n        total:\n          metricSource:\n"
            f"            type: Prometheus\n            spec:\n              query: '{total}'\n")


def prometheus_rules(slo, ladder):
    lines = ["groups:", f"  - name: {slo['id']}-burn", "    rules:"]
    budget = 1 - slo["objective"]
    bad = " + ".join(selector_to_promql(s, "{w}") for s in slo.get("bad", [])) or "0"
    tot_sel = slo.get("total") or slo.get("good", []) + slo.get("bad", [])
    tot = " + ".join(selector_to_promql(s, "{w}") for s in tot_sel)
    for t in ladder:
        lw, sw = f"{t['long_s'] // 60}m", f"{t['short_s'] // 60}m"
        expr = (f"(({bad.replace('{w}', lw)}) / ({tot.replace('{w}', lw)})) > ({t['threshold']} * {budget:g}) and "
                f"(({bad.replace('{w}', sw)}) / ({tot.replace('{w}', sw)})) > ({t['threshold']} * {budget:g})")
        lines += [f"      - alert: {slo['id']}-burn-tier{t['tier']}", f"        expr: {expr}",
                  f"        labels: {{severity: page, tier: '{t['tier']}'}}"]
    return "\n".join(lines) + "\n"
