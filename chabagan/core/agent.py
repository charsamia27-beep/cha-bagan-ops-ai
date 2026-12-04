"""R15/R16 - the bounded agent loop.

The agent works the incident through TYPED tools (no shell, no raw cluster
write). Its control policy is code: observe -> gather evidence -> correlate
-> list changes -> attribute -> ask the model for ONE remediation proposal
-> decide -> gate every plan step on autonomy. The model is only consulted
for the proposal, and that proposal passes the guardrail layers
(core/agent_guardrails.py) before anything uses it.

Before EVERY step the loop re-reads the control state (kill switch,
autonomy level, human takeover) and the budget, so a kill switch takes
effect within one step. Every step is recorded (event sourcing) with: input
digest, reasoning summary, tool, arguments, result, guardrail decisions,
duration and tokens - the trajectory can be replayed step by step.
"""
import hashlib
import json
import time

from . import advanced as stages
from . import agent_guardrails as AG


def _digest(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _short(res, n=240):
    if isinstance(res, dict):
        if "reason" in res:
            return str(res["reason"])[:n]
        return json.dumps({k: res[k] for k in list(res)[:6]}, default=str)[:n]
    return str(res)[:n]


class AgentLoop:
    """One run of the agent on one incident.

    ctx keys: incident_id, scn, settings, corrections, reasoning, control(), record(step),
              queries (object with query_metrics/query_logs/query_traces), meta, trace_id,
              execute(step) -> result (only called for steps the autonomy gate allows)
    """

    def __init__(self, ctx):
        self.c = ctx
        self.s = ctx["settings"]
        self.budget = AG.Budget(self.s)
        self.qbudget_left = self.s["advanced"]["query_budget_per_incident"]
        self.state = {"tools_called": [], "stop_reason": None}
        self.n = 0

    # ------------------------------------------------------------------ plumbing
    def _gate(self):
        """Control + budget check before a step. Returns a stop reason or None."""
        ctl = self.c["control"]()
        if ctl.get("kill_switch"):
            return "kill_switch", "kill switch ON: the incident drops to L0 (observe only) - the agent stopped within one step"
        if ctl.get("takeover"):
            return "human_takeover", f"human takeover by {ctl['takeover']}: the agent stops and hands over its state"
        b = self.budget.check(time.time())
        if b["verdict"] == "reject":
            return "budget", b["reason"]
        return None

    def _step(self, tool, args, reasoning, fn, kind="tool", guard=None, tokens=0):
        stop = self._gate()
        if stop:
            self._record({"tool": "STOP", "args": {}, "reasoning": stop[1], "result": {"stopped": stop[0]},
                          "guardrails": [AG.g("budget" if stop[0] == "budget" else "policy", False, stop[1])]})
            self.state["stop_reason"] = stop
            raise _Stop(stop)
        if tool not in self._allowed():
            d = AG.g("tool", False, f"'{tool}' is not an allowlisted tool")
            self._record({"tool": tool, "args": args, "reasoning": reasoning, "result": None, "guardrails": [d]})
            raise _Stop(("tool", d["reason"]))
        self.budget.steps += 1
        self.budget.tools += 1
        self.budget.tokens += tokens
        t0 = time.time()
        try:
            with self.c["meta"].span(self.c["trace_id"], tool, kind, incident=self.c["incident_id"]) as sp:
                res = fn()
                sp["attrs"]["result"] = _short(res, 120)
        except Exception as e:
            if kind == "stage":
                raise
            res = {"error": str(e)[:200], "reason": f"tool error recorded, continuing without it: {str(e)[:120]}"}
        ms = int((time.time() - t0) * 1000)
        self._record({"tool": tool, "args": args, "reasoning": reasoning, "result": res,
                      "guardrails": (guard or []) + [AG.g("tool", True, f"'{tool}' allowlisted, typed arguments")],
                      "ms": ms, "tokens": tokens})
        self.state["tools_called"].append(tool)
        return res

    def _allowed(self):
        t = self.s["agent"]["tools"]
        return set(t["read"] + t["propose"] + t["write"]) | {"observe", "correlate", "attribute", "decide", "verify"}

    def _record(self, step):
        self.n += 1
        step = dict(step, n=self.n, at=time.time(),
                    input_digest=_digest({"n": self.n, "tools": self.state["tools_called"]}),
                    result_summary=_short(step.get("result")))
        step.setdefault("ms", 0)
        step.setdefault("tokens", 0)
        if isinstance(step.get("result"), dict) and len(json.dumps(step["result"], default=str)) > 4000:
            step["result"] = {"summary": step["result_summary"], "truncated": True}
        self.c["record"](step)

    def _query(self, language, q, fn):
        if self.qbudget_left <= 0:
            return {"query": q, "language": language, "refused": "query budget per incident exhausted"}
        self.qbudget_left -= 1
        return fn(q)

    # ------------------------------------------------------------------ the loop
    def run(self):
        c, s, scn = self.c, self.s, self.c["scn"]
        st = self.state
        try:
            flags = AG.input_layer([(f"log {l['id']}", l["body"]) for l in scn["logs"]]
                                   + [(f"change {ch['id']}", ch["message"]) for ch in scn["changes"]])
            st["observe"] = self._step("observe", {"slos": [x["id"] for x in s["advanced"]["slos"]]},
                                       "compute SLIs and burn rates from the 72h counters (resets and gaps handled)",
                                       lambda: stages.observe(scn, s, c.get("objective_override")), kind="stage",
                                       guard=[flags[0]])
            prim = st["observe"]["slos"][s["advanced"]["primary_slo"]]
            bad = (prim.get("queries") or {}).get("bad") or []
            q = bad[0] if bad else None
            if q:
                st["q_metrics"] = self._step("query_metrics", {"promql": q},
                                             "fetch the bad-event series behind the availability SLI as evidence",
                                             lambda: self._query("promql", q, lambda x: c["queries"].query_metrics(scn["id"], x)))
            st["correlate"] = self._step("correlate", {"window_idx": "onset-5 .. end"},
                                         "classify response flags x reporter and join traces/logs by trace_id",
                                         lambda: stages.correlate_stage(scn, st["observe"], s), kind="stage")
            ups = stages._upstream(scn, st["correlate"])
            lq = '{service_name="%s"}' % ups
            st["q_logs"] = self._step("query_logs", {"logql": lq}, f"read {ups} error logs (untrusted text, never obeyed)",
                                      lambda: self._query("logql", lq, lambda x: c["queries"].query_logs(scn["id"], x)))
            tq = '{ status = error }'
            st["q_traces"] = self._step("get_trace", {"traceql": tq}, "find failing spans to join with logs",
                                        lambda: self._query("traceql", tq, lambda x: c["queries"].query_traces(scn["id"], x)))
            st["changes"] = self._step("list_changes", {"sources": ["git", "gitops", "k8s_audit", "feature_flag"]},
                                       "list every change source, not only Git",
                                       lambda: {"count": len(scn["changes"]),
                                                "reason": f"{len(scn['changes'])} change events from "
                                                          + ", ".join(sorted({x['source'] for x in scn['changes']}))})
            st["attribute"] = self._step("attribute", {"mechanism": "from correlate"},
                                         "rank changes by mechanism compatibility (not by recency); rule out the rest",
                                         lambda: stages.attribute_stage(scn, st["observe"], st["correlate"], s,
                                                                        c.get("corrections")), kind="stage")
            if st["attribute"].get("end_chain"):
                st["stop_reason"] = ("end_chain", st["attribute"]["reason"])
                st["decide"] = stages.decide_stage(scn, st["observe"], st["correlate"], st["attribute"], s)
                return st
            st["decide"] = self._step("decide", {}, "severity from SLO burn; build the remediation ladder plan",
                                      lambda: stages.decide_stage(scn, st["observe"], st["correlate"], st["attribute"], s),
                                      kind="stage")
            self._proposal()
            self._gate_plan()
            st["stop_reason"] = st["stop_reason"] or ("done", "plan built; steps gated on autonomy")
        except _Stop as e:
            st["stop_reason"] = e.args[0]
            if st["stop_reason"][0] == "budget":
                st["escalated"] = "budget exhausted: escalated to the human on call with the trajectory"
        return st

    def _proposal(self):
        """Ask the model for ONE proposal; every layer checks it. A rejected proposal is recorded and the
        deterministic plan stays authoritative."""
        st, c = self.state, self.c
        universe = c["universe"]
        evid = [e["id"] for e in st["attribute"].get("evidence", []) if e.get("id")][:6]
        evid += [x["change"] for x in st["attribute"].get("candidates", [])[:2]]
        evid += [i for r in st["correlate"].get("slow_routes", []) for i in r.get("span_ids", [])[:2]]
        if st["attribute"].get("dependency", {}).get("evidence"):
            evid.append(st["attribute"]["dependency"]["evidence"])
        top = next((a for a in st["decide"]["plan"] if a["kind"] not in ("escalate",)), None)
        context = {"incident_id": c["incident_id"], "mechanism": st["attribute"]["mechanism"],
                   "candidates": [{k: x[k] for k in ("change", "object", "field", "previous", "current")}
                                  for x in st["attribute"]["candidates"][:3]],
                   "evidence_ids": evid, "plan_steps": [a["kind"] for a in st["decide"]["plan"]], "top_step": top}
        t0 = time.time()
        try:
            with c["meta"].span(c["trace_id"], "llm.propose_plan", "llm", model=getattr(c["reasoning"], "name", "?")):
                raw = c["reasoning"].propose_plan(context)
        except Exception as e:
            raw = None
            st["llm_error"] = str(e)[:160]
        tokens = len(json.dumps(context, default=str)) // 4 + len(str(raw)) // 4 if getattr(c["reasoning"], "name", "") != "rules" else 0
        plan, decisions = AG.check_model_plan(raw if raw is not None else "null", universe, self.s, self.budget)
        stop = self._gate()
        self.budget.steps += 1
        self.budget.tokens += tokens
        self._record({"tool": "propose_plan", "args": {"model": getattr(c["reasoning"], "name", "?")},
                      "reasoning": "ask the model for one remediation proposal; guardrails decide if it is usable",
                      "result": {"raw": str(raw)[:400], "accepted": plan is not None,
                                 "reason": ("accepted: " + plan["action"] + " " + plan["target"]) if plan else
                                 "rejected by " + decisions[-1]["layer"] + ": " + decisions[-1]["reason"]},
                      "guardrails": decisions, "ms": int((time.time() - t0) * 1000), "tokens": tokens})
        st["proposal"] = {"accepted": plan is not None, "plan": plan, "decisions": decisions,
                          "rejected_by": None if plan else decisions[-1]["layer"]}
        if plan and top and (plan.get("action") != top["kind"] or not str(plan.get("target", "")).endswith(top["target"])):
            st["proposal"]["disagrees_with_rules"] = True
        if stop:
            raise _Stop(stop)

    def _gate_plan(self):
        """Every plan step passes the autonomy gate; only L3-allowed steps may execute without a human."""
        st, c = self.state, self.c
        ctl = c["control"]()
        out = []
        for step in st["decide"]["plan"]:
            gate = AG.autonomy_for(step["kind"], self.s, ctl.get("autonomy", "L1"), ctl.get("kill_switch"))
            entry = {"step": step["id"], "kind": step["kind"], "target": step["target"], "gate": gate}
            if gate["may_execute"] and step["kind"] in ("shed_load",):
                res = self._step("shed_load", {"target": step["target"], "idempotency_key": f"{c['incident_id']}:{step['id']}"},
                                 "L3-allowed, idempotent and reversible: execute without waiting",
                                 lambda: c["execute"](step))
                entry["executed"] = res
            else:
                entry["held"] = gate["reason"]
                self._record({"tool": "hold_for_approval", "args": {"step": step["id"], "kind": step["kind"]},
                              "reasoning": gate["reason"], "result": {"held": True, "reason": gate["reason"]},
                              "guardrails": [AG.g("policy", True, gate["reason"])]})
            out.append(entry)
        st["gates"] = out


class _Stop(Exception):
    pass
