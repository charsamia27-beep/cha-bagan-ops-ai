"""PERSON 3 — R4 safety chain (Chain of Responsibility).

Order (Section 19): human-recency -> emergency -> self-heal ownership ->
sync window -> idempotency -> blast radius -> autonomy level -> approval.
Each guard names itself in every verdict. Adding a guard = append a class.
The model can never override this: it is plain code.
"""
import re
from .timeutil import human_age, to_bst

PASS, APPROVAL, REFUSE = "pass", "approval", "refuse"
AUTONOMY = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}


def is_bot(author, settings):
    a = (author or "").lower()
    return any(p in a for p in settings["safety"]["bot_author_patterns"])


class Guard:
    name = "guard"

    def check(self, action, ctx):
        raise NotImplementedError

    def v(self, verdict, reason):
        return {"guard": self.name, "verdict": verdict, "reason": reason}


class HumanRecencyGuard(Guard):
    name = "human_recency"

    def check(self, action, ctx):
        rev = action.get("target_revision")
        if not rev or action["kind"] not in ("roll_back",):
            return self.v(PASS, "action does not discard a recorded change")
        age = ctx["now"] - rev["committed_at"]
        limit = ctx["settings"]["safety"]["human_recency_minutes"] * 60
        if not is_bot(rev.get("author"), ctx["settings"]) and age < limit:
            return self.v(APPROVAL, f"{rev.get('author')} changed this {human_age(age)} ago "
                                    f"(at {to_bst(rev['committed_at'])}); a human change younger than "
                                    f"{limit // 60} min is never auto-reverted")
        return self.v(PASS, f"change is {human_age(age)} old or made by automation ({rev.get('author')})")


class EmergencyGuard(Guard):
    name = "emergency_pattern"

    def check(self, action, ctx):
        rev = action.get("target_revision")
        if not rev or action["kind"] != "roll_back":
            return self.v(PASS, "no change targeted")
        pattern = ctx["emergency_pattern"]
        if rev.get("is_emergency") or re.search(pattern, rev.get("message") or ""):
            return self.v(APPROVAL, f"commit message matches declared emergency pattern {pattern!r}: "
                                    f"\"{rev.get('message')}\" - deliberate, human-owned")
        return self.v(PASS, f"message does not match {pattern!r}")


class SelfHealGuard(Guard):
    name = "self_heal_ownership"

    def check(self, action, ctx):
        if action["kind"] in ("escalate",) or action.get("applied_via") == "git":
            return self.v(PASS, "not an out-of-band cluster change")
        for c in ctx["controllers"]:
            if c["self_heal"] and _controller_owns(c, action):
                return self.v(REFUSE, f"controller '{c['name']}' ({c['kind']}) has self-heal enabled on "
                                      f"{c.get('repository') or 'this path'}; it would revert our out-of-band change "
                                      f"(~{c.get('revert_seconds', 30)} s) and the error rate would flap. "
                                      f"Fix must go through Git instead - escalating")
        return self.v(PASS, "no self-healing controller owns the target")


class SyncWindowGuard(Guard):
    name = "sync_window"

    def check(self, action, ctx):
        for w in ctx.get("sync_windows", []):
            if w.get("kind") == "deny" and w.get("start", 0) <= ctx["now"] <= w.get("end", 0):
                return self.v(APPROVAL, f"inside deny sync window {w.get('name', '')}")
        return self.v(PASS, "no active deny sync window")


class IdempotencyGuard(Guard):
    name = "idempotency"

    def check(self, action, ctx):
        if action["idempotency_class"] != "idempotent":
            return self.v(APPROVAL, f"action is {action['idempotency_class']}; replaying it would change the world twice")
        if not action["reversible"]:
            return self.v(APPROVAL, "action is not reversible")
        return self.v(PASS, "idempotent and reversible")


class BlastRadiusGuard(Guard):
    name = "blast_radius"

    def check(self, action, ctx):
        if action["blast_radius"] not in ("single object", "single route", "single replica", "none"):
            return self.v(APPROVAL, f"blast radius '{action['blast_radius']}' is wider than one object")
        return self.v(PASS, f"blast radius: {action['blast_radius']}")


class AutonomyGuard(Guard):
    name = "autonomy_level"

    def check(self, action, ctx):
        level = ctx["autonomy"]
        if ctx.get("kill_switch"):
            return self.v(APPROVAL, "kill switch is ON: agent limited to L0 (observe only)")
        if AUTONOMY.get(level, 0) < 3:
            return self.v(APPROVAL, f"autonomy level {level} does not allow acting without a human")
        return self.v(PASS, f"autonomy level {level} allows allowlisted, reversible actions")


class ApprovalGuard(Guard):
    name = "approval"

    def check(self, action, ctx):
        appr = action.get("approval")
        if appr and appr.get("decision") == "approve":
            return self.v(PASS, f"approved by {appr['actor']} ({appr['role']}) at {to_bst(appr['at'])}")
        return self.v(PASS, "no approval on record (only needed if an earlier guard asked)")


CHAIN = [HumanRecencyGuard(), EmergencyGuard(), SelfHealGuard(), SyncWindowGuard(),
         IdempotencyGuard(), BlastRadiusGuard(), AutonomyGuard(), ApprovalGuard()]


def _controller_owns(controller, action):
    rev = action.get("target_revision") or {}
    repo = rev.get("repository")
    target = action.get("target", "")
    objs = [o.lower() for o in controller.get("objects", [])]
    if objs and target.lower() in objs:
        return True
    paths = [p.strip("/") for p in controller.get("paths", []) if p]
    full = "/".join(x.strip("/") for x in (repo or "", rev.get("path") or "") if x)
    for p in paths:
        # controller path may be "infra/mesh" while the revision says repo "infra/mesh" + path "destinationrules/x.yaml"
        if full.startswith(p) or (repo and (repo.strip("/") == p or repo.strip("/").startswith(p + "/"))) \
                or (rev.get("path") and rev["path"].startswith(p)):
            return True
    if controller.get("repository") and repo and controller["repository"] == repo:
        return True
    # No ownership detail at all: a self-healing GitOps controller on the mesh repo owns mesh objects.
    if not objs and not paths and not controller.get("repository"):
        return target.split("/")[0] in ("DestinationRule", "VirtualService", "EnvoyFilter", "Rollout")
    return False


def evaluate(action, ctx):
    verdicts = [g.check(action, ctx) for g in CHAIN]
    refused = [v for v in verdicts if v["verdict"] == REFUSE]
    needs = [v for v in verdicts if v["verdict"] == APPROVAL]
    approved = (action.get("approval") or {}).get("decision") == "approve"
    if refused:
        decision = "refused"
    elif needs and not approved:
        decision = "requires_approval"
    else:
        decision = "allowed"
    # Approval can lift human/emergency/idempotency holds, but kill switch stays L0.
    if decision == "allowed" and ctx.get("kill_switch") and not approved:
        decision = "requires_approval"
    return {"decision": decision, "verdicts": verdicts,
            "blocking": [v for v in refused + needs] if decision != "allowed" else []}
