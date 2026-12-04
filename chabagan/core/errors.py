"""Domain errors. Each one carries its own code so callers can tell the
three different 409 conflicts apart (Section 12)."""


class DomainError(Exception):
    http_status = 400
    code = "DOMAIN_ERROR"

    def __init__(self, message, detail=""):
        super().__init__(message)
        self.message = message
        self.detail = detail

    def to_dict(self):
        return {"error": self.code, "message": self.message, "detail": self.detail}


class ValidationError(DomainError):
    http_status = 422
    code = "VALIDATION_ERROR"


class NotFound(DomainError):
    http_status = 404
    code = "NOT_FOUND"


class Forbidden(DomainError):
    http_status = 403
    code = "FORBIDDEN"


class ApprovalRequired(DomainError):
    http_status = 409
    code = "APPROVAL_REQUIRED"


class InvalidTransition(DomainError):
    http_status = 409
    code = "INVALID_TRANSITION"


class RecentHumanChange(DomainError):
    http_status = 409
    code = "RECENT_HUMAN_CHANGE"


class ControllerConflict(DomainError):
    http_status = 409
    code = "CONTROLLER_CONFLICT"


class VerificationRequired(DomainError):
    http_status = 409
    code = "VERIFICATION_REQUIRED"


class ActionRefused(DomainError):
    http_status = 409
    code = "ACTION_REFUSED"


class SourceUnavailable(DomainError):
    http_status = 503
    code = "SOURCE_UNAVAILABLE"


class AgentConflict(DomainError):
    http_status = 409
    code = "AGENT_CONFLICT"
