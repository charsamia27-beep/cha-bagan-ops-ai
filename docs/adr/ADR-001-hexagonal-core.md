# ADR-001 · Hexagonal core, adapters chosen in one place

**Status:** accepted · **Part:** I and II

## Context
The judges swap things during the demo: another fixture seed, another SLO objective, an LLM that fails,
a live telemetry stack instead of files. The incident logic must not change when an adapter changes.

## Decision
`chabagan/core` holds the domain (SLI/burn, mechanism attribution, safety chain, agent loop, saga, guardrails)
and imports no adapter, framework, database or network library. An architecture test parses every core file and fails
the build if it does. Adapters (`chabagan/adapters`) implement the ports: telemetry (fixture, Prometheus/Loki/Tempo with
failover), store (SQLite), reasoning (rules, LLM, fault), remediation (simulated cluster, Git PR). `app/wiring.py` is the
only place that picks adapters, driven by `config/settings.json` and environment variables.

## Consequences
+ Swapping the LLM, the telemetry backend or the store is a config change, never a code change.
+ The core is unit-testable without HTTP, SQL or Git.
- A little more boilerplate (ports, wiring) than a single script.
