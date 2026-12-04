"""PERSON 4 — Section 9 lifecycle as a State machine. Any transition not
listed here is impossible and raises InvalidTransition."""
from .errors import InvalidTransition

TRANSITIONS = {
    "DETECTED": {"ATTRIBUTING"},
    "ATTRIBUTING": {"ATTRIBUTED", "NEEDS_REVIEW"},
    "ATTRIBUTED": {"PLANNING"},
    "NEEDS_REVIEW": {"ATTRIBUTING"},
    "PLANNING": {"AWAITING_APPROVAL", "EXECUTING", "ESCALATED"},
    "AWAITING_APPROVAL": {"EXECUTING", "NEEDS_REVIEW", "ESCALATED"},
    "EXECUTING": {"VERIFYING", "ESCALATED"},
    "VERIFYING": {"RESOLVED", "PLANNING", "ESCALATED"},
    "RESOLVED": {"ATTRIBUTING"},          # reopen
    "ESCALATED": {"PLANNING"},            # a human resumes
}


def transition(incident, to_status, reason):
    current = incident["status"]
    if to_status not in TRANSITIONS.get(current, set()):
        allowed = sorted(TRANSITIONS.get(current, set()))
        raise InvalidTransition(
            f"cannot move from {current} to {to_status}",
            f"current status is {current}; allowed next: {', '.join(allowed) or 'none'}. State unchanged.")
    incident.setdefault("status_history", []).append(
        {"from": current, "to": to_status, "reason": reason})
    incident["status"] = to_status
    return incident
