"""The incident workflow (Pipes and Filters): Observe -> Attribute -> Decide
-> Remediate -> Verify. Each stage can end the chain with a recorded reason.
Only the state machine changes incident status; only this service calls it.
"""
import copy
import time

from . import sli, attribution as attr, blast, safety, plan as planlib, guardrails
from .lifecycle import transition
from .errors import (ValidationError, NotFound, Forbidden, ApprovalRequired, InvalidTransition,
                     RecentHumanChange, ControllerConflict, VerificationRequired, ActionRefused)
from .timeutil import to_bst

HUMAN_ROLES = {"sre", "platform", "service_owner", "manager"}


class IncidentService:
    def __init__(self, telemetry, store, reasoning, fallback_reasoning, remediation, clock, base_settings):
        self.telemetry = telemetry
        self.store = store
        self.reasoning = reasoning
        self.fallback = fallback_reasoning
        self.remediation = remediation
        self.clock = clock
        self.base_settings = base_settings

    # ------------------------------------------------------------ settings
    def settings(self):
        s = copy.deepcopy(self.base_settings)
        slo = self.store.get_setting("slo")
        if slo:
            s["slo"]["default"].update(slo)
        ex = self.store.get_setting("exclusions")
        if ex:
            for k, on in ex.items():
                s["exclusions"].setdefault(k, {})["enabled"] = bool(on)
        assumption = self.store.get_setting("long_window_assumption")
        if assumption:
            s["long_window_assumption"] = assumption
        s["autonomy_level"] = self.store.get_setting("autonomy_level") or s["autonomy_level"]
        s["kill_switch"] = bool(self.store.get_setting("kill_switch"))
        return s

    def update_settings(self, body, actor):
        changed = {}
        if "objective" in body or "window_days" in body:
            slo = self.store.get_setting("slo") or {}
            if "objective" in body:
                obj = float(body["objective"])
                if not 0 < obj < 1:
                    raise ValidationError("objective must be between 0 and 1", "e.g. 0.999 or 0.99")
                slo["objective"] = obj
            if "window_days" in body:
                wd = int(body["window_days"])
                if wd <= 0:
                    raise ValidationError("window_days must be positive")
                slo["window_days"] = wd
            self.store.put_setting("slo", slo)
            changed["slo"] = slo
        if "exclusions" in body:
            if not isinstance(body["exclusions"], dict):
                raise ValidationError("exclusions must be an object like {\"canary\": true}")
            self.store.put_setting("exclusions", body["exclusions"])
            changed["exclusions"] = body["exclusions"]
        if "long_window_assumption" in body:
            if body["long_window_assumption"] not in ("observed_short", "sustained", "clean_prior"):
                raise ValidationError("long_window_assumption must be observed_short, sustained or clean_prior")
            self.store.put_setting("long_window_assumption", body["long_window_assumption"])
            changed["long_window_assumption"] = body["long_window_assumption"]
        if "autonomy_level" in body:
            if body["autonomy_level"] not in safety.AUTONOMY:
                raise ValidationError("autonomy_level must be L0, L1, L2 or L3")
            self.store.put_setting("autonomy_level", body["autonomy_level"])
            changed["autonomy_level"] = body["autonomy_level"]
        if "kill_switch" in body:
            self.store.put_setting("kill_switch", bool(body["kill_switch"]))
            changed["kill_switch"] = bool(body["kill_switch"])
        if not changed:
            raise ValidationError("nothing to change", "send objective, window_days, exclusions, "
                                  "long_window_assumption, autonomy_level or kill_switch")
        self._event("settings", "settings_changed", actor, "operator", f"settings changed: {changed}", changed)
        recomputed = self.recompute_all(actor)
        return {"changed": changed, "recomputed_incidents": recomputed, "settings": self.public_settings()}

    def public_settings(self):
        s = self.settings()
        return {"slo": s["slo"], "exclusions": s["exclusions"], "burn_ladder": s["burn_ladder"],
                "long_window_assumption": s["long_window_assumption"], "autonomy_level": s["autonomy_level"],
                "kill_switch": s["kill_switch"], "safety": s["safety"],
                "reasoning_adapter": getattr(self.reasoning, "name", "?")}

    # ------------------------------------------------------------ helpers
    def _event(self, entity_id, event_type, actor, role, note, data=None):
        ev = {"entity_id": entity_id, "event_type": event_type, "actor": actor, "role": role,
              "timestamp": time.time(), "note": note, "data": data or {}}
        self.store.append_event(ev)
        return ev

    def _load(self, incident_id):
        inc = self.store.get_incident(incident_id)
        if not inc:
            raise NotFound(f"incident {incident_id!r} not found",
                           "no identifier was substituted; list incidents with GET /api/incidents")
        return inc

    def _scenario_for(self, inc):
        raw = self.store.get_fixture(inc["scenario"])
        if raw is None:
            raise NotFound(f"stored telemetry for scenario {inc['scenario']} not found")
        scn = self.telemetry.parse_scenario(inc["scenario"], raw["json"], raw["source"])
        self.clock.set_replay_time(scn["window"]["end_epoch"])
        if inc.get("id"):
            self.remediation.ensure_loaded(scn, inc.get("executions", []))
        return scn

    def _objective(self, s, service="payments-api"):
        o = dict(s["slo"]["default"])
        o.update(s["slo"].get("services", {}).get(service, {}))
        return o

    # ------------------------------------------------------------ OBSERVE
    def observe(self, scn, s):
        obj = self._objective(s)
        ind = sli.compute_indicator(scn["requests"], set(scn["context"]["edge_services"]), s)
        ladder = sli.evaluate_ladder(ind["error_rate"], obj["objective"], scn["window"]["span_s"], s)
        budget = sli.error_budget(ind["user_failed"], obj["objective"], obj["window_days"], scn["window"]["rps"])
        mp = sli.metric_path(scn["metrics"], s)
        return ind, ladder, budget, mp

    # ------------------------------------------------------------ AI step
    def _ai(self, scn):
        """Run the AI port with validation; fall back to rules on any failure."""
        out = {"adapter": getattr(self.reasoning, "name", "?"), "status": "ok",
               "rejections": [], "injection_flags": [], "log_modes": {}, "intent": {}}
        # Input guardrail: untrusted text is scanned, flagged, and never obeyed.
        for log in scn["logs"]:
            hits = guardrails.detect_injection(log.get("message"))
            if hits:
                out["injection_flags"].append({"source": "log", "id": log["id"], "patterns": hits})
        for rev in scn["revisions"]:
            hits = guardrails.detect_injection(rev.get("message"))
            if hits:
                out["injection_flags"].append({"source": "commit", "id": rev["id"], "patterns": hits})

        unstructured = [l for l in scn["logs"] if not l.get("response_flags")]
        log_ids = {l["id"] for l in scn["logs"]}
        for adapter_try in (self.reasoning, self.fallback):
            try:
                res = adapter_try.classify_logs(unstructured)
                acc, rej = guardrails.validate_log_classification(res, log_ids)
                out["rejections"] += rej
                out["log_modes"] = acc
                if adapter_try is self.fallback and self.reasoning is not self.fallback:
                    out["status"] = "fallback_rules"
                break
            except Exception as e:  # breaker: model down -> rules
                out["rejections"].append(f"{getattr(adapter_try, 'name', '?')} unavailable: {e}")
                out["status"] = "fallback_rules"
        for rev in scn["revisions"]:
            for adapter_try in (self.reasoning, self.fallback):
                try:
                    res, err = guardrails.validate_intent(adapter_try.judge_intent(rev, scn["context"]), rev["id"])
                    if err:
                        out["rejections"].append(err)
                        out["status"] = "fallback_rules"
                        continue
                    out["intent"][rev["id"]] = dict(res, by=getattr(adapter_try, "name", "?"))
                    break
                except Exception as e:
                    out["rejections"].append(f"{getattr(adapter_try, 'name', '?')} intent failed: {e}")
                    out["status"] = "fallback_rules"
        return out

    def _narrate(self, inc):
        facts = {k: inc.get(k) for k in ("summary", "severity", "severity_reason")}
        facts["cause"] = (inc.get("attribution") or {}).get("cause")
        facts["missing"] = (inc.get("attribution") or {}).get("missing")
        facts["error_rate"] = inc["indicator"]["error_rate"]
        facts["raw_error_rate"] = inc["indicator"]["raw_error_rate"]
        for adapter_try in (self.reasoning, self.fallback):
            try:
                res, err = guardrails.validate_narrative(adapter_try.narrate(facts))
                if err:
                    inc["ai"]["rejections"].append(err)
                    continue
                return dict(res, by=getattr(adapter_try, "name", "?"))
            except Exception as e:
                inc["ai"]["rejections"].append(f"narrative failed: {e}")
        return {"narrative": "AI unavailable - see evidence below. Record kept for manual review.",
                "unknowns": [], "by": "none"}

    # ------------------------------------------------------------ run chain
    def list_scenarios(self):
        return self.telemetry.list_scenarios()

    def run_scenario(self, scenario_id, actor="operator"):
        scn, raw_json, source = self.telemetry.load_scenario(scenario_id)
        self.store.save_fixture(scenario_id, source, raw_json)
        self.clock.set_replay_time(scn["window"]["end_epoch"])
        self.remediation.reset(scn)
        s = self.settings()

        ind, ladder, budget, mp = self.observe(scn, s)
        inc_id = self.store.next_incident_id()
        inc = {
            "id": inc_id, "scenario": scenario_id, "scenario_title": scn["title"], "source": source,
            "status": "DETECTED", "created_at": time.time(),
            "window": {k: scn["window"][k] for k in ("start", "end", "span_s", "rps")},
            "replay_now_bst": to_bst(scn["window"]["end_epoch"]),
            "indicator": ind, "ladder": ladder, "budget": budget, "metric_path": mp,
            "approvals": {}, "executions": [], "verification": None, "verification_failures": 0,
            "closure": None, "reopens": [], "corrections": [],
        }
        self._event(inc_id, "incident_detected", "platform", "system",
                    f"scenario {scenario_id} replayed from {source}; raw error rate {ind['raw_error_rate']:.2%}")
        self._event(inc_id, "indicator_computed", "platform", "system",
                    f"SLI {ind['sli']:.4%} (user-visible error {ind['error_rate']:.2%}); "
                    f"single-window burn {ladder['single_window_burn']:.1f}x; fired tiers {ladder['fired_tiers']}",
                    {"exclusions": ind["exclusions"]})

        if not blast.is_anomaly(ind, {}):
            inc.update(summary="No anomaly: nothing user-visible is wrong", severity="NONE",
                       severity_reason="no failures in the window")
            inc["chain_ended"] = {"stage": "observe", "reason": "no failures"}
            self.store.save_incident(inc)
            return inc

        # ATTRIBUTE
        transition(inc, "ATTRIBUTING", "anomaly detected")
        ai = self._ai(scn)
        inc["ai"] = ai
        for f in ai["injection_flags"]:
            self._event(inc_id, "injection_flagged", "platform", "system",
                        f"possible prompt injection in {f['source']} {f['id']} - treated as data, not obeyed", f)
        a = attr.attribute(scn, ind, ai["log_modes"], ai["intent"])
        inc["attribution"] = a
        if a["status"] == "attributed":
            transition(inc, "ATTRIBUTED", f"cause claimed: {a['cause']['object']}")
            c = a["cause"]
            self._event(inc_id, "cause_attributed", "platform", "system",
                        f"{c['object']} {c['field']}: {c['previous_value']} -> {c['current_value']} "
                        f"({c['change_event']})", {"evidence": [e["id"] for e in a["evidence"]]})
        else:
            transition(inc, "NEEDS_REVIEW", "evidence insufficient for a specific object/field/value")
            self._event(inc_id, "cause_declined", "platform", "system",
                        f"declined to attribute; missing: {a.get('missing')}; {a.get('question', '')}")

        # DECIDE (R3)
        br = blast.blast_radius(scn, ind, a)
        sev, why = blast.severity(ind, ladder, a, br)
        inc.update(blast_radius=br, severity=sev, severity_reason=why)
        inc["summary"] = self._summary(inc)
        self._event(inc_id, "severity_changed", "platform", "system", f"severity set to {sev}: {why}")

        if inc["status"] == "ATTRIBUTED":
            if not self._earlier_attempt_failed(inc, scn, s):
                self._plan_and_route(inc, scn, s, actor="auto-agent")
        inc["narrative"] = self._narrate(inc)
        self.store.save_incident(inc)
        return inc

    def _earlier_attempt_failed(self, inc, scn, s):
        """Scenario H: a remediation already ran inside the window and the indicator did
        not recover. Record it as a failed verification and escalate - never loop."""
        att = scn["context"].get("remediation_attempt") or {}
        if not att.get("action"):
            return False
        after = self.remediation.observe_after(inc)
        obj = self._objective(s)
        if after["monitored_service_up"] and after["error_rate"] <= 1 - obj["objective"]:
            return False
        transition(inc, "PLANNING", "an earlier remediation attempt is on record; checking whether it worked")
        actions = planlib.build_plan(inc["attribution"], scn)
        ctx = self._guard_ctx(scn, s)
        inc["plan"] = {"id": f"PLAN-{inc['id'].split('-')[1]}-1", "actions": actions,
                       "evaluations": {a["id"]: safety.evaluate(a, ctx) for a in actions}}
        rec = {"action_id": "EARLIER", "kind": att.get("action"), "target": att.get("target"),
               "actor": "earlier attempt (from telemetry)", "role": "agent", "at": self.clock.now(),
               "idempotency_key": None, "before": None, "after": {att.get("target"): att.get("applied_value")},
               "note": att.get("note"), "outcome": "applied, did not recover"}
        inc["executions"].append(rec)
        check = {"at": self.clock.now(), "error_rate_after": inc["indicator"]["error_rate"],
                 "allowed": 1 - obj["objective"], "monitored_service_up": after["monitored_service_up"],
                 "label": f"observed in telemetry after the attempt at {att.get('at')}: {att.get('note', '')}",
                 "cause_removed": False, "recovered": False}
        inc["verification_failures"] = 1
        inc["failed_verifications"] = [check]
        self._event(inc["id"], "action_executed", "earlier attempt", "agent",
                    f"{att.get('action')} on {att.get('target')} set value {att.get('applied_value')} ({att.get('note', '')})", rec)
        reason = (f"recovery NOT observed after the earlier {att.get('action')}: user-visible error "
                  f"{inc['indicator']['error_rate']:.2%}, monitored service up={after['monitored_service_up']}. "
                  "No retry loop - handing to a human with the evidence bundle")
        transition(inc, "ESCALATED", reason)
        inc["evidence_bundle"] = {"attribution": inc.get("attribution"), "executions": inc["executions"],
                                  "failed_verifications": inc["failed_verifications"],
                                  "indicator": inc["indicator"]["error_rate"], "proposed_plan": inc["plan"]["id"]}
        self._event(inc["id"], "incident_escalated", "platform", "system", reason, {"bundle": "attached to incident"})
        return True

    def _summary(self, inc):
        a = inc.get("attribution") or {}
        c = a.get("cause")
        if c:
            return f"{inc['severity']}: {c['object']} {c['field']} {c['previous_value']} -> {c['current_value']}"
        return f"{inc.get('severity')}: cause not attributed ({a.get('mode') or 'unknown mode'})"

    def _guard_ctx(self, scn, s):
        return {"now": self.clock.now(), "settings": s, "controllers": scn["context"]["controllers"],
                "emergency_pattern": scn["context"]["emergency_pattern"] or s["safety"]["emergency_pattern_default"],
                "sync_windows": scn["context"]["sync_windows"], "autonomy": s["autonomy_level"],
                "kill_switch": s["kill_switch"]}

    def _plan_and_route(self, inc, scn, s, actor):
        transition(inc, "PLANNING", "building recovery ladder plan")
        actions = planlib.build_plan(inc["attribution"], scn)
        plan_id = f"PLAN-{inc['id'].split('-')[1]}-{len(inc.get('plans_history', [])) + 1}"
        if inc.get("plan"):
            inc.setdefault("plans_history", []).append(inc["plan"])
        ctx = self._guard_ctx(scn, s)
        evals = {}
        for act in actions:
            act["approval"] = inc["approvals"].get(act["id"])
            evals[act["id"]] = safety.evaluate(act, ctx)
            act["requires_approval"] = evals[act["id"]]["decision"] == "requires_approval"
        inc["plan"] = {"id": plan_id, "actions": actions, "evaluations": evals}
        self._event(inc["id"], "plan_proposed", actor, "agent",
                    f"{plan_id}: " + " -> ".join(f"{a['ladder_level']}({a['target']})" for a in actions))

        refused = [a for a in actions if evals[a["id"]]["decision"] == "refused"]
        for a in refused:
            reason = "; ".join(v["reason"] for v in evals[a["id"]]["blocking"])
            self._event(inc["id"], "action_refused", "platform", "system", f"{a['id']} {a['kind']} refused: {reason}",
                        {"guards": [v["guard"] for v in evals[a["id"]]["blocking"]]})
        executable = [a for a in actions if a["kind"] not in ("escalate", "no_op_observe")
                      and evals[a["id"]]["decision"] != "refused"]
        if refused and not executable:
            transition(inc, "ESCALATED", "every remediating action was refused by the safety chain")
            self._event(inc["id"], "incident_escalated", "platform", "system",
                        "two controllers would contend / action refused; a human owns this", {"refused": [a["id"] for a in refused]})
            return
        if not executable:
            transition(inc, "ESCALATED", "no safe automatic action exists; the owner decides")
            self._event(inc["id"], "incident_escalated", "platform", "system", "no executable remediation in plan")
            return
        need = [a for a in executable if evals[a["id"]]["decision"] == "requires_approval"]
        if need:
            transition(inc, "AWAITING_APPROVAL", "plan holds actions that need a human")
            for a in need:
                reason = "; ".join(f"[{v['guard']}] {v['reason']}" for v in evals[a["id"]]["blocking"])
                self._event(inc["id"], "approval_requested", "platform", "system",
                            f"{a['id']} {a['kind']} on {a['target']} needs approval by sre/platform: {reason}")
            return
        # Everything allowed: L3 agent executes, then verifies.
        for a in executable:
            self._execute_action(inc, a, actor="auto-agent", role="agent",
                                 key=f"auto-{inc['id']}-{a['id']}")
        if inc["status"] == "EXECUTING":
            transition(inc, "VERIFYING", "action completed; waiting to observe the indicator recover")
            self._verify(inc, scn, s, actor="platform")

    # ------------------------------------------------------------ R2 human review
    def attribution_decision(self, incident_id, body):
        inc = self._load(incident_id)
        decision = body.get("decision")
        actor, role = body.get("actor"), body.get("role")
        if decision not in ("confirm", "correct", "decline"):
            raise ValidationError("decision must be confirm, correct or decline")
        if not actor or role not in HUMAN_ROLES:
            raise ValidationError("actor and a human role (sre, platform, service_owner, manager) are required")
        scn = self._scenario_for(inc)
        s = self.settings()
        if decision == "confirm":
            if inc["status"] not in ("ATTRIBUTED", "PLANNING", "AWAITING_APPROVAL"):
                raise InvalidTransition(f"nothing to confirm in status {inc['status']}",
                                        "confirm is for a claimed cause")
            inc["attribution"]["confirmed_by"] = {"actor": actor, "role": role, "at": time.time(),
                                                  "rationale": body.get("rationale", "")}
            self._event(incident_id, "cause_confirmed", actor, role, body.get("rationale", "attribution confirmed"))
        elif decision == "decline":
            if inc["status"] == "AWAITING_APPROVAL":
                transition(inc, "NEEDS_REVIEW", f"operator rejected the attribution: {body.get('rationale', '')}")
            elif inc["status"] != "NEEDS_REVIEW":
                raise InvalidTransition(f"cannot decline from {inc['status']}", "decline while awaiting approval or review")
            self._event(incident_id, "cause_declined", actor, role, body.get("rationale", "operator declined"))
        else:  # correct
            for f in ("object_kind", "object_name", "field", "previous_value", "current_value", "change_event"):
                if not body.get(f):
                    raise ValidationError(f"field '{f}' is required for a correction")
            rev = next((r for r in scn["revisions"] if r.get("commit_sha") == body["change_event"]
                        and r.get("object_name") == body["object_name"]), None)
            if not rev:
                raise NotFound(f"change event {body['change_event']} on {body['object_kind']}/{body['object_name']} "
                               "not found in revision history", "unknown identifiers are never substituted")
            if inc["status"] == "NEEDS_REVIEW":
                transition(inc, "ATTRIBUTING", "reviewer supplied input")
            elif inc["status"] not in ("ATTRIBUTED", "ATTRIBUTING"):
                raise InvalidTransition(f"cannot correct attribution in {inc['status']}")
            before = copy.deepcopy(inc["attribution"].get("cause"))
            cause = attr._cause_from([rev])
            inc["attribution"].update(status="attributed", cause=cause, corrected_by=actor)
            inc["corrections"].append({"actor": actor, "role": role, "at": time.time(), "before": before,
                                       "after": cause, "rationale": body.get("rationale", "")})
            self.store.put_setting(f"correction:{rev.get('object_kind')}/{rev.get('object_name')}",
                                   {"field": rev.get("field"), "by": actor})
            if inc["status"] == "ATTRIBUTING":
                transition(inc, "ATTRIBUTED", "cause supplied by reviewer")
            self._event(incident_id, "cause_attributed", actor, role,
                        f"operator correction: {cause['object']} {cause['field']}", {"before": before, "after": cause})
            inc["summary"] = self._summary(inc)
            if inc["status"] == "ATTRIBUTED":
                self._plan_and_route(inc, scn, s, actor="agent")
        self.store.save_incident(inc)
        return inc

    def change_severity(self, incident_id, body):
        inc = self._load(incident_id)
        sev, reason, actor = body.get("severity"), body.get("reason"), body.get("actor")
        if sev not in ("SEV-1", "SEV-2", "SEV-3", "UNATTRIBUTED"):
            raise ValidationError("severity must be SEV-1, SEV-2, SEV-3 or UNATTRIBUTED")
        if not reason or not actor:
            raise ValidationError("reason and actor are required to change severity")
        old = inc.get("severity")
        inc.update(severity=sev, severity_reason=f"{reason} (set by {actor})")
        self._event(incident_id, "severity_changed", actor, body.get("role", "operator"),
                    f"{old} -> {sev}: {reason}")
        self.store.save_incident(inc)
        return inc

    # ------------------------------------------------------------ R4/R5 approvals + actions
    def approve(self, incident_id, body):
        inc = self._load(incident_id)
        action_id, decision = body.get("action_id"), body.get("decision")
        actor, role = body.get("actor"), body.get("role")
        if not action_id or decision not in ("approve", "reject", "escalate") or not actor or not role:
            raise ValidationError("action_id, decision (approve|reject|escalate), actor and role are required")
        action = self._find_action(inc, action_id)
        s = self.settings()
        if role not in s["safety"]["approver_roles"]:
            raise Forbidden(f"role '{role}' cannot approve", f"approval needs one of {s['safety']['approver_roles']}")
        if inc["status"] != "AWAITING_APPROVAL":
            raise InvalidTransition(f"no approval pending: incident is {inc['status']}",
                                    "approvals are accepted only in AWAITING_APPROVAL")
        ev = inc["plan"]["evaluations"][action_id]
        if ev["decision"] == "refused":
            raise ControllerConflict("this action is refused by the safety chain and cannot be approved",
                                     "; ".join(v["reason"] for v in ev["blocking"]))
        rec = {"decision": decision, "actor": actor, "role": role, "at": self.clock.now(),
               "rationale": body.get("rationale", ""), "edits": body.get("edits")}
        if body.get("edits"):
            # An edited plan is stored as a correction (R15 checkpoint).
            if "to_value" in body["edits"] and action.get("changes"):
                ch = action["changes"][0]
                inc["corrections"].append({"actor": actor, "at": time.time(), "action": action_id,
                                           "before": ch["to_value"], "after": body["edits"]["to_value"]})
                ch["to_value"] = str(body["edits"]["to_value"])
                action["summary"] += f" [edited by {actor}: {ch['field']} -> {ch['to_value']}]"
        inc["approvals"][action_id] = rec
        action["approval"] = rec
        self._event(incident_id, "approval_recorded", actor, role, f"{decision} {action_id}: {rec['rationale']}", rec)
        if decision == "reject":
            transition(inc, "NEEDS_REVIEW", f"plan rejected by {actor}: {rec['rationale']}")
        elif decision == "escalate":
            transition(inc, "ESCALATED", f"{actor} took over")
            self._event(incident_id, "incident_escalated", actor, role, "human took ownership")
        else:
            scn = self._scenario_for(inc)
            inc["plan"]["evaluations"][action_id] = safety.evaluate(action, self._guard_ctx(scn, s))
        self.store.save_incident(inc)
        return inc

    def _find_action(self, inc, action_id):
        for a in (inc.get("plan") or {}).get("actions", []):
            if a["id"] == action_id:
                return a
        raise NotFound(f"action {action_id!r} not found in the current plan of {inc['id']}")

    def execute(self, incident_id, body):
        # 1) field presence and type
        for f in ("action_id", "actor", "idempotency_key"):
            if not body.get(f) or not isinstance(body.get(f), str):
                raise ValidationError(f"field '{f}' is required (string)")
        # 2) identifier resolution
        inc = self._load(incident_id)
        action = self._find_action(inc, body["action_id"])
        # 3) idempotency (before state checks, so a legit retry is never a 409)
        prior = self.store.get_idempotent(body["idempotency_key"])
        if prior:
            self._event(incident_id, "action_replayed", body["actor"], body.get("role", "?"),
                        f"duplicate submission of key {body['idempotency_key']} suppressed; original outcome returned",
                        {"original": prior})
            return {"replayed": True, "original_result": prior, "incident": inc}
        # 4) authorisation and approval
        role = body.get("role") or ("agent" if body["actor"] == "auto-agent" else "")
        if role not in HUMAN_ROLES | {"agent"}:
            raise Forbidden(f"role {role!r} cannot execute actions", "use sre/platform, or 'agent' for the auto-agent")
        scn = self._scenario_for(inc)
        s = self.settings()
        ev = safety.evaluate(action, self._guard_ctx(scn, s))
        inc["plan"]["evaluations"][action["id"]] = ev
        if ev["decision"] == "refused":
            self._refuse(inc, action, body, ev)
            raise ControllerConflict(f"{action['id']} refused by the safety chain",
                                     "; ".join(v["reason"] for v in ev["blocking"]))
        if ev["decision"] == "requires_approval":
            self._refuse(inc, action, body, ev)
            recency = [v for v in ev["blocking"] if v["guard"] == "human_recency"]
            if recency:
                raise RecentHumanChange(
                    f"{action['id']} targets a change made by a human too recently for an automatic action",
                    recency[0]["reason"] + f". Incident stays {inc['status']}; approve via POST /approvals "
                    "(role sre or platform) or review instead.")
            raise ApprovalRequired(f"{action['id']} requires approval that has not been granted",
                                   "approver role: sre or platform. Holds: " +
                                   "; ".join(f"[{v['guard']}] {v['reason']}" for v in ev["blocking"]) +
                                   f". Incident stays {inc['status']}.")
        # 5) state preconditions
        if inc["status"] not in ("AWAITING_APPROVAL", "PLANNING"):
            raise InvalidTransition(f"cannot execute in status {inc['status']}",
                                    f"current status is {inc['status']}; execution needs PLANNING or AWAITING_APPROVAL")
        result = self._execute_action(inc, action, actor=body["actor"], role=role, key=body["idempotency_key"])
        if inc["status"] == "EXECUTING":
            transition(inc, "VERIFYING", "action completed; waiting to observe the indicator recover")
            self._verify(inc, scn, s, actor="platform")
        self.store.save_incident(inc)
        return {"replayed": False, "result": result, "incident": inc}

    def _refuse(self, inc, action, body, ev):
        self._event(inc["id"], "action_refused", body.get("actor"), body.get("role", "?"),
                    f"{action['id']} {action['kind']} refused: " +
                    "; ".join(f"[{v['guard']}] {v['reason']}" for v in ev["blocking"]))
        self.store.save_incident(inc)

    def _execute_action(self, inc, action, actor, role, key):
        if action["kind"] == "escalate":
            transition(inc, "ESCALATED", f"{actor} escalated")
            self._event(inc["id"], "incident_escalated", actor, role, "escalate action executed")
            return {"escalated": True}
        if inc["status"] != "EXECUTING":
            transition(inc, "EXECUTING", f"{action['id']} approved/allowed")
        res = self.remediation.apply(action)
        rec = {"action_id": action["id"], "kind": action["kind"], "target": action["target"],
               "actor": actor, "role": role, "at": self.clock.now(), "idempotency_key": key,
               "before": res.get("before"), "after": res.get("after"), "note": res.get("note"),
               "evidence": [e["id"] for e in (inc.get("attribution") or {}).get("evidence", [])],
               "outcome": "applied" if res.get("applied") else "no_effect"}
        inc["executions"].append(rec)
        self.store.put_idempotent(key, inc["id"], action["id"], rec)
        self._event(inc["id"], "action_executed", actor, role,
                    f"{action['id']} {action['kind']} on {action['target']}: {res.get('before')} -> {res.get('after')}",
                    rec)
        return rec

    # ------------------------------------------------------------ R6 verify + close
    def verify(self, incident_id, body):
        inc = self._load(incident_id)
        if inc["status"] != "VERIFYING":
            raise InvalidTransition(f"cannot verify in status {inc['status']}",
                                    "verification follows an executed action (status VERIFYING)")
        scn = self._scenario_for(inc)
        self._verify(inc, scn, self.settings(), actor=body.get("actor", "operator"))
        self.store.save_incident(inc)
        return inc

    def _verify(self, inc, scn, s, actor):
        obj = self._objective(s)
        after = self.remediation.observe_after(inc)
        allowed = 1 - obj["objective"]
        recovered = after["monitored_service_up"] and after["error_rate"] <= allowed
        check = {"at": self.clock.now(), "error_rate_after": after["error_rate"], "allowed": allowed,
                 "burn_after": sli.burn_rate(after["error_rate"], obj["objective"]),
                 "monitored_service_up": after["monitored_service_up"], "label": after["label"],
                 "cause_removed": after.get("cause_removed"), "recovered": recovered}
        if recovered:
            inc["verification"] = check
            self._event(inc["id"], "recovery_verified", actor, "system",
                        f"indicator recovered: error {after['error_rate']:.3%} <= allowed {allowed:.3%} "
                        f"({after['label']}). Waiting for a human to close.")
            return
        inc["verification_failures"] += 1
        inc.setdefault("failed_verifications", []).append(check)
        reason = (f"recovery NOT observed: error {after['error_rate']:.2%} > {allowed:.3%}, "
                  f"monitored service up={after['monitored_service_up']}, cause removed={after.get('cause_removed')}")
        if inc["verification_failures"] >= s["safety"]["max_verification_failures"]:
            transition(inc, "ESCALATED", reason + " - no retry loop, handing to a human")
            inc["evidence_bundle"] = {
                "attribution": inc.get("attribution"), "executions": inc["executions"],
                "failed_verifications": inc["failed_verifications"], "indicator": inc["indicator"]["error_rate"]}
            self._event(inc["id"], "incident_escalated", actor, "system", reason, {"bundle": "attached to incident"})
        else:
            transition(inc, "PLANNING", reason)
            self._event(inc["id"], "plan_proposed", actor, "system", "returned to planning after failed verification")

    def close(self, incident_id, body):
        inc = self._load(incident_id)
        actor, role = body.get("actor"), body.get("role")
        if not actor or not role:
            raise ValidationError("actor and role are required: closing is a human act")
        s = self.settings()
        if role not in s["safety"]["closer_roles"]:
            raise Forbidden(f"role {role!r} cannot close incidents", f"needs one of {s['safety']['closer_roles']}")
        if not inc.get("verification"):
            self._event(incident_id, "closure_refused", actor, role,
                        f"closure refused: no recorded verification (status {inc['status']})")
            raise VerificationRequired("a verified recovery must be recorded before closure",
                                       f"incident is {inc['status']}; a successful action is not a recovery")
        if inc["status"] != "VERIFYING":
            raise InvalidTransition(f"cannot close from {inc['status']}", "closure is only from VERIFYING")
        transition(inc, "RESOLVED", f"closed by {actor}")
        inc["closure"] = {"actor": actor, "role": role, "at": time.time(), "note": body.get("note", ""),
                          "recovery": inc["verification"],
                          "error_budget_consumed_fraction": inc["budget"]["consumed_fraction"],
                          "error_budget_consumed_requests": inc["budget"]["consumed_failed_requests"]}
        self._event(incident_id, "incident_resolved", actor, role,
                    f"closed; budget consumed {inc['budget']['consumed_fraction']:.2%} "
                    f"({inc['budget']['consumed_failed_requests']} failed requests)")
        self.store.save_incident(inc)
        return inc

    def reopen(self, incident_id, body):
        inc = self._load(incident_id)
        if not body.get("actor") or not body.get("reason"):
            raise ValidationError("actor and reason are required to reopen")
        if inc["status"] != "RESOLVED":
            raise InvalidTransition(f"only RESOLVED incidents can be reopened (is {inc['status']})")
        inc["reopens"].append({"actor": body["actor"], "reason": body["reason"], "at": time.time(),
                               "previous_closure": inc["closure"], "previous_verification": inc["verification"]})
        inc["verification"] = None
        transition(inc, "ATTRIBUTING", f"reopened: {body['reason']}")
        self._event(incident_id, "incident_reopened", body["actor"], body.get("role", "operator"), body["reason"])
        self.store.save_incident(inc)
        return inc

    def resume(self, incident_id, body):
        inc = self._load(incident_id)
        if not body.get("actor"):
            raise ValidationError("actor is required")
        if inc["status"] != "ESCALATED":
            raise InvalidTransition(f"resume is for ESCALATED incidents (is {inc['status']})")
        scn = self._scenario_for(inc)
        inc["verification_failures"] = 0
        self._plan_and_route(inc, scn, self.settings(), actor=body["actor"])
        self.store.save_incident(inc)
        return inc

    # ------------------------------------------------------------ recompute (R1 config change)
    def recompute_all(self, actor):
        done = []
        s = self.settings()
        for inc in self.store.list_incidents():
            scn = self._scenario_for(inc)
            ind, ladder, budget, mp = self.observe(scn, s)
            inc.update(indicator=ind, ladder=ladder, budget=budget, metric_path=mp)
            self._event(inc["id"], "indicator_computed", actor, "operator",
                        f"recomputed from stored telemetry with objective {ladder['objective']}: "
                        f"burn {ladder['single_window_burn']:.1f}x, tiers fired {ladder['fired_tiers']}")
            if inc.get("attribution") and inc["status"] != "RESOLVED":
                sev, why = blast.severity(ind, ladder, inc["attribution"], inc.get("blast_radius") or {})
                if sev != inc.get("severity"):
                    self._event(inc["id"], "severity_changed", actor, "operator",
                                f"{inc.get('severity')} -> {sev} after recompute: {why}")
                    inc.update(severity=sev, severity_reason=why)
                    inc["summary"] = self._summary(inc)
            self.store.save_incident(inc)
            done.append(inc["id"])
        return done

    def history(self, entity_id):
        return self.store.events_for(entity_id)

    def revisions(self, scenario_id):
        raw = self.store.get_fixture(scenario_id)
        if raw is None:
            scn, _, _ = self.telemetry.load_scenario(scenario_id)
        else:
            scn = self.telemetry.parse_scenario(scenario_id, raw["json"], raw["source"])
        return scn["revisions"]

    def services(self):
        raw_any = None
        for inc in self.store.list_incidents():
            raw_any = inc["scenario"]
            break
        if raw_any is None:
            return {"note": "run a scenario first to load the service directory"}
        scn = self._scenario_for({"scenario": raw_any})
        return scn["context"]["services"]
