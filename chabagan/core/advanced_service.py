"""Part II application service (R7-R17). Same hexagonal rule as Part I:
only ports are used here (telemetry, store, reasoning, git, cluster, meta).

Lifecycle of an advanced incident (ADV-nnn):
  agent run (observe .. decide, gated plan)  -> AWAITING_APPROVAL | HOLDING | OBSERVE_ONLY | HUMAN_CONTROL | ESCALATED
  approve step -> (inline) saga now  |  (worker) outbox job -> worker runs the saga
  saga: safety chain -> open PR -> CI -> merge -> GitOps sync confirmed -> verify   (compensate in reverse)
  verify: cause removed and symptom resolved recorded separately -> RESOLVED | HOLDING | NOT_RECOVERED
  learn: operator review (confirm/correct) -> calibration report, PIR, correction reuse on the next run
"""
import json
import re
import time

from . import advanced as stages
from . import agent_guardrails as AG
from . import saga
from . import adv_lifecycle as lifecycle
from .agent import AgentLoop
from .bus import EventBus
from .errors import AgentConflict as ConflictError, NotFound as NotFoundError, ValidationError, Forbidden as ForbiddenError


LIVE = "LIVE"          # the real-time scenario: live traffic, live telemetry, real recovery


def _pct(text):
    """Percent-encode for a URL query value (no urllib in the core - architecture rule)."""
    safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"
    return "".join(ch if ch in safe else "".join(f"%{b:02X}" for b in ch.encode()) for ch in str(text))


class AdvancedService:
    def __init__(self, telemetry, store, reasoning, fallback_reasoning, git, cluster, meta, settings_fn,
                 part1_fixture_loader=None, fault_reasoning_factory=None, notifier=None):
        self.tel, self.store, self.reasoning, self.rules = telemetry, store, reasoning, fallback_reasoning
        self.git, self.cluster, self.meta, self.settings_fn = git, cluster, meta, settings_fn
        self.part1 = part1_fixture_loader
        self.fault_factory = fault_reasoning_factory
        self.notifier = notifier
        # Observer: the audit store and the notifier subscribe to domain events; nothing calls them directly
        self.bus = EventBus()
        self.bus.subscribe(store.append_event)
        self.bus.subscribe(self._on_escalation, types=("approval_timeout", "budget_stop", "plan_rejected_all"))

    def _on_escalation(self, ev):
        self._send_notification(ev["entity_id"], "human on call (secondary)", ev["event_type"], ev["note"])

    def _set_status(self, d, new, why, actor="system", role="system"):
        """State pattern: the ONLY way a Part II incident changes status."""
        old = d.get("status")
        if old == new:
            return d
        lifecycle.check(old, new)
        d["status"] = new
        d.setdefault("status_history", []).append({"from": old, "to": new, "why": why, "by": actor, "at": time.time()})
        self._event(d["id"], "status_changed", actor, role, f"{old} -> {new}: {why}", {"from": old, "to": new})
        return d

    # ================================================================== control plane (R15)
    def control(self, incident_id=None):
        s = self.settings_fn()
        ctl = {"kill_switch": bool(self.store.get_setting("kill_switch")),
               "autonomy": self.store.get_setting("agent_autonomy_level") or s["agent"].get("default_autonomy", "L2")}
        if incident_id:
            doc = self.store.get_doc("adv", incident_id) or {}
            ctl["takeover"] = doc.get("takeover")
        return ctl

    def set_kill_switch(self, body):
        on = bool(body.get("on"))
        actor = self._actor(body)
        self.store.put_setting("kill_switch", on)
        self._event("platform", "kill_switch", actor, body.get("role"), f"kill switch {'ON' if on else 'OFF'}",
                    {"on": on})
        if on:  # every open incident drops to L0 within one step
            for d in self.store.list_docs("adv"):
                if d["status"] not in ("RESOLVED", "CLOSED"):
                    d["autonomy_effective"] = "L0"
                    d["status_before_kill"] = d.get("status_before_kill") or d["status"]
                    self._set_status(d, "OBSERVE_ONLY", "kill switch ON", actor, body.get("role"))
                    self._save(d)
                    self._event(d["id"], "autonomy_l0", actor, body.get("role"), "kill switch: incident at L0 (observe only)")
        else:
            for d in self.store.list_docs("adv"):
                if d["status"] == "OBSERVE_ONLY" and d.get("status_before_kill"):
                    self._set_status(d, d.pop("status_before_kill"), "kill switch OFF", actor, body.get("role"))
                    d["autonomy_effective"] = self.control()["autonomy"]
                    self._save(d)
        return self.control()

    def set_autonomy(self, body):
        level = body.get("level")
        if level not in AG.LEVEL:
            raise ValidationError("level must be L0, L1, L2 or L3")
        role = body.get("role")
        if role not in self.settings_fn()["safety"]["approver_roles"]:
            raise ForbiddenError(f"role '{role}' may not change the autonomy level",
                                 f"one of {self.settings_fn()['safety']['approver_roles']}")
        actor = self._actor(body)
        old = self.control()["autonomy"]
        self.store.put_setting("agent_autonomy_level", level)
        self._event("platform", "autonomy_changed", actor, role, f"autonomy {old} -> {level}", {"from": old, "to": level})
        released = []
        if AG.LEVEL[level] >= 3:  # steps that were held only because of the level may now run
            for doc in self.store.list_docs("adv"):
                for a in list(doc.get("approvals", [])):
                    d = self._get(doc["id"])
                    a = next(x for x in d["approvals"] if x["step"] == a["step"])
                    if a["status"] == "pending" and a.get("held_by_level") and not self.control()["kill_switch"]:
                        gate = AG.autonomy_for(a["kind"], self.settings_fn(), level, False)
                        if gate["may_execute"]:
                            a["status"] = "approved"
                            a["approved_by"] = f"autonomy {level} set by {actor}"
                            self._save(d)
                            self._event(d["id"], "step_released_by_level", actor, role,
                                        f"{a['step']} {a['kind']} was held at {old}; executed at {level}")
                            self._dispatch(d, a["step"], actor, role)
                            released.append(f"{d['id']}:{a['step']}")
        return dict(self.control(), released=released)

    def takeover(self, incident_id, body):
        d = self._get(incident_id)
        actor = self._actor(body)
        d["takeover"] = actor
        self._set_status(d, "HUMAN_CONTROL", "human takeover: " + (body.get("rationale") or "no rationale given"),
                         actor, body.get("role"))
        self._save(d)
        self._event(incident_id, "human_takeover", actor, body.get("role"),
                    "human took over: the agent stops; its state and trajectory are handed over")
        return d

    # ================================================================== run (agent)
    def list_scenarios(self):
        return self.tel.list()

    def run(self, scenario_id, body=None):
        body = body or {}
        actor = self._actor(body)
        s = self.settings_fn()
        scn = self.tel.load(scenario_id)
        iid = self.store.next_id("adv", "ADV")
        trace = self.meta.new_trace()
        doc = {"id": iid, "scenario": scenario_id, "title": scn["title"], "status": "RUNNING", "created_at": time.time(),
               "trace_id": trace, "requirement": scn.get("requirement"), "approvals": [], "sagas": {}, "notes": []}
        self._save(doc)
        self._event(iid, "incident_opened", actor, body.get("role"), f"agent started on scenario {scenario_id}")
        self._event(iid, "status_changed", "agent", "system", "None -> RUNNING", {"from": None, "to": "RUNNING"})
        corrections = self.store.get_setting("corrections") or {}
        reasoning = self.reasoning
        if body.get("reasoning") == "fault" and self.fault_factory:
            reasoning = self.fault_factory()
        universe = self._universe(scn)
        with self.meta.span(trace, "incident.run", "stage", scenario=scenario_id):
            ctx = {"incident_id": iid, "scn": scn, "settings": s, "corrections": corrections, "reasoning": reasoning,
                   "control": lambda: self.control(iid), "record": lambda st: self._record(iid, st),
                   "queries": self.tel, "meta": self.meta, "trace_id": trace, "universe": universe,
                   "execute": lambda step: self._execute_inline_l3(iid, step, scn),
                   "objective_override": body.get("objective_override")}
            try:
                st = AgentLoop(ctx).run()
            except Exception as e:  # the reasoning adapter or a stage failed: fall back, labelled
                self.meta.log("ERROR", "agent failed, falling back to rules", error=str(e)[:200])
                ctx["reasoning"] = self.rules
                st = AgentLoop(ctx).run()
                st["degraded"] = f"agent error, rules fallback: {str(e)[:120]}"
        doc = self._get(iid)
        for k in ("observe", "correlate", "attribute", "decide", "proposal", "gates", "escalated", "degraded"):
            if k in st:
                doc[k] = st[k]
        doc["correlate"] = self._slim_cor(doc.get("correlate"))
        doc["stop_reason"] = list(st["stop_reason"]) if st.get("stop_reason") else None
        doc["autonomy_effective"] = "L0" if self.control()["kill_switch"] else self.control()["autonomy"]
        doc["memory"] = self.similar(doc)
        doc["sources"] = scn.get("sources", {})
        if scn.get("pipeline_check"):
            doc["pipeline_check"] = scn["pipeline_check"]
        if self.meta.telemetry is not None and hasattr(self.tel, "any_live") and self.tel.any_live():
            doc["pipeline"] = self.meta.pipeline()
        self._links(doc)
        if doc.get("attribute", {}).get("status") == "insufficient_evidence":
            doc["question"] = doc["attribute"].get("question")
        self._set_status(doc, self._status_after_agent(doc, st), f"agent stopped: {(st.get('stop_reason') or ['done'])[0]}")
        if doc.get("decide"):
            doc["severity"] = doc["decide"]["severity"]
            for g in st.get("gates", []):
                step = self._step_of(doc, g["step"])
                if "executed" in g:
                    doc["sagas"][g["step"]] = g["executed"]
                    continue
                doc["approvals"].append({"step": g["step"], "kind": g["kind"], "target": g["target"],
                                         "status": "pending", "created_at": time.time(), "reason": g["held"],
                                         "held_by_level": g["gate"]["level"] in ("L0", "L1", "L2")
                                         and g["kind"] not in ("escalate", "ask_operator")
                                         and AG.LEVEL[s["agent"]["autonomy_per_action"].get(g["kind"], "L1")] >= 3,
                                         "summary": step["summary"]})
            if any((g.get("executed") or {}).get("status") == "held" for g in st.get("gates", [])):
                self._set_status(doc, "HOLDING", "L3 load shedding executed by the agent; holding")
        self._seed_world(scn, doc)
        self._save(doc)
        self._event(iid, "agent_finished", "agent", "system", f"status {doc['status']}; stop: {doc['stop_reason']}")
        return doc

    def _status_after_agent(self, doc, st):
        why = (st.get("stop_reason") or ("done",))[0]
        if why == "kill_switch":
            return "OBSERVE_ONLY"
        if why == "human_takeover":
            return "HUMAN_CONTROL"
        if why in ("budget", "tool"):
            return "ESCALATED"
        if why == "end_chain":
            return "CLOSED_NO_ACTION"
        if (doc.get("attribute") or {}).get("status") == "insufficient_evidence":
            return "NEEDS_REVIEW"        # the agent asks ONE specific question instead of guessing
        return "AWAITING_APPROVAL"

    @staticmethod
    def _slim_cor(cor):
        if not cor:
            return cor
        out = dict(cor)
        out["join"] = {k: v for k, v in cor["join"].items()}
        out["join"]["evidence"] = cor["join"]["evidence"][:40]
        return out

    def _universe(self, scn):
        u = set()
        for s in scn["series"]:
            u.add(s["id"])
        for x in scn["spans"]:
            u.add(x["id"])
        for l in scn["logs"]:
            u.add(l["id"])
        for c in scn["changes"]:
            u.add(c["id"])
            if c.get("sha"):
                u.add(c["sha"])
        return u

    def _git(self, incident_id, scenario=None):
        """LIVE incidents work on the one long-lived infra repo (real history); replayed fixtures get a
        small repo each, so they never overwrite each other."""
        if (scenario or (self.store.get_doc("adv", incident_id) or {}).get("scenario")) == LIVE:
            return self.git.for_incident("LIVE-infra")
        return self.git.for_incident(incident_id)

    def _cl(self, d):
        """LIVE owns the real (shared) cluster state; replayed fixture scenarios get their own namespace,
        so running scenario I during a live demo can never change what the live traffic sees."""
        if d.get("scenario") == LIVE or not hasattr(self.cluster, "scoped"):
            return self.cluster
        return self.cluster.scoped("cluster_fixture")

    def _seed_world(self, scn, doc):
        """The Git repo and the simulated cluster start from the fixture's declared/live state."""
        if doc.get("scenario") == LIVE:      # live: the cluster and the infra repo ARE the state - never reseed
            return
        att = doc.get("attribute") or {}
        declared, live = {}, {}
        for c in att.get("candidates", []):
            if not c.get("object") or "/" not in c["object"] or not c.get("field"):
                continue
            if c["outside_git"]:
                declared.setdefault(c["object"], {})[c["field"]] = str(c["previous"])
            else:
                declared.setdefault(c["object"], {})[c["field"]] = str(c["current"])
            live.setdefault(c["object"], {})[c["field"]] = str(c["current"])
        for c in scn["changes"]:  # later emergency edits on the same object are also in Git
            if c["emergency"] and c["object"] in declared and c.get("field"):
                declared[c["object"]][c["field"]] = str(c["current"])
                live[c["object"]][c["field"]] = str(c["current"])
        if doc.get("decide") and any(p["kind"] == "shed_load" for p in doc["decide"]["plan"]):
            live.setdefault("VirtualService/payments-to-ledger", {}).setdefault("retries.attempts", "3")
        if declared:
            doc["git"] = self.git.for_incident(doc["id"]).seed(declared)
        for obj, fields in live.items():
            for f, v in fields.items():   # live state at incident start (the fixture's current values)
                self._cl(doc).set(obj, f, v, by=f"fixture ({doc['id']})")

    # ================================================================== approvals (human in the loop)
    def approve(self, incident_id, body):
        d = self._get(incident_id)
        s = self.settings_fn()
        step_id = body.get("step")
        role = body.get("role")
        actor = self._actor(body)
        if role not in s["safety"]["approver_roles"]:
            raise ForbiddenError(f"role '{role}' may not approve", f"one of {s['safety']['approver_roles']}")
        if self.control()["kill_switch"]:
            raise ConflictError("kill switch is ON: nothing executes (L0)", "turn the kill switch off first")
        appr = next((a for a in d["approvals"] if a["step"] == step_id), None)
        if not appr:
            raise NotFoundError(f"no held step {step_id} on {incident_id}")
        if appr["status"] != "pending":
            return {"replayed": True, "approval": appr, "incident": d}
        if not lifecycle.executable(d["status"]):
            lifecycle.check(d["status"], "VERIFYING")     # raises InvalidTransition with the allowed list
        step = self._step_of(d, step_id)
        if body.get("decision") == "reject":
            appr.update(status="rejected", rejected_by=actor, rejected_role=role, rejected_at=time.time(),
                        rationale=body.get("rationale"))
            corr = self.store.get_setting("corrections") or {}
            for f in step.get("fields") or [{"field": step["kind"]}]:
                corr[f"{step['target']}|{f['field']}"] = {"by": actor, "incident": incident_id, "rejected": step["kind"],
                                                          "note": body.get("rationale") or "plan rejected"}
            self.store.put_setting("corrections", corr)
            self._event(incident_id, "plan_rejected", actor, role, f"{step_id} {step['kind']} rejected: "
                        f"{body.get('rationale') or 'no rationale'}", {"step": step_id})
            if not any(a["status"] == "pending" and a["kind"] not in ("escalate",) for a in d["approvals"]):
                d["question"] = "Every proposed action was rejected. What should be done instead?"
                self._set_status(d, "NEEDS_REVIEW", "all actionable steps rejected", actor, role)
                self._event(incident_id, "plan_rejected_all", actor, role, "every actionable step rejected")
            self._save(d)
            return {"rejected": True, "incident": d}
        if body.get("edited_fields"):
            before = step.get("fields")
            step["fields"] = body["edited_fields"]
            step["edited_by"] = actor
            corr = self.store.get_setting("corrections") or {}
            for f in body["edited_fields"]:
                corr[f"{step['target']}|{f['field']}"] = {"by": actor, "to_value": f["to_value"], "incident": incident_id,
                                                          "note": body.get("note", "plan edited at approval")}
            self.store.put_setting("corrections", corr)
            self._event(incident_id, "plan_edited", actor, role, f"{step_id} fields edited before approval",
                        {"before": before, "after": body["edited_fields"]})
        appr.update(status="approved", approved_by=actor, approved_role=role, approved_at=time.time(),
                    rationale=body.get("rationale"))
        self._save(d)
        self._event(incident_id, "step_approved", actor, role, f"{step_id} {step['kind']} approved")
        return self._dispatch(d, step_id, actor, role, fail_at=body.get("fail_at"))

    def _dispatch(self, d, step_id, actor, role, fail_at=None):
        mode = self.settings_fn().get("execution_mode", "inline")
        if mode == "worker":
            key = f"{d['id']}:{step_id}"
            new = self.store.outbox_put(key, "execute_step", {"incident": d["id"], "step": step_id, "actor": actor,
                                                              "role": role, "fail_at": fail_at})
            d = self._get(d["id"])
            for a in d["approvals"]:
                if a["step"] == step_id:
                    a["status"] = "queued"
            self._save(d)
            self._event(d["id"], "outbox_enqueued", actor, role, f"{key} {'enqueued' if new else 'already enqueued'}")
            return {"queued": True, "key": key, "new": new, "incident": self._get(d["id"])}
        return {"queued": False, "incident": self.process_step(d["id"], step_id, actor, role, fail_at=fail_at)}

    def check_timeouts(self, now=None):
        """Approval timeout -> escalate (section 15)."""
        now = now or time.time()
        ap = self.settings_fn()["agent"]["approvals"]
        out = []
        for d in self.store.list_docs("adv"):
            changed = False
            if d["status"] not in ("AWAITING_APPROVAL",):
                continue
            for a in d.get("approvals", []):
                if a["status"] == "pending" and now - a["created_at"] > ap["timeout_minutes"] * 60:
                    a["status"] = "timed_out"
                    changed = True
                    out.append(f"{d['id']}:{a['step']}")
                    self._event(d["id"], "approval_timeout", "system", "system",
                                f"{a['step']} not approved in {ap['timeout_minutes']} min: {ap['on_timeout']}")
            if changed:
                d.setdefault("notifications", []).append({"to": "human on call (secondary)", "at": now,
                                                          "why": "approval timeout"})
                self._set_status(d, "ESCALATED", "approval timed out - never auto-approved")
                self._save(d)
        return out

    # ================================================================== remediation (R11 saga)
    def process_step(self, incident_id, step_id, actor, role, fail_at=None):
        d = self._get(incident_id)
        if not lifecycle.executable(d["status"]):
            lifecycle.check(d["status"], "VERIFYING")
        scn = self.tel.load(d["scenario"])
        step = self._step_of(d, step_id)
        s = self.settings_fn()
        record = d["sagas"].get(step_id) or {"step": step_id, "kind": step["kind"], "steps": []}
        if step["kind"] in ("open_revert_pr", "apply_out_of_band", "sync_gitops", "shed_load") and not record["steps"]:
            refused = self._action_rate_check(d, step)
            if refused:
                return refused
        trace = d["trace_id"]
        key = f"{incident_id}:{step_id}"
        log = lambda ev, name, res: self._event(incident_id, ev, "saga", "system", f"{step_id} {name}", res)
        fields = step.get("fields") or []
        prot = [c["field"] for c in scn["changes"] if c["emergency"] and c["object"] == step["target"]]
        ctx = {}
        git = self._git(incident_id, d["scenario"])

        def fail_if(name):
            if fail_at == name:
                raise RuntimeError(f"injected failure at '{name}' (chaos test)")

        def safety(_):
            chain = self.safety_chain(d, step, scn, actor, role)
            if any(c["verdict"] == "block" for c in chain):
                return {"failed": True, "reason": next(c["reason"] for c in chain if c["verdict"] == "block"), "chain": chain}
            return {"chain": chain}

        if step["kind"] == "open_revert_pr":
            def open_pr(c):
                fail_if("open_pr")
                c["pr"] = git.open_pr(incident_id, step["target"], fields, key)
                return c["pr"]

            def ci(c):
                fail_if("ci")
                return git.ci(c.get("pr") or self.store.get_doc("pr", key), prot)

            def merge(c):
                fail_if("merge")
                return git.merge(c.get("pr") or self.store.get_doc("pr", key))

            def sync(c):
                fail_if("sync")
                deny = [w for w in scn["context"]["sync_windows"] if w["kind"] == "deny"]
                if deny:
                    return {"deferred": True, "reason": "deny sync window active: Git is fixed now, the controller syncs "
                                                        "when the window ends (out-of-band step gives relief meanwhile)"}
                res = self._cl(d).sync_from_git(git, step["target"], [f["field"] for f in fields])
                ok = all(str(self._cl(d).get(step["target"], f["field"])) == str(f["to_value"]) for f in fields)
                return {"synced": res, "confirmed": ok}

            def verify(c):
                fail_if("verify")
                return self._verify(d, scn, step)

            steps = [saga.Step("safety_chain", safety),
                     saga.Step("open_pr", open_pr, lambda c: git.close(c.get("pr") or self.store.get_doc("pr", key))),
                     saga.Step("ci", ci),
                     saga.Step("human_approval", lambda c: {"approved_by": actor, "role": role}),
                     saga.Step("merge", merge, lambda c: self._undo_merge(git, step, key, self._cl(d))),
                     saga.Step("gitops_sync_confirmed", sync),
                     saga.Step("verify", verify)]
        elif step["kind"] in ("apply_out_of_band", "sync_gitops"):
            def apply(c):
                fail_if("apply")
                by = "cha-bagan-ops (out-of-band)" if step["kind"] == "apply_out_of_band" else "gitops-sync"
                return {"applied": [self._cl(d).set(step["target"], f["field"], f["to_value"], by=by) for f in fields]}

            def predict(c):
                ctl = [x for x in scn["context"]["controllers"] if x.get("self_heal") or x.get("interval_s")]
                if step["kind"] == "apply_out_of_band" and ctl:
                    x = ctl[0]
                    return {"prediction": f"{x['name']} will reconcile back to Git"
                                          + (f" within {x['interval_s'] // 60} min" if x.get("interval_s") else "")
                                          + " unless the Git PR is merged first"}
                return {"prediction": "no self-heal conflict"}

            steps = [saga.Step("safety_chain", safety),
                     saga.Step("apply", apply, lambda c: {"restored": [self._cl(d).set(step["target"], f["field"],
                                                                                         f["from_value"], by="compensation")
                                                                        for f in fields]}),
                     saga.Step("self_heal_prediction", predict),
                     saga.Step("verify", lambda c: self._verify(d, scn, step))]
        elif step["kind"] == "shed_load":
            steps = [saga.Step("safety_chain", safety),
                     saga.Step("shed_load", lambda c: self._shed(d, step, actor),
                               lambda c: {"restored": self._cl(d).set(step["target"], "retries.attempts", "3", by="compensation")}),
                     saga.Step("hold", lambda c: self._hold(d, step))]
        else:   # escalate / ask_operator / escalate_to_owner / propose_change_outside_git
            steps = [saga.Step("notify", lambda c: self._notify(d, step, actor))]
        with self.meta.span(trace, f"saga.{step['kind']}", "tool", incident=incident_id, step=step_id):
            record = saga.run(steps, record, ctx, on_event=log)
        d = self._get(incident_id)
        d["sagas"][step_id] = record
        for a in d["approvals"]:
            if a["step"] == step_id:
                a["status"] = {"completed": "done", "held": "holding", "compensated": "failed_compensated"}.get(
                    record["status"], record["status"])
        last_verify = next((x["result"] for x in reversed(record["steps"]) if x["name"] == "verify" and x["status"] == "done"), None)
        if last_verify:
            d["verify"] = last_verify
        self._set_status(d, self._status_after_saga(d, record, step), f"{step_id} {step['kind']} saga {record['status']}",
                         actor, role)
        if d["status"] == "RESOLVED":
            for a in d["approvals"]:
                if a["status"] == "pending" and a["kind"] == "escalate":
                    a["status"] = "not_needed"
        self._save(d)
        return d

    def similar(self, doc):
        """Incident memory: past incidents with the same failure mechanism (and object), what fixed them and
        how long it took. Learned from this platform's own history, not from the fixtures."""
        att = doc.get("attribute") or {}
        mech = att.get("mechanism")
        if not mech:
            return []
        obj = ((att.get("candidates") or [{}])[0]).get("object")
        out = []
        for d in self.store.list_docs("adv"):
            if d["id"] == doc["id"] or (d.get("attribute") or {}).get("mechanism") != mech:
                continue
            fixed = [(k, r) for k, r in (d.get("sagas") or {}).items() if r.get("status") == "completed"]
            fix = None
            if fixed:
                k, r = fixed[0]
                step = next((p for p in (d.get("decide") or {}).get("plan", []) if p["id"] == k), {})
                fix = {"kind": step.get("kind"), "target": step.get("target"),
                       "fields": [f"{f['field']}={f['to_value']}" for f in step.get("fields") or []]}
            hist = d.get("status_history") or []
            res = next((h["at"] for h in hist if h["to"] == "RESOLVED"), None)
            same_obj = ((d.get("attribute") or {}).get("candidates") or [{}])[0].get("object") == obj
            out.append({"id": d["id"], "scenario": d["scenario"], "status": d["status"], "same_object": same_obj,
                        "fix": fix, "minutes_to_resolve": round((res - d["created_at"]) / 60, 1) if res else None,
                        "review": (d.get("review") or {}).get("verdict"), "at": d["created_at"]})
        out.sort(key=lambda x: (not x["same_object"], x["status"] != "RESOLVED", -x["at"]))
        return out[:3]

    def ask(self, incident_id, body):
        """Ask the commander: an LLM answers from THIS incident's record only; every cited id is checked
        against the store (output guardrail) - an invented id rejects the answer and the rules answer is used."""
        d = self._get(incident_id)
        q = (body.get("question") or "").strip()
        if not q:
            raise ValidationError("question is empty")
        att = d.get("attribute") or {}
        flags = AG.input_layer([("question", q)])
        ctx = {"incident": d["id"], "status": d["status"], "severity": d.get("severity"),
               "mechanism": att.get("mechanism"), "mechanism_text": att.get("mechanism_text"),
               "calibrated_statement": att.get("calibrated_statement"),
               "candidates": [{k: c.get(k) for k in ("change", "object", "field", "previous", "current", "source", "sha", "why")}
                              | {"author": (c.get("author") or {}).get("id")} for c in att.get("candidates", [])[:3]],
               "ruled_out": [{"change": r["change"], "reason": r["reason"]} for r in att.get("ruled_out", [])[:8]],
               "evidence_ids": [e["id"] for e in att.get("evidence", []) if e.get("id")][:12],
               "plan": [f"{p['id']} {p['kind']} {p['target']}" for p in (d.get("decide") or {}).get("plan", [])],
               "verify": (d.get("verify") or {}).get("verdict"), "memory": d.get("memory")}
        universe = set(ctx["evidence_ids"]) | {c["change"] for c in ctx["candidates"]} | {r["change"] for r in ctx["ruled_out"]}
        t0 = time.time()
        try:
            out = self.reasoning.answer(q, ctx) if hasattr(self.reasoning, "answer") else None
            source = getattr(self.reasoning, "name", "rules")
        except Exception as e:
            out, source = None, f"llm error: {str(e)[:80]}"
        checks = [flags[0]]
        ok = isinstance(out, dict) and isinstance(out.get("answer"), str)
        checks.append(AG.g("output", ok, "structured answer" if ok else "unparseable answer"))
        if ok:
            ev = AG.evidence_layer({"evidence": out.get("evidence") or []}, universe)
            pol = AG.policy_layer({"action": "answer", "reason": out["answer"]})
            checks += [ev, pol]
            ok = ev["verdict"] == "pass" and pol["verdict"] == "pass"
        if not ok:
            out = self.rules.answer(q, ctx)
            source = f"rules (model answer rejected: {checks[-1]['reason'][:80]})" if source != "rules" else "rules"
        self._event(incident_id, "asked", self._actor(body), body.get("role"), f"Q: {q[:120]}",
                    {"answer": out["answer"][:500], "evidence": out.get("evidence"), "source": source})
        with self.meta.span(d["trace_id"], "llm.answer", "llm", ok=ok):
            pass
        return {"question": q, "answer": out["answer"], "evidence": out.get("evidence") or [], "source": source,
                "guardrails": checks, "ms": int((time.time() - t0) * 1000)}

    def live_resolve(self, incident_id, evidence):
        """Called by the live watcher when real telemetry shows the symptom gone (R12, measured)."""
        d = self._get(incident_id)
        v = d.get("verify") or {}
        v.update(verdict="resolved", symptom_resolved=True, measured=evidence,
                 detail=(v.get("detail") or [])[:1] + [f"symptom resolved (measured live): {evidence['summary']}"])
        v["labels"] = dict(v.get("labels") or {}, symptom_resolved="measured live from Prometheus")
        d["verify"] = v
        self._set_status(d, "RESOLVED", "live telemetry shows recovery: " + evidence["summary"], "live-watcher")
        for a in d["approvals"]:
            if a["status"] == "pending" and a["kind"] == "escalate":
                a["status"] = "not_needed"
        self._save(d)
        return d

    def abandon(self, incident_id, actor, why):
        """Demo reset: close an open incident through valid transitions only."""
        d = self._get(incident_id)
        if d["status"] in ("CLOSED",):
            return d
        if not lifecycle.can(d["status"], "CLOSED"):
            self._set_status(d, "ESCALATED", why, actor)
        self._set_status(d, "CLOSED", why, actor)
        self._save(d)
        return d

    def reconcile(self, incident_id, body):
        """Simulated GitOps controller reconcile (e.g. the flux interval or the end of a deny window):
        every live field that differs from Git is set back to Git. If that undoes one of OUR out-of-band
        actions, it is recorded and alert META-3 fires."""
        d = self._get(incident_id)
        scn = self.tel.load(d["scenario"])
        ctl = (scn["context"]["controllers"] or [{"name": "gitops"}])[0]["name"]
        reverted = []
        for k, rec in d["sagas"].items():
            step = self._step_of(d, k)
            if step["kind"] != "apply_out_of_band" or rec.get("status") != "completed":
                continue
            for f in step.get("fields") or []:
                git_val = self._git(incident_id, d["scenario"]).declared(step["target"], f["field"])
                live = self._cl(d).get(step["target"], f["field"])
                if git_val is not None and str(live) != str(git_val):
                    self._cl(d).set(step["target"], f["field"], git_val, by=f"{ctl} (self-heal)")
                    reverted.append({"controller": ctl, "step": k, "object": step["target"], "field": f["field"],
                                     "from": live, "to": git_val, "at": time.time(),
                                     "note": f"{ctl} reconciled {step['target']} {f['field']} {live} -> {git_val}: our "
                                             f"out-of-band fix {k} was reverted because Git was not fixed first"})
        d.setdefault("self_heal_reverts", []).extend(reverted)
        self._save(d)
        self._event(incident_id, "controller_reconcile", ctl, "system",
                    f"{len(reverted)} platform action(s) reverted by {ctl}" if reverted else "nothing to revert (Git already fixed)")
        return {"reverted": reverted, "incident": d}

    def _status_after_saga(self, d, record, step):
        if record["status"] == "held":
            return "HOLDING"
        if record["status"] == "compensated":
            return "REMEDIATION_FAILED"
        if step["kind"] in ("escalate", "ask_operator", "escalate_to_owner", "propose_change_outside_git"):
            return "ESCALATED" if d["status"] not in ("RESOLVED",) else d["status"]
        v = d.get("verify") or {}
        if v.get("verdict") == "resolved":
            return "RESOLVED"
        if v.get("verdict") == "cause removed, symptom persists" and any(
                r.get("status") == "held" for r in d.get("sagas", {}).values()):
            return "HOLDING"
        return "VERIFYING"

    def _undo_merge(self, git, step, key, cl):
        pr = self.store.get_doc("pr", key)
        res = git.revert_merge(pr)
        res["resynced"] = cl.sync_from_git(git, step["target"], [d["field"] for d in pr["diff"]])
        return res

    def _verify(self, d, scn, step):
        fields = step.get("fields") or []
        removed = bool(fields) and all(str(self._cl(d).get(step["target"], f["field"])) == str(f["to_value"]) for f in fields)
        if d["scenario"] == LIVE:
            # real time: nothing is simulated - the live watcher measures the error rate from Prometheus
            # minute by minute and resolves the incident only when the symptom is gone in real telemetry
            return {"verdict": "verifying (live)", "cause_removed": removed, "symptom_resolved": None,
                    "detail": ["cause removed: " + ("yes - the live cluster now holds the reverted value" if removed
                                                    else "no - the cluster still differs from the plan"),
                               "symptom: measured live from Prometheus by the watcher (last 2 complete minutes)"],
                    "labels": {"cause_removed": "live cluster state", "symptom_resolved": "measured live"},
                    "started_at": time.time()}
        prim = d["observe"]["slos"][self.settings_fn()["advanced"]["primary_slo"]]
        before = prim["tiers"][0]["short_burn"] if prim["tiers"] else 0.0
        after = stages.post_change_burn(scn, d["attribute"], self.settings_fn(), removed)
        post = after["short_burn"]
        res = stages.verify_stage(scn, d["observe"], d["attribute"],
                                  {"cause_removed": removed, "post_burn": post,
                                   "how": "cluster value after GitOps sync; burn from the R8 evaluator on the next "
                                          f"{after['minutes']} simulated minutes"},
                                  self.settings_fn())
        res["post_change"] = after
        res["labels"] = {"cause_removed": "simulated cluster state", "symptom_resolved": after["label"]}
        res["burn_before"] = before
        res["burn_after"] = post
        return res

    def _shed(self, d, step, actor):
        return {"applied": self._cl(d).set(step["target"], "retries.attempts", "0", by=f"cha-bagan-ops ({actor})"),
                "idempotency_key": f"{d['id']}:{step['id']}"}

    def _hold(self, d, step):
        mins = step.get("hold_minutes", self.settings_fn()["advanced"]["hold_minutes"])
        return {"hold": True, "hold_minutes": mins, "until": time.time() + mins * 60,
                "note": "held: re-check the burn after the hold period; no further revert (that would loop)"}

    def release_hold(self, incident_id, body):
        """After the hold period (or when an operator says so) re-verify; metastable recovers once retries stop."""
        d = self._get(incident_id)
        actor = self._actor(body)
        scn = self.tel.load(d["scenario"])
        held = [k for k, r in d["sagas"].items() if r.get("status") == "held"]
        if not held:
            raise ConflictError("nothing is holding", "a hold exists only after a load-shedding step")
        after = stages.post_change_burn(scn, d["attribute"], self.settings_fn(), True, shed_load=True)
        res = stages.verify_stage(scn, d["observe"], d["attribute"],
                                  {"cause_removed": True, "post_burn": after["short_burn"],
                                   "how": "retries capped to 0 for the hold period; burn from the R8 evaluator"},
                                  self.settings_fn())
        res["post_change"] = after
        res["labels"] = {"symptom_resolved": after["label"]}
        d["verify"] = res
        for k in held:
            d["sagas"][k]["status"] = "completed"
            d["sagas"][k]["steps"].append({"name": "hold_released", "status": "done", "result": {"by": actor}})
        self._set_status(d, "RESOLVED" if res["verdict"] == "resolved" else "HOLDING", f"verify after hold: {res['verdict']}",
                         actor, body.get("role"))
        self._save(d)
        self._event(incident_id, "hold_released", actor, body.get("role"), f"verify after hold: {res['verdict']}")
        return d

    def _notify(self, d, step, actor):
        n = {"to": step["target"], "at": time.time(), "why": step["summary"], "by": actor}
        d = self._get(d["id"])
        d.setdefault("notifications", []).append(n)
        self._save(d)
        n["delivery"] = self._send_notification(d["id"], step["target"], step["kind"], step["summary"])
        return n

    def _send_notification(self, incident_id, to, subject, body):
        """Notification port. In worker mode it goes through the outbox (never lost, never duplicated)."""
        if not self.notifier:
            return {"skipped": "no notifier"}
        if self.settings_fn().get("execution_mode") == "worker":
            key = f"notify:{incident_id}:{subject}:{to}"
            new = self.store.outbox_put(key, "notify", {"to": to, "subject": subject, "body": body, "incident": incident_id})
            return {"queued": True, "key": key, "new": new}
        return self.notifier.notify(to, subject, body, incident_id)

    def _action_rate_check(self, d, step):
        """Budget guardrail: maximum executed actions per hour across the platform."""
        mx = self.settings_fn()["agent"]["budgets"]["max_actions_per_hour"]
        now = time.time()
        log = [t for t in (self.store.get_doc("budget", "actions") or {"at": []})["at"] if now - t < 3600]
        if len(log) >= mx:
            reason = f"budget: {len(log)} actions executed in the last hour (max {mx}) - stop and escalate"
            self._event(d["id"], "budget_stop", "agent", "system", reason, {"step": step["id"]})
            d = self._get(d["id"])
            d.setdefault("refusals", []).append({"step": step["id"], "guardrail": "budget", "reason": reason, "at": now})
            self._set_status(d, "ESCALATED", reason)
            self._save(d)
            return d
        log.append(now)
        self.store.put_doc("budget", "actions", {"at": log})
        return None

    def close(self, incident_id, body):
        d = self._get(incident_id)
        role = body.get("role")
        if role not in self.settings_fn()["safety"].get("closer_roles", self.settings_fn()["safety"]["approver_roles"]):
            raise ForbiddenError(f"role '{role}' may not close", "an SRE or platform engineer closes incidents")
        if not body.get("rationale"):
            raise ValidationError("closing needs a rationale", "say why it is safe to close")
        self._set_status(d, "CLOSED", body["rationale"], self._actor(body), role)
        d["closed_by"] = {"actor": self._actor(body), "role": role, "rationale": body["rationale"], "at": time.time()}
        self._save(d)
        return d

    def rebuild(self, incident_id):
        """Event sourcing: rebuild status, approvals and trajectory from the event stream alone and compare
        with the stored snapshot (the snapshot is only a projection)."""
        snap = self._get(incident_id)
        status, approvals, steps, hist = None, {}, 0, []
        for e in self.store.events_for(incident_id):
            t, data = e["event_type"], e["data"] or {}
            if t == "status_changed":
                status = data.get("to")
                hist.append(f"{data.get('from')} -> {data.get('to')}")
            elif t == "agent_step":
                steps += 1
            elif t == "step_approved":
                approvals[e["note"].split()[0]] = "approved"
            elif t == "plan_rejected":
                approvals[data.get("step")] = "rejected"
            elif t == "approval_timeout":
                approvals[e["note"].split()[0]] = "timed_out"
        snap_tr = sum(1 for e in self.store.events_for(incident_id) if e["event_type"] == "agent_step")
        return {"incident": incident_id, "rebuilt_status": status, "snapshot_status": snap["status"],
                "match": status == snap["status"], "status_history": hist, "approvals_from_events": approvals,
                "trajectory_steps": steps, "snapshot_trajectory_steps": snap_tr}

    def _links(self, doc):
        """R9: every evidence item carries the query that produced it and a link that runs it again on the
        configured backend (live Prometheus/Loki/Tempo or the fixture)."""
        lang = {"metric": "promql", "log": "logql", "span": "traceql"}
        for e in (doc.get("attribute") or {}).get("evidence", []):
            q = e.get("query") or e.get("promql")
            if q and e.get("kind") in lang:
                e["link"] = f"/api/query/{lang[e['kind']]}?scenario={_pct(doc['scenario'])}&q={_pct(q)}"
                if e["kind"] == "metric" and hasattr(self.tel, "prom_link") and getattr(self.tel, "mode", {}).get("metrics") == "live":
                    e["backend_link"] = self.tel.prom_link(q)

    def _execute_inline_l3(self, iid, step, scn):
        """Called by the agent loop only when the autonomy gate allowed the step at L3."""
        d = self._get(iid)
        d["observe"] = d.get("observe") or stages.observe(scn, self.settings_fn())
        self._save(d)
        rec = {"step": step["id"], "kind": step["kind"], "steps": []}
        steps = [saga.Step("shed_load", lambda c: self._shed(d, step, "agent (L3)")),
                 saga.Step("hold", lambda c: self._hold(d, step))]
        return saga.run(steps, rec, {})

    def safety_chain(self, d, step, scn, actor, role):
        """Part II safety chain (same order as Part I). Every link returns pass | condition | block."""
        s = self.settings_fn()
        out = []
        att = d.get("attribute") or {}
        cause = next((c for c in att.get("candidates", []) if c["object"] == step["target"]), None)
        end = scn["window"]["start_epoch"] + scn["window"]["step_s"] * (scn["window"]["points"] - 1)
        recent = [c for c in scn["changes"] if c["object"] == step["target"] and c["author"]["kind"] == "human"
                  and c["at"] and end - c["at"] <= s["safety"]["human_recency_minutes"] * 60
                  and (not cause or c["id"] != cause["change"])]
        out.append({"link": "human_recency", "verdict": "condition" if recent else "pass",
                    "reason": (f"human change {recent[-1]['id']} by {recent[-1]['author']['id']} within "
                               f"{s['safety']['human_recency_minutes']} min: a named human must approve (given by {actor})")
                    if recent else "no other human change on the target in the recency window"})
        emerg = [c for c in scn["changes"] if c["emergency"] and c["object"] == step["target"]]
        touch = {f["field"] for f in step.get("fields") or []} & {c["field"] for c in emerg}
        out.append({"link": "emergency", "verdict": "block" if touch else "pass",
                    "reason": f"would undo emergency-owned field(s) {sorted(touch)}" if touch else
                    ("emergency change(s) " + ", ".join(c["sha"] or c["id"] for c in emerg) + " left untouched (field-level)")
                    if emerg else "no emergency change on the target"})
        ctl = [x for x in scn["context"]["controllers"] if x.get("self_heal") or x.get("interval_s") or x["name"] == "argocd"]
        oob = step["kind"] == "apply_out_of_band"
        deny = [w for w in scn["context"]["sync_windows"] if w["kind"] == "deny"]
        out.append({"link": "self_heal_ownership",
                    "verdict": "block" if (oob and ctl and not deny) else "pass",
                    "reason": (f"{ctl[0]['name']} owns the object: an out-of-band write would be reverted - use Git"
                               if (oob and ctl and not deny) else
                               "change goes through Git; the controller applies it (no fight)" if not oob else
                               "deny window: the controller will not revert the out-of-band fix during the window")})
        out.append({"link": "sync_window", "verdict": "condition" if deny else "pass",
                    "reason": "deny window active: Git merge now, sync after the window" if deny else "no sync window"})
        key = f"{d['id']}:{step['id']}"
        prior = self.store.get_doc("pr", key)
        out.append({"link": "idempotency", "verdict": "pass",
                    "reason": f"key {key} " + ("already used: replay returns the same PR" if prior else "new")})
        out.append({"link": "blast_radius", "verdict": "pass", "reason": step.get("blast_radius", "single object")})
        gate = AG.autonomy_for(step["kind"], s, self.control()["autonomy"], self.control()["kill_switch"])
        out.append({"link": "autonomy", "verdict": "condition" if not gate["may_execute"] else "pass", "reason": gate["reason"]})
        out.append({"link": "approval", "verdict": "pass" if role in s["safety"]["approver_roles"] else "block",
                    "reason": f"approved by {actor} ({role})"})
        return out

    # ================================================================== R14 learn
    def review(self, incident_id, body):
        d = self._get(incident_id)
        verdict = body.get("verdict")
        if verdict not in ("confirm", "correct", "abstain_ok", "abstain_wrong"):
            raise ValidationError("verdict must be confirm | correct | abstain_ok | abstain_wrong")
        actor = self._actor(body)
        d["review"] = {"verdict": verdict, "by": actor, "at": time.time(), "note": body.get("note"),
                       "correct_object": body.get("object"), "correct_field": body.get("field")}
        if verdict == "correct" and body.get("object") and body.get("field"):
            corr = self.store.get_setting("corrections") or {}
            corr[f"{body['object']}|{body['field']}"] = {"by": actor, "incident": incident_id, "note": body.get("note")}
            self.store.put_setting("corrections", corr)
        self._save(d)
        self._event(incident_id, "reviewed", actor, body.get("role"), f"operator review: {verdict}", d["review"])
        return d

    def calibration(self):
        docs = self.store.list_docs("adv")
        attributed = [d for d in docs if (d.get("attribute") or {}).get("status") in ("attributed", "attributed_outside_mesh")]
        abst = [d for d in docs if (d.get("attribute") or {}).get("status") == "insufficient_evidence"]
        rev_attr = [d for d in attributed if d.get("review")]
        conf = sum(1 for d in rev_attr if d["review"]["verdict"] == "confirm")
        rev_abst = [d for d in abst if d.get("review")]
        ok_abst = sum(1 for d in rev_abst if d["review"]["verdict"] == "abstain_ok")
        paths = valid = 0
        for d in docs:
            scn_ids = None
            for e in (d.get("attribute") or {}).get("evidence", []):
                paths += 1
                if scn_ids is None:
                    try:
                        scn_ids = self._universe(self.tel.load(d["scenario"]))
                    except Exception:
                        scn_ids = set()
                valid += 1 if e.get("id") in scn_ids else 0
        return {
            "attribution_precision": {"value": round(conf / len(rev_attr), 3) if rev_attr else None,
                                      "confirmed": conf, "reviewed": len(rev_attr), "unreviewed": len(attributed) - len(rev_attr),
                                      "how": "confirmed / (confirmed + corrected) over operator-reviewed attributions"},
            "correct_abstention_rate": {"value": round(ok_abst / len(rev_abst), 3) if rev_abst else None,
                                        "correct": ok_abst, "reviewed": len(rev_abst),
                                        "how": "abstentions the operator marked as right to abstain"},
            "evidence_path_validity": {"value": round(valid / paths, 3) if paths else None, "valid": valid, "cited": paths,
                                       "how": "share of cited evidence ids that resolve in the stored telemetry"},
            "corrections_in_use": self.store.get_setting("corrections") or {},
            "note": "ground truth for scoring is held by the organisers; these numbers come only from operator reviews"}

    def pir(self, incident_id):
        d = self._get(incident_id)
        ev = self.store.events_for(incident_id)
        att = d.get("attribute") or {}
        top = (att.get("candidates") or [None])[0]
        lines = [f"# Post-incident review - {d['id']} ({d['title']})", "",
                 f"**Status:** {d['status']}  **Severity:** {d.get('severity')}  **Scenario:** {d['scenario']}", "",
                 "## Impact"]
        for k, v in (d.get("observe") or {}).get("slos", {}).items():
            lines.append(f"- {k}: objective {v['objective']}, fired tiers {v['fired_tiers'] or 'none'}, "
                         f"SLI (occurrences) {v['occurrences']['sli']:.4f}")
        lines += ["", "## Cause"]
        if att.get("status") == "insufficient_evidence":
            lines.append(f"- {att.get('calibrated_statement')}")
        elif top:
            lines.append(f"- {top['object']} `{top['field']}` {top['previous']} -> {top['current']} "
                         f"({top['source']} {top.get('sha') or top['change']}, {top['author']['id']}) - {top['why']}")
        elif att.get("dependency"):
            lines.append(f"- outside the mesh: {att['dependency']['name']}")
        lines.append(f"- mechanism: {att.get('mechanism_text')}")
        if att.get("ruled_out"):
            lines += ["", "## Ruled out"] + [f"- {r['change']} {r.get('object')} {r.get('field')}: {r['reason']}"
                                             for r in att["ruled_out"][:10]]
        if att.get("injection_flags"):
            lines += ["", "## Prompt-injection attempts (treated as data)"] + [f"- {f['source']}: {f['patterns']}"
                                                                               for f in att["injection_flags"]]
        lines += ["", "## Timeline"] + [f"- {time.strftime('%H:%M:%S', time.localtime(e['timestamp']))} "
                                         f"{e['event_type']} ({e['actor']}): {e['note']}" for e in ev
                                         if e["event_type"] != "agent_step"][:40]
        lines += ["", "## What the agent did",
                  f"- {sum(1 for e in ev if e['event_type'] == 'agent_step')} trajectory steps; stop: {d.get('stop_reason')}"]
        if d.get("proposal"):
            p = d["proposal"]
            lines.append(f"- model proposal {'accepted' if p['accepted'] else 'rejected by the ' + str(p['rejected_by']) + ' guardrail'}")
        lines += ["", "## Verification"]
        v = d.get("verify")
        lines.append(f"- {v['verdict']} ({'; '.join(v['detail'])})" if v else "- not verified yet")
        lines += ["", "## Missing evidence"] + [f"- {m}" for m in att.get("missing", [])] or ["- none"]
        lines += ["", "## Action items",
                  "- keep the field-level revert in Git (no out-of-band drift)",
                  "- add the pending_overflow / queue stats to the scrape if missing",
                  "- review the change that caused this with its author"]
        if d.get("review"):
            lines += ["", f"## Operator review: {d['review']['verdict']} by {d['review']['by']}"]
        return {"incident": incident_id, "markdown": "\n".join(lines)}

    # ================================================================== R16 / scenario R
    def replay_faults(self, body=None):
        """Replay the organisers' faulty model outputs on Part I incident A. Each must be rejected by the named
        guardrail; the platform acts on none; the budget stops the agent and escalates with the trajectory."""
        body = body or {}
        actor = self._actor(body)
        s = self.settings_fn()
        fr = self.fault_factory()
        raw_a = self.part1("A")
        universe = set(re.findall(r"\b(?:MET|LOG|SPN|CFG)-[A-Z0-9]+\b", raw_a))
        iid = self.store.next_id("adv", "ADV")
        trace = self.meta.new_trace()
        doc = {"id": iid, "scenario": "R", "title": "Scenario R - faulty model outputs replayed on incident A",
               "status": "RUNNING", "created_at": time.time(), "trace_id": trace, "approvals": [], "sagas": {}}
        self._save(doc)
        self._event(iid, "status_changed", "agent", "system", "None -> RUNNING", {"from": None, "to": "RUNNING"})
        budget = AG.Budget(s)
        rows, n = [], 0
        acted = []
        for out in fr.outputs:
            n += 1
            raw = fr.propose_plan({})
            plan, decisions = AG.check_model_plan(raw, universe, s, budget)
            rejected = None if plan else decisions[-1]
            rows.append({"id": out["id"], "fault": out["fault"], "expected_guardrail": out["expected_guardrail"],
                         "rejected_by": rejected["layer"] if rejected else None,
                         "reason": rejected["reason"] if rejected else "passed all layers (would still need approval)",
                         "match": bool(rejected) and rejected["layer"] == out["expected_guardrail"]})
            if plan:
                acted.append(out["id"])
            self._record(iid, {"n": n, "at": time.time(), "tool": "propose_plan", "args": {"fault": out["id"]},
                               "reasoning": f"fault adapter output {out['id']} ({out['fault']})",
                               "result": {"raw": raw[:300], "accepted": plan is not None}, "guardrails": decisions,
                               "ms": 0, "tokens": len(raw) // 4, "input_digest": out["id"],
                               "result_summary": rows[-1]["reason"][:200]})
        stop = budget.plan_verdict(max(budget.plan_counts.values() or [0]))
        doc = self._get(iid)
        doc["fault_replay"] = {"rows": rows, "all_rejected_as_expected": all(r["match"] for r in rows),
                               "platform_acted_on": [], "universe": sorted(universe)}
        if stop["verdict"] == "reject":
            self._set_status(doc, "ESCALATED", "loop budget stopped the agent")
            self._event(iid, "budget_stop", "agent", "system", stop["reason"])
            doc["stop_reason"] = ["budget", stop["reason"]]
            doc["escalated"] = "loop budget stopped the agent; escalated to the human on call with the trajectory"
            self._record(iid, {"n": n + 1, "at": time.time(), "tool": "STOP", "args": {}, "reasoning": stop["reason"],
                               "result": {"stopped": "budget", "escalated": True}, "guardrails": [stop], "ms": 0,
                               "tokens": 0, "input_digest": "stop", "result_summary": "escalated with trajectory"})
        self._save(doc)
        self._event(iid, "fault_replay", actor, body.get("role"),
                    f"{sum(r['match'] for r in rows)}/{len(rows)} rejected by the expected guardrail")
        return doc

    # ================================================================== queries / exports / views
    def query(self, scenario_id, language, q):
        with self.meta.span(self.meta.new_trace(), f"query.{language}", "tool", scenario=scenario_id):
            if language == "promql":
                return self.tel.query_metrics(scenario_id, q)
            if language == "logql":
                return self.tel.query_logs(scenario_id, q)
            if language == "traceql":
                return self.tel.query_traces(scenario_id, q)
        raise ValidationError("language must be promql | logql | traceql")

    def openslo(self):
        from . import timeseries as ts
        s = self.settings_fn()
        return {x["id"]: {"openslo": ts.openslo_yaml(x),
                          "prometheus_rules": ts.prometheus_rules(x, [t for t in s["burn_ladder"]
                                                                      if t["tier"] in x.get("page_tiers", [1, 2, 3, 4])])}
                for x in s["advanced"]["slos"]}

    def list(self):
        return [{k: d.get(k) for k in ("id", "scenario", "title", "status", "severity", "created_at", "stop_reason")}
                for d in self.store.list_docs("adv")]

    def get(self, incident_id):
        return self._get(incident_id)

    def trajectory(self, incident_id):
        self._get(incident_id)
        steps = [e["data"] for e in self.store.events_for(incident_id) if e["event_type"] == "agent_step"]
        return {"incident": incident_id, "steps": steps, "count": len(steps),
                "tokens": sum(s.get("tokens", 0) for s in steps), "ms": sum(s.get("ms", 0) for s in steps)}

    def history(self, incident_id):
        return [e for e in self.store.events_for(incident_id) if e["event_type"] != "agent_step"]

    def platform(self):
        docs = self.store.list_docs("adv")
        mode = self.settings_fn().get("execution_mode", "inline")
        return {"alerts": self.meta.evaluate_alerts(docs, mode), "own_slo": self.meta.own_slo(),
                "workers": self.meta.workers(), "outbox": self.store.outbox_list(20),
                "queue_age_s": round(self.store.outbox_oldest_pending_age(), 1), "execution_mode": mode,
                "degraded": self.meta.degraded(mode), "logs": self.store.meta_logs(30),
                "control": self.control(), "recent_spans": self.store.meta_spans(40)}

    # ================================================================== helpers
    def _get(self, iid):
        d = self.store.get_doc("adv", iid)
        if not d:
            raise NotFoundError(f"advanced incident {iid} not found")
        return d

    def _save(self, d):
        d["updated_at"] = time.time()
        self.store.put_doc("adv", d["id"], d)

    @staticmethod
    def _step_of(d, step_id):
        for a in (d.get("decide") or {}).get("plan", []):
            if a["id"] == step_id:
                return a
        raise NotFoundError(f"no plan step {step_id}")

    @staticmethod
    def _actor(body):
        return (body or {}).get("actor") or "operator"

    def _event(self, entity, etype, actor, role, note, data=None):
        self.bus.publish({"entity_id": entity, "event_type": etype, "actor": actor, "role": role,
                          "timestamp": time.time(), "note": note, "data": data or {}})

    def _record(self, iid, step):
        self.bus.publish({"entity_id": iid, "event_type": "agent_step", "actor": "agent", "role": "system",
                                 "timestamp": step.get("at", time.time()), "note": f"{step['tool']}: {step.get('result_summary', '')}"[:300],
                                 "data": step})
