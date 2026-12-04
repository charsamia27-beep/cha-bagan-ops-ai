"""R10 - change events from four sources (git, gitops, k8s_audit, feature_flag)
normalised into one shape, with authorship separated into author, merger,
bot and service account. Vendor field names are translated in the adapter;
this module only classifies."""
import re

from .timeutil import parse_iso

BOT_PAT = re.compile(r"(\[bot\]|bot@|-bot\b|^ci-|renovate|dependabot|system:serviceaccount|serviceaccount)", re.I)


def principal(who, settings=None):
    """-> {"id", "kind": human|bot|service_account|unknown, "why"}"""
    w = (who or "").strip()
    if not w or w.lower() in ("unknown", "none"):
        return {"id": w or "unknown", "kind": "unknown", "why": "no identity recorded"}
    if "system:serviceaccount" in w.lower():
        return {"id": w, "kind": "service_account", "why": "Kubernetes service account"}
    if BOT_PAT.search(w):
        return {"id": w, "kind": "bot", "why": "bot naming pattern"}
    if "laptop.local" in w or "<" in w and "@" in w and not w.endswith(".example>"):
        return {"id": w, "kind": "unknown", "why": "unverified local identity"}
    if w.upper().startswith("TEAM-") or w in ("ops-console",):
        return {"id": w, "kind": "human", "why": "team/console actor (human-operated)"}
    return {"id": w, "kind": "human", "why": "named person"}


def object_of(ev):
    """Best effort Kind/name from a path or resource."""
    if ev.get("object"):
        return ev["object"]
    res = ev.get("resource")
    if res and "/" in res:
        kind, name = res.split("/", 1)
        kind_map = {"destinationrule": "DestinationRule", "virtualservice": "VirtualService",
                    "configmap": "ConfigMap", "deployment": "Deployment", "envoyfilter": "EnvoyFilter"}
        return f"{kind_map.get(kind.lower(), kind)}/{name}"
    path = ev.get("path") or ""
    m = re.match(r"(?:.*/)?(destinationrules|virtualservices|deployments|envoyfilters|rollouts)/([^/]+)\.ya?ml$", path)
    if m:
        kind = {"destinationrules": "DestinationRule", "virtualservices": "VirtualService",
                "deployments": "Deployment", "envoyfilters": "EnvoyFilter", "rollouts": "Rollout"}[m.group(1)]
        return f"{kind}/{m.group(2)}"
    if ev.get("flag"):
        return f"FeatureFlag/{ev['flag']}"
    if ev.get("image"):
        return f"Image/{ev['image'].split(':')[0]}"
    if ev.get("app"):
        return f"GitOpsApp/{ev['app']}"
    return path or "unknown"


def normalise(ev, idx, emergency_pattern="^EMERGENCY-"):
    src = ev.get("source", "unknown")
    author = principal(ev.get("author") or ev.get("user") or ev.get("actor") or ev.get("initiated_by"))
    merger = principal(ev.get("merged_by")) if ev.get("merged_by") else None
    msg = ev.get("message") or ev.get("note") or ev.get("reason") or ""
    emergency = bool(ev.get("is_emergency")) or bool(re.search(emergency_pattern, msg or ""))
    changed = ev.get("current", ev.get("value"))
    return {
        "id": f"CHG-{src}-{idx:02d}", "source": src, "at_iso": ev.get("at"),
        "at": parse_iso(ev["at"]) if ev.get("at") else None,
        "object": object_of(ev), "field": ev.get("field") or ev.get("flag"),
        "previous": ev.get("previous"), "current": changed,
        "sha": ev.get("sha") or ev.get("revision"), "repo": ev.get("repo"), "path": ev.get("path"),
        "author": author, "merged_by": merger, "signed": ev.get("signed"), "squash": bool(ev.get("squash")),
        "emergency": emergency, "change_record": ev.get("change_record"),
        "verb": ev.get("verb"), "event": ev.get("event"), "result": ev.get("result"),
        "controller": ev.get("controller"), "image": ev.get("image"),
        "message": msg, "outside_git": src in ("k8s_audit", "feature_flag") or "no Git commit" in msg,
        "is_mutation": not (src == "k8s_audit" and ev.get("verb") in ("get", "list", "watch")),
        "history_rewritten": (ev.get("sha") == "unknown" or "history" in (ev.get("path") or "")),
        "raw": ev,
    }


def is_revert_of(later, earlier):
    return (later["object"] == earlier["object"] and later["field"] == earlier["field"]
            and str(later["current"]) == str(earlier["previous"]) and str(later["previous"]) == str(earlier["current"]))
