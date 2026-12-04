"""Ports (hexagonal architecture). The core owns these interfaces; adapters
in chabagan/adapters implement them. The core never imports an adapter."""

from abc import ABC, abstractmethod


class TelemetryPort(ABC):
    """Driven port: MetricsQuery + LogQuery + TraceQuery + ChangeEvent for Part I.
    Returns a normalised scenario dict (see adapters/fixture_telemetry.py)."""

    @abstractmethod
    def list_scenarios(self):
        ...

    @abstractmethod
    def load_scenario(self, scenario_id):
        """-> (scenario_dict, raw_json_text, source_path)"""

    @abstractmethod
    def parse_scenario(self, scenario_id, raw_json_text, source):
        """Re-parse stored telemetry (no re-ingest) -> scenario_dict"""


class AuditStorePort(ABC):
    @abstractmethod
    def save_fixture(self, scenario_id, source, raw_json): ...

    @abstractmethod
    def get_fixture(self, scenario_id): ...

    @abstractmethod
    def next_incident_id(self): ...

    @abstractmethod
    def save_incident(self, incident): ...

    @abstractmethod
    def get_incident(self, incident_id): ...

    @abstractmethod
    def list_incidents(self): ...

    @abstractmethod
    def append_event(self, event): ...

    @abstractmethod
    def events_for(self, entity_id): ...

    @abstractmethod
    def get_idempotent(self, key): ...

    @abstractmethod
    def put_idempotent(self, key, incident_id, action_id, result): ...

    @abstractmethod
    def get_setting(self, key): ...

    @abstractmethod
    def put_setting(self, key, value): ...


class ReasoningPort(ABC):
    """AI port. Every method returns plain dicts; the core validates them
    (core/guardrails.py) before using anything."""

    name = "reasoning"

    @abstractmethod
    def classify_logs(self, log_lines):
        """-> {"items": [{"log_id", "mode", "why"}]}"""

    @abstractmethod
    def judge_intent(self, revision, context):
        """-> {"reading": "mistake|deliberate_mitigation|unclear", "why": str}"""

    @abstractmethod
    def narrate(self, facts):
        """-> {"narrative": str, "unknowns": [str]}"""


class RemediationPort(ABC):
    @abstractmethod
    def reset(self, scenario): ...

    @abstractmethod
    def ensure_loaded(self, scenario, executions): ...

    @abstractmethod
    def current_value(self, object_key, field): ...

    @abstractmethod
    def apply(self, action):
        """-> {"before": ..., "after": ..., "applied": bool, "note": str}"""

    @abstractmethod
    def observe_after(self, incident):
        """-> {"error_rate": float, "monitored_service_up": bool, "label": "simulated"}"""


class ClockPort(ABC):
    @abstractmethod
    def now(self):
        """epoch seconds"""

    @abstractmethod
    def set_replay_time(self, epoch):
        """fixture replay: 'now' is the end of the replayed window"""
