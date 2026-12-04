"""PERSON 2 — Fixture telemetry adapter = Anti-Corruption Layer.

Translates the organisers' fixture files (docs/FIXTURE_FORMAT.md) into the
core's normalised shape. It is deliberately tolerant of key-name variants:
if the real files use a different key, fix it HERE and nowhere else.
Run `python -m chabagan.app.cli inspect A` to see what the file contains.
"""
import glob
import json
import os
import re

from chabagan.core.ports import TelemetryPort
from chabagan.core.timeutil import parse_iso

DEFAULT_SERVICES = ["payments-api", "ledger-service", "settlement-service", "kyc-service",
                    "notification-service", "fx-rates-service", "fx-rates-cache", "gateway-edge"]
OK_OUTCOMES = {"success", "ok", "succeeded", "2xx", "200", "true"}


def _first(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and k in d and d[k] is not None:
            return d[k]
    return default


def _bool(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "yes", "y")


def _pattern(p):
    if not p:
        return None
    if any(ch in p for ch in "^$*+?[]()|\\"):
        return p
    return "^" + re.escape(p)


class FixtureTelemetry(TelemetryPort):
    def __init__(self, root, fixture_dirs, settings):
        self.root = root
        self.dirs = fixture_dirs
        self.settings = settings

    # -------------------------------------------------- discovery
    def _files(self):
        found = {}
        for d in self.dirs:
            for path in sorted(glob.glob(os.path.join(self.root, d, "scenario-*.json"))):
                m = re.match(r"scenario-([A-Za-z0-9]+)(\.compact)?\.json$", os.path.basename(path))
                if not m:
                    continue
                sid = m.group(1).upper()
                # prefer the first directory listed, and compact over verbose
                if sid not in found or (found[sid][1] == d and m.group(2)):
                    found[sid] = (path, d)
        return found

    def list_scenarios(self):
        out = []
        titles = {}
        for d in self.dirs:
            idx = os.path.join(self.root, d, "index.json")
            if os.path.exists(idx):
                try:
                    data = json.load(open(idx, encoding="utf-8"))
                    items = data if isinstance(data, list) else _first(data, "scenarios", "items", default=[])
                    for it in items:
                        sid = str(_first(it, "id", "scenario", default="")).upper()
                        titles.setdefault(sid, _first(it, "title", "name", default=""))
                except (ValueError, OSError):
                    pass
        for sid, (path, d) in sorted(self._files().items()):
            out.append({"id": sid, "title": titles.get(sid, ""), "source": os.path.relpath(path, self.root)})
        return out

    def load_scenario(self, scenario_id):
        files = self._files()
        sid = str(scenario_id).upper()
        if sid not in files:
            from chabagan.core.errors import NotFound
            raise NotFound(f"scenario {scenario_id!r} not found",
                           f"available: {', '.join(sorted(files)) or 'none - copy fixtures/ into the project'}")
        path = files[sid][0]
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        source = os.path.relpath(path, self.root)
        return self.parse_scenario(sid, text, source), text, source

    # -------------------------------------------------- translation
    def parse_scenario(self, scenario_id, raw_json_text, source):
        raw = json.loads(raw_json_text)
        win = raw.get("window", {})
        start = parse_iso(_first(win, "start", "window_start"))
        end = parse_iso(_first(win, "end", "window_end"))
        span = (end - start) if (start is not None and end is not None) else 300.0

        requests = self._requests(raw, start)
        rps = float(_first(win, "requests_per_second", "rps", default=0) or 0) or (
            len([r for r in requests if r["attempt"] == 1]) / span if span else 0)
        ctx = self._context(raw.get("context", {}), requests)
        metrics = self._metrics(raw)
        revisions = self._revisions(raw)
        revisions += self._remediation_as_change(ctx, revisions)
        for m in metrics:  # the monitored service itself is down (scenario H)
            n = m["name"].lower()
            if m["value"] == 0 and (n == "up" or n.endswith("replicas_ready") or n.endswith("replicas_available")):
                ctx["monitored_service_down"] = True
        return {
            "id": scenario_id,
            "title": _first(raw, "title", "name", default=f"Scenario {scenario_id}"),
            "source": source,
            "window": {"start": _first(win, "start"), "end": _first(win, "end"),
                       "start_epoch": start, "end_epoch": end, "span_s": span, "rps": rps},
            "context": ctx,
            "requests": requests,
            "metrics": metrics,
            "logs": self._logs(raw),
            "spans": self._spans(raw),
            "revisions": revisions,
            "corrections": raw.get("corrections", []),
            "raw_keys": sorted(raw.keys()),
        }

    def _requests(self, raw, start):
        ro = raw.get("request_observations", {})
        if isinstance(ro, list):  # verbose form
            rows = [dict(r) for r in ro]
        else:
            cols = ro.get("columns", [])
            rows = [dict(zip(cols, row), id=f"REQ-{n:05d}") for n, row in enumerate(ro.get("rows", []), start=1)]
        out = []
        for r in rows:
            ts = r.get("timestamp")
            if isinstance(ts, (int, float)):
                ts = (start or 0) + ts
            else:
                ts = parse_iso(ts)
            outcome = str(r.get("outcome", "")).lower()
            status = r.get("status_code") or r.get("status")
            ok = outcome in OK_OUTCOMES or (not outcome and str(status).startswith("2"))
            out.append({
                "id": r.get("id"), "ts": ts, "route": r.get("route"), "service": r.get("service"),
                "ok": ok, "outcome": outcome, "status_code": status,
                "attempt": int(r.get("attempt_number") or r.get("attempt") or 1),
                "is_canary": _bool(r.get("is_canary", False)),
                "mesh_rejected": _bool(r.get("mesh_rejected", False)),
                "latency_ms": r.get("latency_ms"),
                "request_id": r.get("request_id") or r.get("x_request_id"),
            })
        return out

    def _context(self, c, requests):
        services = []
        directory = _first(c, "services", "service_directory", default=[])
        if isinstance(directory, dict):
            directory = [dict(v, id=k) if isinstance(v, dict) else {"id": k} for k, v in directory.items()]
        for s in directory:
            if isinstance(s, str):
                s = {"id": s}
            sid = _first(s, "id", "service_id", "name")
            services.append({"id": sid, "owner": _first(s, "owner", "owning_team", "team"),
                             "on_edge_path": _first(s, "on_edge_path", "edge", "edge_path", "is_edge")})
        ids = set(DEFAULT_SERVICES) | {s["id"] for s in services if s["id"]} | {r["service"] for r in requests if r["service"]}

        edge = _first(c, "edge_path", "edge_request_path", "edge_services")
        if isinstance(edge, str):
            edge = [t for t in re.split(r"[^a-z0-9-]+", edge.lower()) if t in ids]
        elif isinstance(edge, list):
            flat = []
            for e in edge:
                if isinstance(e, str):
                    flat += [t for t in re.split(r"[^a-z0-9-]+", e.lower()) if t in ids]
            edge = flat
        if not edge:
            edge = [s["id"] for s in services if _bool(s.get("on_edge_path"))] or \
                self.settings["edge_services_default"]

        controllers = []
        raw_ctrl = _first(c, "controllers", "gitops_controllers", default=[])
        if isinstance(raw_ctrl, dict):
            raw_ctrl = [dict(v, name=k) if isinstance(v, dict) else {"name": k, "self_heal": v} for k, v in raw_ctrl.items()]
        for ctl in raw_ctrl:
            sync = ctl.get("sync_policy") or ctl.get("syncPolicy") or {}
            auto = sync.get("automated", {}) if isinstance(sync, dict) else {}
            self_heal = _first(ctl, "self_heal", "selfHeal", "self_heal_enabled")
            if self_heal is None:
                self_heal = auto.get("selfHeal") if isinstance(auto, dict) else None
            if self_heal is None:
                self_heal = "self" in str(ctl.get("mode", "")).lower()
            paths = _first(ctl, "paths", "path", default=[])
            controllers.append({
                "name": _first(ctl, "name", "id", default="gitops-controller"),
                "kind": _first(ctl, "kind", "type", default="gitops"),
                "self_heal": _bool(self_heal),
                "repository": _first(ctl, "repository", "repo", "source"),
                "paths": [paths] if isinstance(paths, str) else list(paths),
                "objects": list(_first(ctl, "objects", "manages", default=[])),
                "revert_seconds": _first(ctl, "revert_seconds", "revert_within_s", default=30),
            })

        pods = []
        raw_pods = _first(c, "pods", "replicas", default=[])
        if isinstance(raw_pods, dict):
            tmp = []
            for svc, plist in raw_pods.items():
                for p in (plist if isinstance(plist, list) else []):
                    tmp.append(dict(p, service=p.get("service", svc)) if isinstance(p, dict) else {"name": p, "service": svc})
            raw_pods = tmp
        for p in raw_pods:
            status = str(_first(p, "status", "phase", "state", default="Running"))
            ready = _first(p, "ready", "readiness")
            pods.append({"name": _first(p, "name", "pod", "id"), "service": _first(p, "service", "app", default=""),
                         "status": status,
                         "ready": _bool(ready) if ready is not None else "crash" not in status.lower()})

        sync_windows = []
        for w in _first(c, "sync_windows", default=[]) or []:
            sync_windows.append({"name": w.get("name"), "kind": w.get("kind", "deny"),
                                 "start": parse_iso(w.get("start")) if w.get("start") else 0,
                                 "end": parse_iso(w.get("end")) if w.get("end") else 0})
        return {
            "services": services, "service_ids": sorted(ids), "edge_services": edge,
            "emergency_pattern": _pattern(_first(c, "declared_emergency_pattern", "emergency_pattern")),
            "active_canary_routes": _first(c, "active_canary_routes", "canary_routes", default=[]),
            "controllers": controllers, "pods": pods,
            "retry_policy": _first(c, "retry_policy", default={}),
            "remediation_attempt": _first(c, "remediation_attempt", default={}) or {},
            "monitored_service_down": _bool(_first(c, "monitored_service_down", "service_down", default=False)),
            "sync_windows": sync_windows,
            "raw": c,
        }

    def _remediation_as_change(self, ctx, revisions):
        """An earlier remediation attempt is itself a change to live state (scenario H)."""
        att = ctx.get("remediation_attempt") or {}
        target = att.get("target")
        if not target or "/" not in target or att.get("applied_value") is None:
            return []
        kind, name = target.split("/", 1)
        same = [r for r in revisions if r["object_kind"] == kind and r["object_name"] == name]
        if not same:
            return []
        last = max(same, key=lambda r: r["committed_at"] or 0)
        at = att.get("at")
        return [{
            "id": "REMEDIATION-ATTEMPT", "repository": last["repository"], "path": last["path"],
            "object_kind": kind, "object_name": name, "field": att.get("field") or last["field"],
            "previous_value": last["current_value"], "current_value": str(att["applied_value"]),
            "commit_sha": "out-of-band:" + str(att.get("action", "remediation")),
            "author": "remediation-agent (earlier attempt)", "committed_at_iso": at,
            "committed_at": parse_iso(at) if at else None,
            "message": f"earlier {att.get('action')} attempt: {att.get('note', '')}",
            "is_emergency": False, "merged_by": None, "synced_at": None, "synthetic": True}]

    def _metrics(self, raw):
        out = []
        for n, m in enumerate(raw.get("metric_series", []) or [], start=1):
            try:
                value = float(m.get("value"))
            except (TypeError, ValueError):
                value = None  # gap
            out.append({"id": m.get("id") or f"MET-{n:03d}", "name": m.get("name", ""),
                        "labels": m.get("labels") or {}, "value": value, "type": m.get("type"),
                        "window_start": m.get("window_start"), "window_end": m.get("window_end")})
        return out

    def _logs(self, raw):
        out = []
        for n, l in enumerate(raw.get("log_lines", []) or [], start=1):
            msg = l.get("message")
            if isinstance(msg, (dict, list)):
                msg = json.dumps(msg)
            out.append({"id": l.get("id") or f"LOG-{n:03d}", "timestamp": l.get("timestamp"),
                        "service": l.get("service"), "level": l.get("level"), "message": msg or "",
                        "trace_id": l.get("trace_id"), "response_flags": l.get("response_flags"),
                        "upstream_cluster": l.get("upstream_cluster"), "reporter": l.get("reporter"),
                        "request_id": l.get("request_id")})
        return out

    def _spans(self, raw):
        out = []
        for n, s in enumerate(raw.get("trace_spans", []) or [], start=1):
            out.append({"id": s.get("id") or f"SPAN-{n:03d}", "trace_id": s.get("trace_id"),
                        "span_id": s.get("span_id"), "parent_span_id": s.get("parent_span_id"),
                        "service": s.get("service"), "span_kind": s.get("span_kind"),
                        "status_code": s.get("status_code"), "attributes": s.get("attributes") or {}})
        return out

    def _revisions(self, raw):
        src = _first(raw, "config_revisions", "configuration_revisions", "revisions", default=[]) or []
        out = []
        for n, r in enumerate(src, start=1):
            committed = _first(r, "committed_at", "timestamp")
            out.append({
                "id": r.get("id") or f"CFG-{n:03d}", "repository": r.get("repository"), "path": r.get("path"),
                "object_kind": r.get("object_kind"), "object_name": r.get("object_name"),
                "field": r.get("field"), "previous_value": r.get("previous_value"),
                "current_value": r.get("current_value"), "commit_sha": r.get("commit_sha"),
                "author": r.get("author"), "committed_at_iso": committed,
                "committed_at": parse_iso(committed) if committed else None,
                "message": r.get("message", ""), "is_emergency": _bool(r.get("is_emergency", False)),
                "merged_by": r.get("merged_by"), "synced_at": r.get("synced_at"),
            })
        return out
