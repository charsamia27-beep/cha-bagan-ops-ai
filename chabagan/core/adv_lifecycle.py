"""State pattern for Part II incidents (Section 9 / Section 19 "invalid transitions impossible").

The status of an advanced incident changes ONLY through `transition()`, which checks this table and
emits a status_changed domain event (event sourcing: the status can be rebuilt from the events).
"""
from .errors import InvalidTransition

ACTIVE = ("AWAITING_APPROVAL", "NEEDS_REVIEW", "VERIFYING", "HOLDING", "REMEDIATION_FAILED", "ESCALATED",
          "HUMAN_CONTROL", "OBSERVE_ONLY")

TRANSITIONS = {
    "RUNNING": {"AWAITING_APPROVAL", "NEEDS_REVIEW", "OBSERVE_ONLY", "HUMAN_CONTROL", "ESCALATED", "CLOSED_NO_ACTION",
                "HOLDING"},
    "AWAITING_APPROVAL": {"VERIFYING", "RESOLVED", "HOLDING", "REMEDIATION_FAILED", "ESCALATED", "OBSERVE_ONLY",
                          "HUMAN_CONTROL", "NEEDS_REVIEW", "CLOSED"},
    "NEEDS_REVIEW": {"AWAITING_APPROVAL", "VERIFYING", "RESOLVED", "HOLDING", "REMEDIATION_FAILED", "ESCALATED",
                     "OBSERVE_ONLY", "HUMAN_CONTROL", "CLOSED"},
    "VERIFYING": {"RESOLVED", "HOLDING", "REMEDIATION_FAILED", "ESCALATED", "OBSERVE_ONLY", "HUMAN_CONTROL"},
    "HOLDING": {"RESOLVED", "ESCALATED", "OBSERVE_ONLY", "HUMAN_CONTROL", "REMEDIATION_FAILED"},
    "REMEDIATION_FAILED": {"AWAITING_APPROVAL", "VERIFYING", "RESOLVED", "HOLDING", "ESCALATED", "OBSERVE_ONLY",
                           "HUMAN_CONTROL", "NEEDS_REVIEW", "CLOSED"},
    "ESCALATED": {"VERIFYING", "RESOLVED", "HOLDING", "REMEDIATION_FAILED", "OBSERVE_ONLY", "HUMAN_CONTROL",
                  "NEEDS_REVIEW", "CLOSED"},
    "HUMAN_CONTROL": {"VERIFYING", "RESOLVED", "HOLDING", "REMEDIATION_FAILED", "ESCALATED", "OBSERVE_ONLY", "CLOSED"},
    "OBSERVE_ONLY": set(ACTIVE) | {"RESOLVED", "CLOSED"},
    "RESOLVED": {"CLOSED"},
    "CLOSED_NO_ACTION": {"CLOSED"},
    "CLOSED": set(),
}


def can(frm, to):
    return frm == to or to in TRANSITIONS.get(frm, set())


def check(frm, to):
    if not can(frm, to):
        raise InvalidTransition(f"{frm} -> {to} is not a valid transition",
                                f"allowed from {frm}: {sorted(TRANSITIONS.get(frm, set())) or 'none (terminal)'}")


def executable(status):
    """May a remediation step run in this status?"""
    return status in ("AWAITING_APPROVAL", "NEEDS_REVIEW", "REMEDIATION_FAILED", "ESCALATED", "HUMAN_CONTROL",
                      "HOLDING", "VERIFYING")
