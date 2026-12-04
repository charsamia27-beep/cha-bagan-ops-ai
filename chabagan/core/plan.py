"""PERSON 3 — R4 recovery ladder plan. Ordered least -> most invasive.
Never "restart the service that looks broken" as a first step."""

LADDER = ["retry_with_backoff", "refresh", "circuit_break", "fall_back", "roll_back", "quarantine", "escalate"]


def _action(n, level, kind, target, summary, idem, reversible, radius, **extra):
    return dict({"id": f"ACT-{n:03d}", "ladder_level": level, "ladder_index": LADDER.index(level),
                 "kind": kind, "target": target, "summary": summary,
                 "idempotency_class": idem, "reversible": reversible,
                 "reversibility": ("reversible: the previous value is kept in history and can be re-applied"
                                   if reversible else "NOT reversible"),
                 "blast_radius": radius}, **extra)


def build_plan(attribution, scn):
    mode = attribution.get("mode")
    cause = attribution.get("cause")
    actions = []
    n = 1
    if attribution.get("status") == "attributed" and cause and cause.get("revision_id"):
        rev = next((r for r in scn["revisions"] if r["id"] == cause["revision_id"]), None)
        # No restart / scale-up step: both add load to a pool that is already short.
        # One action reverts the whole commit (it may have changed several fields, errata #3).
        targets = [rev] + [r for r in scn["revisions"] if r.get("commit_sha") == rev.get("commit_sha") and r is not rev]
        changes = [{"object": f"{t['object_kind']}/{t['object_name']}", "field": t["field"],
                    "from_value": t["current_value"], "to_value": t["previous_value"]} for t in targets]
        # A rate limiter protects the whole edge: reverting it is never a single-object change.
        radius = "all edge traffic" if mode == "rate_limited" else (
            "single object" if len({c["object"] for c in changes}) == 1 else "multiple objects")
        actions.append(_action(n, "roll_back", "roll_back", f"{rev['object_kind']}/{rev['object_name']}",
                               "revert commit " + str(rev["commit_sha"]) + ": " +
                               "; ".join(f"{c['field']} {c['from_value']} -> {c['to_value']}" for c in changes),
                               "idempotent", True, radius,
                               changes=changes, target_revision=rev, applied_via="cluster"))
        n += 1
    elif mode == "pod_crash" and cause:
        actions.append(_action(n, "quarantine", "quarantine_pod", cause["object"],
                               f"remove {cause['object']} from the load-balancing pool and recreate it",
                               "non-idempotent", False, "single replica"))
        n += 1
    elif mode == "canary_failure":
        actions.append(_action(n, "roll_back", "abort_canary", "canary route",
                               "set canary traffic weight to 0 (abort the rollout step)",
                               "idempotent", True, "single route"))
        n += 1
    elif mode == "rate_limited":
        actions.append(_action(n, "refresh", "no_op_observe", "local rate limiter",
                               "no remediation: shedding is the limiter working as configured; report shed rate to owner",
                               "idempotent", True, "none"))
        n += 1
    actions.append(_action(n, "escalate", "escalate", "human on call",
                           "hand the incident and its evidence bundle to the on-call engineer",
                           "idempotent", True, "none"))
    actions.sort(key=lambda a: a["ladder_index"])
    return actions
