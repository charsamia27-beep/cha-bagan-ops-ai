"""PERSON 4 — Simulated cluster (Remediation port). Section 3: a rollback
records a demo action; it never touches a real cluster. Everything it
reports is labelled 'simulated'."""
import time

from chabagan.core.ports import RemediationPort, ClockPort


class SimulatedCluster(RemediationPort):
    def __init__(self, recovered_error_rate=0.0003):
        self.recovered_error_rate = recovered_error_rate
        self.live = {}            # {scenario: {(object, field): value}}
        self.good = {}            # value before the attributed change
        self.ctx = {}
        self.applied = {}         # idempotency at the cluster level too

    def reset(self, scenario):
        sid = scenario["id"]
        self.ctx[sid] = scenario["context"]
        live, good = {}, {}
        for r in sorted(scenario["revisions"], key=lambda x: x.get("committed_at") or 0):
            key = (f"{r['object_kind']}/{r['object_name']}", r["field"])
            good.setdefault(key, r["previous_value"])
            live[key] = r["current_value"]
        self.live[sid], self.good[sid] = live, good

    def ensure_loaded(self, scenario, executions):
        """After a restart the simulated cluster is rebuilt from the audit trail."""
        if scenario["id"] in self.live:
            return
        self.reset(scenario)
        for ex in executions:
            for k, v in (ex.get("after") or {}).items() if isinstance(ex.get("after"), dict) else []:
                obj, field = k.split(".", 1) if k.count("/") else (k, "")
                self.live[scenario["id"]][(obj, field)] = v

    def current_value(self, object_key, field):
        for live in self.live.values():
            if (object_key, field) in live:
                return live[(object_key, field)]
        return None

    def apply(self, action):
        changes = action.get("changes")
        if not changes:
            return {"applied": True, "before": None, "after": action["kind"],
                    "note": f"simulated {action['kind']} on {action['target']}"}
        before, after = {}, {}
        for ch in changes:
            key = (ch["object"], ch["field"])
            for sid, live in self.live.items():
                if key in live:
                    before[f"{key[0]}.{key[1]}"] = live[key]
                    live[key] = ch["to_value"]          # setting a value twice == once (idempotent)
                    after[f"{key[0]}.{key[1]}"] = live[key]
        return {"applied": bool(before), "before": before, "after": after,
                "note": "simulated cluster write (out of band, like kubectl apply)"}

    def observe_after(self, incident):
        sid = incident["scenario"]
        ctx = self.ctx.get(sid, {})
        attempt = ctx.get("remediation_attempt") or {}
        failed = (str(attempt.get("outcome", "")).lower() in ("failed", "failure", "fails")
                  or attempt.get("succeeds") is False or attempt.get("prior_revision_broken") is True
                  or attempt.get("prior_revision_also_broken") is True
                  or "broken" in str(attempt.get("note", "")).lower())
        down = bool(ctx.get("monitored_service_down")) or failed and bool(attempt.get("service_down", True))
        cause = (incident.get("attribution") or {}).get("cause") or {}
        key = (cause.get("object"), cause.get("field"))
        live, good = self.live.get(sid, {}), self.good.get(sid, {})
        cause_removed = key in live and live[key] == good.get(key)
        if not cause.get("revision_id"):
            cause_removed = bool(incident.get("executions"))
        if failed:
            return {"error_rate": 1.0 if down else incident["indicator"]["error_rate"],
                    "monitored_service_up": not down, "cause_removed": cause_removed,
                    "label": "simulated: fixture says the remediation fails (prior revision also broken)"}
        if cause_removed:
            return {"error_rate": self.recovered_error_rate, "monitored_service_up": True,
                    "cause_removed": True, "label": "simulated post-remediation indicator"}
        return {"error_rate": incident["indicator"]["error_rate"], "monitored_service_up": not down,
                "cause_removed": False, "label": "simulated: cause still present"}


class ReplayClock(ClockPort):
    """During fixture replay, 'now' is the end of the replayed window, so
    '22 minutes ago' in the fixture stays 22 minutes ago."""

    def __init__(self):
        self._replay = None

    def set_replay_time(self, epoch):
        self._replay = epoch

    def now(self):
        return self._replay if self._replay is not None else time.time()
