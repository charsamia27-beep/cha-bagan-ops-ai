"""Composition root: the ONLY place that picks adapters. Swap an adapter by
changing config/settings.json (or env vars) - no code change."""
import json
import os

from chabagan.core.service import IncidentService
from chabagan.adapters.fixture_telemetry import FixtureTelemetry
from chabagan.adapters.sqlite_store import SqliteStore
from chabagan.adapters.reasoning import RulesReasoning, LLMReasoning, FaultReasoning, BreakerReasoning
from chabagan.adapters.sim_cluster import SimulatedCluster, ReplayClock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load_env():
    path = os.path.join(ROOT, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def load_settings():
    load_env()
    with open(os.path.join(ROOT, "config", "settings.json"), encoding="utf-8") as fh:
        s = json.load(fh)
    if os.environ.get("REASONING_ADAPTER"):
        s["reasoning"]["adapter"] = os.environ["REASONING_ADAPTER"]
    if os.environ.get("LLM_BASE_URL"):
        s["reasoning"]["llm"]["base_url"] = os.environ["LLM_BASE_URL"]
    if os.environ.get("LLM_MODEL"):
        s["reasoning"]["llm"]["model"] = os.environ["LLM_MODEL"]
    if os.environ.get("EXECUTION_MODE"):
        s["execution_mode"] = os.environ["EXECUTION_MODE"]
    if os.environ.get("TELEMETRY_BACKEND"):
        s.setdefault("telemetry_backend", {})["preferred"] = os.environ["TELEMETRY_BACKEND"]
    for sig in ("metrics", "logs", "traces"):
        if os.environ.get(f"{sig.upper()}_BACKEND"):
            s.setdefault("telemetry_backend", {})[sig] = os.environ[f"{sig.upper()}_BACKEND"]
    if os.environ.get("OTEL_EXPORT"):
        s["meta"]["export"] = os.environ["OTEL_EXPORT"] not in ("0", "false", "")
    if os.environ.get("DB_PATH"):
        s["db_path"] = os.environ["DB_PATH"]
    return s


def build(settings=None, db_path=None):
    s = settings or load_settings()
    store = SqliteStore(os.path.join(ROOT, db_path or s["db_path"]))
    rules = RulesReasoning()
    kind = s["reasoning"]["adapter"]
    if kind == "llm":
        llm = s["reasoning"]["llm"]
        reasoning = LLMReasoning(llm["base_url"], llm["model"], llm["api_key_env"], llm.get("timeout_s", 40))
    elif kind == "fault":
        reasoning = FaultReasoning(os.path.join(ROOT, s["agent"]["faults_file"]))
    else:
        reasoning = rules
    svc = IncidentService(
        telemetry=FixtureTelemetry(ROOT, s["fixture_dirs"], s),
        store=store, reasoning=reasoning, fallback_reasoning=rules,
        remediation=SimulatedCluster(s["remediation"]["simulated_recovered_error_rate"]),
        clock=ReplayClock(), base_settings=s)
    return svc, store


def build_advanced(store, settings_fn, reasoning=None):
    """Part II composition. Same store (one SQLite file shared by every API instance and the worker)."""
    from chabagan.core.advanced_service import AdvancedService
    from chabagan.core.meta import Meta
    from chabagan.adapters.advanced_fixture import AdvancedFixtureTelemetry
    from chabagan.adapters.git_pr import GitPRRemediation, SimulatedClusterState
    from chabagan.adapters.live_telemetry import build_telemetry
    from chabagan.adapters.otlp_export import OtlpExporter
    from chabagan.adapters.notify import build_notifier
    s = settings_fn()
    rules = RulesReasoning()
    if reasoning is None:
        kind = s["reasoning"]["adapter"]
        if kind == "llm":
            llm = s["reasoning"]["llm"]
            br = s["reasoning"].get("breaker", {})
            reasoning = BreakerReasoning(LLMReasoning(llm["base_url"], llm["model"], llm["api_key_env"],
                                                      llm.get("timeout_s", 40)), rules,
                                         br.get("failures", 2), br.get("reset_s", 30))
        elif kind == "fault":
            reasoning = FaultReasoning(os.path.join(ROOT, s["agent"]["faults_file"]))
        else:
            reasoning = rules
    fixture = AdvancedFixtureTelemetry(ROOT, s["advanced"]["fixture_dirs"])
    telemetry = build_telemetry(fixture, s.get("telemetry_backend", {}))
    from chabagan.adapters.live_scenario import LiveScenarioSource
    telemetry.live_source = LiveScenarioSource(store)
    exporter = OtlpExporter(s["meta"]["otlp_endpoint"]) if s["meta"].get("export") and s["meta"].get("otlp_endpoint") else None
    meta = Meta(store, settings_fn, exporter)
    meta.attach(telemetry=telemetry, reasoning=reasoning)

    def part1(sid):
        for d in s["fixture_dirs"]:
            p = os.path.join(ROOT, d, f"scenario-{sid}.compact.json")
            if os.path.exists(p):
                return open(p, encoding="utf-8").read()
        return ""
    return AdvancedService(telemetry, store, reasoning, rules, GitPRRemediation(os.path.dirname(os.path.abspath(store.path)), store),
                           SimulatedClusterState(store), meta, settings_fn, part1_fixture_loader=part1,
                           fault_reasoning_factory=lambda: FaultReasoning(os.path.join(ROOT, s["agent"]["faults_file"])),
                           notifier=build_notifier(store))
