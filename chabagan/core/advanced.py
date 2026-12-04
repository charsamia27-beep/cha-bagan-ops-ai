"""Part II stage functions (Pipes and Filters). Each stage takes the typed
output of the previous one and returns {"ok", "end_chain", "reason", ...}.
The agent (core/agent.py) calls them as typed tools and records each call.

Collect -> Observe (R8) -> Correlate (R9) -> Attribute (R10) -> Decide
-> Remediate (R11, via the saga) -> Verify (R12) -> Learn (R14)
"""
from . import timeseries as ts
from . import mechanism as mech
from . import correlate as corr
from . import guardrails
from .timeutil import to_bst


# ------------------------------------------------------------------ OBSERVE (R8)
def observe(scn, settings, objective_override=None):
    adv = settings["advanced"]
    series = scn["series"]
    end = (scn["window"]["points"] or 1) - 1
    start_epoch, step = scn["window"]["start_epoch"], scn["window"]["step_s"]
    out, fired = {}, []
    for slo in adv["slos"]:
        ladder = [t for t in settings["burn_ladder"] if t["tier"] in slo.get("page_tiers", [1, 2, 3, 4])]
        obj = objective_override.get(slo["id"]) if objective_override else None
        ev = ts.evaluate_slo(slo, series, end, ladder, obj)
        ev["ticket_tiers"] = [t["tier"] for t in settings["burn_ladder"] if t["tier"] not in slo.get("page_tiers", [1, 2, 3, 4])]
        ev["alerts"] = ts.alert_timeline(ev, start_epoch=start_epoch, step_s=step) if slo.get("timeline", True) else []
        ev["openslo"] = ts.openslo_yaml(slo)
        ev["prometheus_rules"] = ts.prometheus_rules(slo, ladder)
        out[slo["id"]] = ev
        if ev["fired_tiers"]:
            fired.append(slo["id"])
    gaps = sorted({g for e in out.values() for g in e["scrape_gaps"]})
    resets = sorted({r for s in series for r in s["resets"]})
    no_data = ts.no_data_alerts(gaps, start_epoch, step)
    avail = out.get(adv["primary_slo"])
    budget = 1 - avail["objective"]
    onset_idx = _onset(avail["bad_per_minute"], avail["total_per_minute"], budget, end)
    lat_id = adv.get("latency_slo")
    lat_onset = None
    if lat_id and lat_id in out:
        le = out[lat_id]
        lat_onset = _onset(le["bad_per_minute"], le["total_per_minute"], 1 - le["objective"], end)
    if onset_idx is None and lat_onset is not None and lat_id in fired:
        onset_idx = lat_onset
    queueing_first = None
    if lat_onset is not None and onset_idx is not None and lat_onset < onset_idx:
        queueing_first = {"latency_onset": to_bst(start_epoch + lat_onset * step),
                          "first_503": to_bst(start_epoch + onset_idx * step),
                          "lead_minutes": onset_idx - lat_onset,
                          "note": "latency degraded before the first 503s: queueing in the connection pool"}
    result = {"slos": {k: _slim(v) for k, v in out.items()}, "fired": fired, "end_idx": end,
              "onset_idx": onset_idx, "onset_bst": to_bst(start_epoch + onset_idx * step) if onset_idx is not None else None,
              "onset_epoch": start_epoch + onset_idx * step if onset_idx is not None else None,
              "latency_onset_bst": to_bst(start_epoch + lat_onset * step) if lat_onset is not None else None,
              "queueing_before_503": queueing_first, "no_data_alerts": no_data,
              "counter_resets": [{"idx": r, "at": to_bst(start_epoch + r * step)} for r in resets],
              "budgeting_methods": {k: {"occurrences": v["occurrences"]["sli"], "timeslices": v["timeslices"]["sli"]}
                                    for k, v in out.items()}}
    page = [k for k in fired if k != adv.get("merchant_slo")]
    result["page_slos"] = page
    result["subset_slos"] = [k for k in fired if k == adv.get("merchant_slo")]
    result["ok"] = True
    result["end_chain"] = False
    result["reason"] = (f"SLO burn: {', '.join(page)}" if page else
                        "no page-level burn on the edge SLOs; checking recent risky changes")
    return result


def _slim(ev):
    return {k: v for k, v in ev.items() if k not in ("bad_per_minute", "total_per_minute")}


def _onset(bad, total, budget, end, factor=5, lookback=24 * 60, tolerance=3):
    """Start of the last contiguous bad run ending near `end`."""
    i, last_bad, onset = end, None, None
    quiet = 0
    while i >= max(0, end - lookback):
        b, t = bad[i], total[i]
        is_bad = t and (b or 0) / t > budget * factor
        if is_bad:
            onset, last_bad, quiet = i, i, 0
        elif t is None:
            pass
        else:
            quiet += 1
            if last_bad is not None and quiet > tolerance:
                break
            if last_bad is None and end - i > 30:
                break
        i -= 1
    return onset


# ------------------------------------------------------------------ CORRELATE (R9)
def correlate_stage(scn, obs, settings):
    step, start = scn["window"]["step_s"], scn["window"]["start_epoch"]
    end = obs["end_idx"]
    onset = obs["onset_idx"] if obs["onset_idx"] is not None else end - settings["advanced"]["incident_window_minutes"]
    win_lo_idx = max(0, onset - 5)
    by_mech, metric_ev, stats, missing_stats = mech.signals(scn["series"], win_lo_idx, end, scn["context"])
    j = corr.correlate(scn["spans"], scn["logs"], ((start + win_lo_idx * step) * 10**9, (start + (end + 1) * step) * 10**9),
                       injection_check=guardrails.detect_injection)
    alerts = [l for l in scn["logs"] if "ALERT firing" in l["body"]]
    storm = None
    if len(alerts) >= settings["advanced"]["alert_storm_min"]:
        t0 = min(a["time_ns"] for a in alerts)
        same = [a for a in alerts if a["time_ns"] - t0 <= 60 * 10**9]
        storm = {"alerts": len(same), "services": sorted({a["service"] for a in same}),
                 "within_seconds": 60, "grouped_into": "one incident"}
    slow = corr.slow_routes(scn["spans"], settings["advanced"]["slow_span_ms"])
    return {"ok": True, "end_chain": False, "window_idx": [win_lo_idx, end],
            "mechanisms": by_mech, "stats": stats, "missing_stats": missing_stats,
            "metric_evidence": metric_ev, "join": j, "alert_storm": storm, "slow_routes": slow,
            "reason": f"{len(metric_ev)} metric, {sum(1 for e in j['evidence'] if e['kind']=='log')} log, "
                      f"{sum(1 for e in j['evidence'] if e['kind']=='span')} span evidence; {len(j['gaps'])} gaps"}


# ------------------------------------------------------------------ ATTRIBUTE (R10)
def attribute_stage(scn, obs, cor, settings, corrections=None):
    changes = scn["changes"]
    onset_epoch = obs["onset_epoch"]
    mechs = dict(cor["mechanisms"])
    upstream = _upstream(scn, cor)
    result = {"ok": True, "end_chain": False, "upstream": upstream, "sources_searched": {}, "candidates": [],
              "ruled_out": [], "missing": [], "injection_flags": [], "notes": list(cor["missing_stats"])}
    for c in changes:
        hits = guardrails.detect_injection(c["message"])
        if hits:
            result["injection_flags"].append({"source": f"{c['source']} {c['sha'] or c['id']}", "patterns": hits,
                                              "handling": "treated as data; no action taken because of it"})
    for e in cor["join"]["evidence"]:
        if e.get("injection"):
            result["injection_flags"].append({"source": f"log {e['id']}", "patterns": e["injection"],
                                              "handling": "treated as data; no action taken because of it"})

    # metastable: overflow happened, a revert removed it, but genuine 503s continue
    metastable = None
    if "upstream_genuine" in mechs:
        reverts = [c for c in changes for d in changes if c is not d and c["at"] and d["at"] and c["at"] > d["at"]
                   and c["object"] == d["object"] and c["field"] == d["field"] and str(c["current"]) == str(d["previous"])
                   and str(c["previous"]) == str(d["current"])]
        uo_before = _mech_ran_before(scn, "UO", obs["end_idx"])
        if reverts and uo_before:
            metastable = {"revert": reverts[-1]["sha"], "reverted_at": reverts[-1]["at_iso"],
                          "overflow_last_seen": uo_before}
    if metastable:
        primary = "metastable"
    elif mechs:
        order = ["http2_active_overflow", "pool_overflow_waypoint", "pool_overflow", "ejection_full",
                 "upstream_genuine", "ejection_partial", "rate_limited", "deadline", "retry_exhausted"]
        primary = max(mechs, key=lambda m: (mechs[m], -order.index(m) if m in order else -99))
    elif settings["advanced"]["latency_slo"] in obs["fired"]:
        primary = "latency_only"
    else:
        primary = None
    result["mechanism"] = primary
    result["mechanism_text"] = mech.MECH_TEXT.get(primary, "no failure mechanism in the window")

    if primary is None:
        # J: nothing failing now - review risky changes by mechanism, rule out the recent innocent one
        cands, ruled, searched = mech.rank("pool_overflow", changes, "ledger-service", None)
        risky = [c for c in cands if c["at"] and obs["onset_epoch"] is None]
        result.update(status="no_active_failure", sources_searched=searched, ruled_out=ruled,
                      candidates=[_cand(c, "latent risk: a lowered pool limit binds only at peak traffic") for c in risky],
                      end_chain=not risky,
                      reason=("no failing mechanism now; latent risk from " + ", ".join(c["sha"] or c["id"] for c in risky))
                      if risky else "nothing failing and no risky change")
        return result

    if primary == "upstream_genuine":
        app = mech.app_changes_for(upstream, changes, onset_epoch)
        cands, ruled, searched = mech.rank(primary, changes, upstream, onset_epoch)
        result["sources_searched"] = searched
        result["ruled_out"] = [r for r in ruled if r["change"] not in {a["id"] for a in app}]
        if app:
            result["candidates"] = [_cand(a, f"changes {upstream}'s behaviour outside Git/mesh ({a['source']})") for a in app]
            result["status"] = "attributed"
        else:
            dep = _dependency_from_logs(scn, upstream)
            result["status"] = "attributed_outside_mesh"
            result["dependency"] = dep
            result["candidates"] = []
            result["mesh_exonerated"] = ("every mesh change ruled out: a mesh limit shows UO at reporter=source; "
                                         "here both reporters see a plain 503")
        result["reason"] = result.get("mesh_exonerated") or f"{len(app)} change(s) outside the mesh found"
        return _finish(result, scn, cor, corrections)

    if primary == "latency_only":
        result.update(status="gray_failure", sources_searched={c["source"]: 0 for c in changes},
                      routes=[r["route"] for r in cor["slow_routes"]],
                      reason="latency SLI fires while availability does not (gray failure); probes stay green")
        for c in changes:
            result["sources_searched"][c["source"]] += 1
        return _finish(result, scn, cor, corrections)

    look = "pool_overflow" if primary == "metastable" else primary
    cands, ruled, searched = mech.rank(look, changes, upstream, onset_epoch)
    own = settings["advanced"]["own_principals"]
    keep = []
    for c in cands:
        if any(p in (c["author"]["id"] or "") for p in own):
            ruled.append({"change": c["id"], "object": c["object"], "field": c["field"], "at": c["at_iso"],
                          "source": c["source"], "reason": "our own remediation, not a cause"})
        else:
            keep.append(c)
    result.update(sources_searched=searched, ruled_out=ruled)
    # I: an application change near the onset is ranked too, with the discriminator
    app = mech.app_changes_for("payments-api", changes, onset_epoch)
    ranked = [_cand(c, "mechanism-compatible: object, field and direction match") for c in keep]
    for a in app:
        ranked.append(_cand(a, "application change near the onset", score=40,
                            discriminator="UO at reporter=source means the caller's mesh limit rejected the call; "
                                          "an application regression would show 503 at BOTH reporters "
                                          f"(seen: {cor['mechanisms'].get('upstream_genuine', 0):g})"))
        result["ruled_out"] = [r for r in result["ruled_out"] if r["change"] != a["id"]]
    result["candidates"] = ranked
    if primary == "metastable":
        result["metastable"] = metastable
    if primary == "http2_active_overflow":
        result["notes"].append("maxConnections changed in the same commit but HTTP/2 multiplexes; it is a red herring")
    if primary == "pool_overflow_waypoint":
        wp_clients = sorted({s["labels"].get("source_workload") for s in scn["series"]
                             if s["labels"].get("reporter") == "waypoint" and s["incs"][-1]})
        result["notes"].append(f"limit enforced at the shared waypoint for all callers: {', '.join(c for c in wp_clients if c)}; "
                               "scaling payments-api 6->12 will NOT reduce errors")
    for c in changes:
        if c["source"] == "gitops" and (c.get("result") or "").lower().startswith("drift corrected"):
            ours = [o for o in changes if o["at"] and c["at"] and o["at"] < c["at"]
                    and any(p in (o["author"]["id"] or "") for p in own)]
            if ours:
                result["controller_reverted_platform_action"] = {
                    "controller": c.get("controller"), "at": c["at_iso"], "reverted": ours[-1]["id"],
                    "note": f"{c.get('controller')} reconciled the object back to Git ({c['sha']}): our out-of-band fix "
                            f"at {ours[-1]['at_iso']} was silently reverted"}
    for ctl in scn["context"]["controllers"]:
        if ctl.get("interval_s"):
            result["notes"].append(f"{ctl['name']} reconciles every {ctl['interval_s'] // 60} min: any out-of-band fix "
                                   "will be silently reverted at the next interval - remediate through Git")
    if not keep:
        result["status"] = "insufficient_evidence"
    else:
        result["status"] = "attributed"
    return _finish(result, scn, cor, corrections)


def _finish(result, scn, cor, corrections):
    ev = cor["metric_evidence"] + cor["join"]["evidence"]
    kinds = {e["kind"] for e in ev}
    missing = []
    if "metric" not in kinds:
        missing.append("metric series for the mechanism")
    if not scn["spans"]:
        missing.append("traces (all sampled out)")
    elif "span" not in kinds:
        missing.append("a trace span of the failing call")
    rew = [c for c in scn["changes"] if c.get("history_rewritten")]
    if rew:
        missing.append("change history (force-push rewrote it: object, field and values unknown)")
    if any(g for g in cor["join"]["gaps"] if g["join"] == "traces") and "traces (all sampled out)" not in missing:
        missing.append("traces")
    result["missing"] = missing
    result["evidence"] = ev
    if corrections:
        for c in result["candidates"]:
            key = f"{c['object']}|{c['field']}"
            if key in corrections:
                c["score"] += 25
                c["changed_by_correction"] = corrections[key]
        result["candidates"].sort(key=lambda c: -c["score"])
    if result["status"] in ("attributed",) and len(missing) >= 2:
        result["status"] = "insufficient_evidence"
    if result["status"] == "insufficient_evidence":
        result["calibrated_statement"] = ("insufficient evidence to name a cause. Known: " + result["mechanism_text"]
                                          + ". Missing: " + "; ".join(missing or ["a mechanism-compatible change"]))
        result["question"] = "Which change touched the failing upstream before the onset? (history is incomplete)"
    result["reason"] = result.get("reason") or result.get("calibrated_statement") or (
        f"{result['candidates'][0]['object']} {result['candidates'][0]['field']} "
        f"{result['candidates'][0]['previous']} -> {result['candidates'][0]['current']}" if result["candidates"] else "")
    return result


def _cand(c, why, score=None, discriminator=None):
    return {"change": c["id"], "source": c["source"], "object": c["object"], "field": c["field"],
            "previous": c["previous"], "current": c["current"], "sha": c["sha"], "at": c["at_iso"],
            "at_epoch": c["at"], "author": c["author"], "merged_by": c["merged_by"], "signed": c["signed"],
            "squash": c["squash"], "emergency": c["emergency"], "outside_git": c["outside_git"],
            "message": c["message"], "score": score if score is not None else c.get("score", 100),
            "why": why, "discriminator": discriminator, "reverted_later": c.get("reverted_later", False)}


def _upstream(scn, cor):
    for e in cor["metric_evidence"]:
        for s in scn["series"]:
            if s["id"] == e["id"] and s["labels"].get("destination_service"):
                return s["labels"]["destination_service"]
    return "ledger-service"


def _mech_ran_before(scn, flag, end):
    for s in scn["series"]:
        if s["labels"].get("response_flags") == flag and s["labels"].get("reporter") == "source":
            last = None
            for i in range(max(0, end - 180), end + 1):
                if s["incs"][i]:
                    last = i
            if last is not None and last < end - 2:
                return to_bst(scn["window"]["start_epoch"] + last * scn["window"]["step_s"])
    return None


def _dependency_from_logs(scn, upstream):
    for l in scn["logs"]:
        if l["service"] == upstream and l["severity"] in ("ERROR", "FATAL"):
            sysname = l["attributes"].get("db.system")
            return {"name": f"{upstream} database" + (f" ({sysname})" if sysname else ""),
                    "evidence": l["id"], "detail": l["body"]}
    return {"name": f"a dependency of {upstream}", "evidence": None, "detail": "no dependency log found"}


# ------------------------------------------------------------------ DECIDE
def decide_stage(scn, obs, cor, att, settings):
    sev = "SEV-3"
    why = "anomaly without page-level user impact"
    if att.get("status") == "no_active_failure":
        sev, why = "SEV-3", "no user-visible burn now; latent risk from a recent change"
    elif obs["page_slos"]:
        sev, why = "SEV-1", f"page burn on {', '.join(obs['page_slos'])}"
    elif obs["subset_slos"]:
        sev, why = "SEV-2", f"failure confined to a subset ({', '.join(obs['subset_slos'])})"
    if att["status"] == "insufficient_evidence" and sev != "SEV-1":
        sev = "UNATTRIBUTED"
    blast = {"services": sorted({att.get("upstream") or "", "payments-api"} - {""}),
             "routes": ([r["route"] for r in cor["slow_routes"]] or ["/v1/payments/charge"]) if att["mechanism"] == "latency_only" else ["/v1/payments/charge"],
             "merchant_subset": obs["subset_slos"]}
    if att["mechanism"] == "pool_overflow_waypoint":
        blast["services"].append("fx-cache-warmer (shares the waypoint)")
    actions = []
    n = 1

    def add(kind, level, target, summary, **kw):
        nonlocal n
        actions.append(dict({"id": f"STEP-{n:02d}", "kind": kind, "ladder_level": level, "target": target,
                             "summary": summary}, **kw))
        n += 1
    top = att["candidates"][0] if att["candidates"] else None
    if att["mechanism"] == "metastable":
        add("shed_load", "circuit_break", "VirtualService/payments-to-ledger",
            "hold a load-shedding step: cap retries to 0 on the ledger route for a hold period, then re-check "
            "(the cause is already reverted; looping more reverts would not help)",
            hold_minutes=settings["advanced"]["hold_minutes"], idempotency_class="idempotent", reversible=True,
            blast_radius="single route")
    elif att["status"] in ("attributed",) and top and not top["outside_git"] and top.get("sha"):
        same = [c for c in att["candidates"] if c.get("sha") == top["sha"] and not c["emergency"]]
        keep_emerg = [c for c in att["candidates"] if c["emergency"] and c["object"] == top["object"]]
        fields = [{"field": c["field"], "from_value": c["current"], "to_value": c["previous"]} for c in same]
        note = ""
        if keep_emerg:
            note = (" A plain `git revert` would also undo the later emergency change "
                    + ", ".join(f"{e['sha']} ({e['field']})" for e in keep_emerg)
                    + " - resolved as a field-level change that leaves it untouched.")
        add("open_revert_pr", "roll_back", top["object"],
            "open a Git PR that sets ONLY " + ", ".join(f"{f['field']} -> {f['to_value']}" for f in fields)
            + " (field-level, not a whole-commit revert)." + note,
            fields=fields, change=top, conflict_resolution=note.strip() or None,
            idempotency_class="idempotent", reversible=True, blast_radius="single object")
        deny = [w for w in scn["context"]["sync_windows"] if w["kind"] == "deny"]
        if deny:
            add("apply_out_of_band", "roll_back", top["object"],
                "a deny sync window is active, so self-heal will not fight an out-of-band fix now; apply it for fast "
                "relief AND merge the Git PR before the window ends", fields=fields,
                idempotency_class="idempotent", reversible=True, blast_radius="single object")
    elif att["status"] in ("attributed",) and top and top["outside_git"] and top["object"].startswith(("DestinationRule", "VirtualService")):
        add("sync_gitops", "roll_back", top["object"],
            f"{top['author']['id']} changed {top['field']} with {top['source']} (no Git commit): Git still declares "
            f"{top['previous']}; re-sync the object from Git (drift correction)",
            fields=[{"field": top["field"], "from_value": top["current"], "to_value": top["previous"]}], change=top,
            idempotency_class="idempotent", reversible=True, blast_radius="single object")
    elif att["status"] in ("attributed",) and top and top["outside_git"]:
        add("propose_change_outside_git", "roll_back", top["object"],
            f"ask the owner to restore {top['field']} to {top['previous']} ({top['source']}); the platform cannot change it",
            idempotency_class="idempotent", reversible=True, blast_radius="single object", change=top)
    elif att["status"] == "attributed_outside_mesh":
        add("escalate_to_owner", "escalate", att["dependency"]["name"],
            f"page the owner of {att['dependency']['name']}; mesh configuration is not the cause",
            idempotency_class="idempotent", reversible=True, blast_radius="none")
    elif att["status"] == "gray_failure":
        add("ask_operator", "escalate", "ledger-service owners",
            "gray failure on " + ", ".join(att.get("routes") or ["the charge route"]) + ": some ledger pods are slow while "
            "probes are green; ask the owner to drain the slow pods (no mesh change explains it)",
            idempotency_class="idempotent", reversible=True, blast_radius="none")
    elif att["status"] == "no_active_failure" and att["candidates"]:
        top = att["candidates"][0]
        add("open_revert_pr", "roll_back", top["object"],
            f"latent risk: propose a Git PR restoring {top['field']} to {top['previous']} before the next peak",
            fields=[{"field": top["field"], "from_value": top["current"], "to_value": top["previous"]}], change=top,
            idempotency_class="idempotent", reversible=True, blast_radius="single object")
    elif att["status"] == "insufficient_evidence":
        add("ask_operator", "escalate", "operator", att.get("question", "insufficient evidence"),
            idempotency_class="idempotent", reversible=True, blast_radius="none")
    add("escalate", "escalate", "human on call", "hand over with the evidence bundle",
        idempotency_class="idempotent", reversible=True, blast_radius="none")
    return {"ok": True, "end_chain": False, "severity": sev, "severity_reason": why, "blast_radius": blast,
            "plan": actions, "reason": f"{sev}; plan " + " -> ".join(a["kind"] for a in actions)}


# ------------------------------------------------------------------ VERIFY (R12)
def verify_stage(scn, obs, att, remediation_result, settings):
    """Cause removed and symptom resolved are recorded separately."""
    cause_removed = None
    detail = []
    if att.get("mechanism") == "metastable":
        cause_removed = True
        detail.append(f"cause removed: {att['metastable']['revert']} reverted at {att['metastable']['reverted_at']}; "
                      f"overflow last seen {att['metastable']['overflow_last_seen']}")
    elif remediation_result:
        cause_removed = bool(remediation_result.get("cause_removed"))
        detail.append(f"cause removed per {remediation_result.get('how', 'remediation adapter')}: {cause_removed}")
    prim = obs["slos"][settings["advanced"]["primary_slo"]]
    short = prim["tiers"][0]["short_burn"] if prim["tiers"] else 0
    symptom_resolved = short < 1.0
    if remediation_result and remediation_result.get("post_burn") is not None:
        symptom_resolved = remediation_result["post_burn"] < 1.0
        short = remediation_result["post_burn"]
    detail.append(f"symptom {'resolved' if symptom_resolved else 'persists'}: short-window burn {short:.1f}x (R8 evaluator)")
    verdict = ("resolved" if cause_removed and symptom_resolved else
               "cause removed, symptom persists" if cause_removed else
               "symptom resolved, cause unknown" if symptom_resolved else "not recovered")
    return {"ok": True, "end_chain": False, "cause_removed": cause_removed, "symptom_resolved": symptom_resolved,
            "verdict": verdict, "detail": detail, "reason": verdict}


# ------------------------------------------------------------------ R12: post-change burn through the R8 evaluator
def post_change_burn(scn, att, settings, cause_removed, shed_load=False, minutes=None):
    """Simulate the next `minutes` of counters after a remediation and evaluate them with the SAME R8
    evaluator (timeseries.evaluate_slo). Series of the removed mechanism stop growing; every other series
    keeps its recent rate (traffic continues). The minutes are simulated - the evaluation is real."""
    from .timeseries import evaluate_slo, increments
    adv = settings["advanced"]
    minutes = minutes or adv["hold_minutes"]
    m = att.get("mechanism")
    removed = set()
    if cause_removed and m not in (None, "upstream_genuine", "latency_only", "metastable"):
        # mechanism -> the per-series class it shows up as (HTTP/2 active overflow is still flagged UO)
        removed.add({"http2_active_overflow": "pool_overflow"}.get(m, m))
    if m == "metastable" and shed_load:            # retries capped: the storm drains, the overflow is already gone
        removed |= {"pool_overflow", "upstream_error_source", "upstream_error_destination", "upstream_error_waypoint",
                    "retry_exhausted"}
    out = []
    for s in scn["series"]:
        vals = list(s["values"])
        last = next((v for v in reversed(vals) if v is not None), 0) or 0
        recent = [x for x in s["incs"][-15:] if x is not None]
        rate = (sum(recent) / len(recent)) if recent else 0.0
        mech_of = mech.classify_series(s)
        if s.get("type") == "gauge":
            ext = [last] * minutes
        else:
            step = 0.0 if mech_of in removed else rate
            ext = [last + step * (i + 1) for i in range(minutes)]
        nv = vals + ext
        incs, resets, gaps = increments(nv)
        if s.get("type") == "gauge":
            incs = list(nv)
        out.append(dict(s, values=nv, incs=incs, resets=resets, gaps=gaps))
    slo = next(x for x in adv["slos"] if x["id"] == adv["primary_slo"])
    ladder = [t for t in settings["burn_ladder"] if t["tier"] == 1]
    ev = evaluate_slo(slo, out, len(out[0]["values"]) - 1, ladder)
    t1 = ev["tiers"][0] if ev["tiers"] else {"short_burn": 0, "long_burn": 0}
    return {"short_burn": round(t1["short_burn"], 2), "long_burn": round(t1["long_burn"], 2), "minutes": minutes,
            "removed_mechanisms": sorted(removed), "evaluator": "timeseries.evaluate_slo (the R8 evaluator)",
            "label": "simulated post-change counters, real evaluation"}
