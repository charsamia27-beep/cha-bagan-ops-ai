"""Composition root: the ONLY place that picks adapters. Swap an adapter by
changing config/settings.json (or env vars) - no code change."""
import json
import os

from chabagan.core.service import IncidentService
from chabagan.adapters.fixture_telemetry import FixtureTelemetry
from chabagan.adapters.sqlite_store import SqliteStore
from chabagan.adapters.reasoning import RulesReasoning, LLMReasoning, FaultReasoning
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
        reasoning = FaultReasoning()
    else:
        reasoning = rules
    svc = IncidentService(
        telemetry=FixtureTelemetry(ROOT, s["fixture_dirs"], s),
        store=store, reasoning=reasoning, fallback_reasoning=rules,
        remediation=SimulatedCluster(s["remediation"]["simulated_recovered_error_rate"]),
        clock=ReplayClock(), base_settings=s)
    return svc, store
