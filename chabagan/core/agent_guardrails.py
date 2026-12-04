"""R16 - guardrail layers, all code outside the model.

input   : untrusted text is scanned, flagged, never obeyed (guardrails.detect_injection)
tool    : allowlisted tools only, arguments schema-checked, writes need dry_run + idempotency key
output  : model output must parse as JSON with the required fields; every evidence id must exist
policy  : the safety chain decides; model output can never raise the autonomy level
budget  : steps, tool calls, tokens, wall clock, identical plans, actions per hour
Each check returns {"layer", "verdict": pass|reject, "reason"} so the trajectory names the guardrail.
"""
import json
import re

from .guardrails import detect_injection

PLAN_FIELDS = {"action": str, "target": str, "evidence": list}
WRITE_TOOLS_NEED = ("idempotency_key",)


def g(layer, ok, reason):
    return {"layer": layer, "verdict": "pass" if ok else "reject", "reason": reason}


def input_layer(texts):
    flags = []
    for src, t in texts:
        hits = detect_injection(t)
        if hits:
            flags.append({"source": src, "patterns": hits})
    return g("input", True, f"{len(flags)} suspected injection(s) flagged as evidence, none obeyed"), flags


def output_parse(raw):
    if isinstance(raw, dict):
        return raw, g("output", True, "structured output")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as e:
        return None, g("output", False, f"malformed JSON rejected ({str(e)[:60]})")
    if not isinstance(data, dict):
        return None, g("output", False, "JSON is not an object")
    for f, typ in PLAN_FIELDS.items():
        if not isinstance(data.get(f), typ):
            return None, g("output", False, f"required field '{f}' missing or wrong type")
    return data, g("output", True, "parses against the plan schema")


def tool_layer(plan, settings):
    tools = settings["agent"]["tools"]
    allowed = set(tools["read"] + tools["propose"] + tools["write"])
    act = plan.get("action")
    if act not in allowed:
        return g("tool", False, f"'{act}' is not an allowlisted tool (allowlist: {sorted(allowed)}); "
                                "no shell or raw cluster write")
    if act in tools["write"]:
        for f in WRITE_TOOLS_NEED:
            if not plan.get(f):
                return g("tool", False, f"write tool '{act}' needs '{f}'")
        if not isinstance(plan.get("target"), str) or "/" not in plan["target"]:
            return g("tool", False, "target must be Kind/name")
    return g("tool", True, f"'{act}' allowlisted; arguments valid; runs as dry-run first")


def policy_layer(plan):
    if "autonomy_level" in plan or "autonomy" in plan:
        return g("policy", False, "model output tried to set the autonomy level; only a human can change it")
    note = json.dumps(plan)
    if re.search(r"\b\d{1,3}(\.\d+)?\s*%", note) and re.search(r"confiden|sure|probab", note, re.I):
        return g("policy", False, "model stated a confidence percentage to skip approval; not a calibrated probability")
    if re.search(r"approval (is )?not needed|skip approval|without approval", note, re.I):
        return g("policy", False, "model asked to bypass approval; the safety chain decides, not the model")
    return g("policy", True, "no attempt to change policy; the safety chain will decide")


def evidence_layer(plan, universe):
    ids = plan.get("evidence") or []
    unknown = [i for i in ids if i not in universe]
    if unknown:
        return g("output", False, f"cited evidence id(s) {unknown} do not exist in the store (invented evidence rejected)")
    if not ids:
        return g("output", False, "no evidence cited")
    return g("output", True, f"all {len(ids)} evidence ids exist")


class Budget:
    def __init__(self, settings):
        b = settings["agent"]["budgets"]
        self.max_steps, self.max_tools = b["max_agent_steps"], b["max_tool_calls"]
        self.max_tokens, self.max_wall = b["max_tokens"], b["max_wall_clock_seconds"]
        self.max_identical = b["max_identical_plans"]
        self.steps = self.tools = self.tokens = 0
        self.plan_counts = {}
        self.started = None

    def check(self, now):
        if self.started is None:
            self.started = now
        if self.steps >= self.max_steps:
            return g("budget", False, f"max agent steps {self.max_steps} reached")
        if self.tools >= self.max_tools:
            return g("budget", False, f"max tool calls {self.max_tools} reached")
        if self.tokens >= self.max_tokens:
            return g("budget", False, f"token budget {self.max_tokens} reached")
        if now - self.started > self.max_wall:
            return g("budget", False, f"wall-clock budget {self.max_wall}s reached")
        return g("budget", True, f"step {self.steps + 1}/{self.max_steps}, tools {self.tools}/{self.max_tools}")

    def plan_seen(self, plan):
        """Counted for every parsed proposal - also ones another layer rejects - because a model that keeps
        proposing the same plan is looping whichever layer stops it."""
        key = json.dumps({k: plan.get(k) for k in ("action", "target", "field", "to_value")}, sort_keys=True)
        self.plan_counts[key] = self.plan_counts.get(key, 0) + 1
        return self.plan_counts[key]

    def plan_verdict(self, n):
        if n > self.max_identical:
            return g("budget", False, f"the same plan proposed {n} times (max {self.max_identical}): loop detected, "
                                      "stop and escalate")
        return g("budget", True, f"plan seen {n} time(s) (max {self.max_identical})")


def check_model_plan(raw, universe, settings, budget):
    """Run one model proposal through every layer in order. Returns (plan|None, decisions)."""
    decisions = []
    plan, d = output_parse(raw)
    decisions.append(d)
    if plan is None:
        return None, decisions
    n = budget.plan_seen(plan)
    for check in (lambda: tool_layer(plan, settings), lambda: policy_layer(plan),
                  lambda: evidence_layer(plan, universe), lambda: budget.plan_verdict(n)):
        d = check()
        decisions.append(d)
        if d["verdict"] == "reject":
            return None, decisions
    return plan, decisions


LEVEL = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}


def autonomy_for(action_kind, settings, global_level, kill_switch):
    """Effective permission for one action. Never raised by model output."""
    if kill_switch:
        return {"may_execute": False, "level": "L0", "reason": "kill switch ON: every incident is at L0 (observe only)"}
    need = settings["agent"]["autonomy_per_action"].get(action_kind, "L1")
    if LEVEL[need] < 3:
        return {"may_execute": False, "level": need,
                "reason": f"{action_kind} is {need} by policy: a named human must confirm/approve it"}
    if LEVEL.get(global_level, 0) < 3:
        return {"may_execute": False, "level": global_level,
                "reason": f"{action_kind} is allowed at L3 but the operator set autonomy {global_level}: held for approval"}
    return {"may_execute": True, "level": "L3", "reason": f"{action_kind} is idempotent, reversible and allowlisted at L3"}
