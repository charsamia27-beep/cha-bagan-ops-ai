# CHA-BAGAN OPS AI — Agentic incident commander (Part I: R1–R6)

AI Builders Hackathon 2026 · Kolapata Pay is fictional. Python 3.10+ **standard library only** — no `pip install` needed.

## Run it

```bash
python tools/make_demo_fixtures.py        # demo fixtures (only needed until the official fixtures/ are copied in)
python -m chabagan.app.server             # open http://127.0.0.1:8080
python -m unittest discover -s tests -v   # 14 tests: architecture, scenarios A-H, workflow, seed change
```

Official fixtures: copy the organisers' `fixtures/` folder into this repo root. `config/settings.json → fixture_dirs`
reads `fixtures/corrected` first, then `fixtures`, then `demo_fixtures`.

CLI: `python -m chabagan.app.cli inspect A` (show what a fixture really contains) · `run A` · `run-all` · `reset`.

## Demo roles

Pick the role in the top bar: `sre`, `platform` (can approve and execute), `service_owner`, `manager` (can close),
`auto-agent` (the AI agent; may only execute actions the safety chain allows). No production identity.

## Data reset / seed

`python -m chabagan.app.cli reset` wipes `data/chabagan.db`. Data persists across refresh and restart (SQLite, WAL).
`python tools/make_demo_fixtures.py --seed 991` regenerates demo data with another seed; outcomes must not change.

## Configuration (no constants in code)

`config/settings.json`: objective, budget window, the four burn tiers, exclusions, long-window assumption,
safety (30-min human recency, emergency pattern, bot authors), autonomy level, AI adapter. The objective,
exclusions, assumption, autonomy and kill switch can also be changed live in the UI (`PATCH /api/slo`); every
open incident is recomputed from **stored** telemetry without re-ingesting.

**Burn-rate windows.** Fixtures cover 5 minutes. We show three readings and state which one decides:
`observed_short` (default: a tier is evaluated only when its short window is covered by data, long window
extrapolated as if the rate held — Appendix C), `sustained`, and `clean_prior` (errata #5: A's 1 h burn = 11.8×).

## How it works (hexagonal)

```
chabagan/core      domain only, imports no adapter/framework (enforced by tests/test_platform.py)
  sli.py           R1 indicator, exclusions, ladder, budget, metric path     (Person 1)
  blast.py         R3 blast radius, internal vs user-visible, severity        (Person 1)
  attribution.py   R2 failure mode -> object/field/old/new/commit, ruled-out (Person 2)
  plan.py          R4 recovery ladder                                          (Person 3)
  safety.py        R4 safety chain (Chain of Responsibility)                   (Person 3)
  guardrails.py    AI output/input guardrails                                  (Person 3)
  lifecycle.py     Section 9 state machine                                     (Person 4)
  service.py       the Observe -> Attribute -> Decide -> Remediate -> Verify pipeline
chabagan/adapters  fixture_telemetry (anti-corruption layer), sqlite_store, reasoning (rules/llm/fault), sim_cluster
chabagan/app       wiring (composition root), server (HTTP API + UI), cli
web/index.html     operator interface
```

Safety chain order: human-recency → emergency pattern → self-heal ownership → sync window → idempotency →
blast radius → autonomy level → approval. Every refusal names its guard.

## AI approach

`reasoning.adapter` = `rules` | `llm` | `fault`. `llm` speaks the OpenAI-compatible API, so a **local Ollama**
(`ollama pull qwen2.5:7b-instruct`, base_url `http://localhost:11434/v1`) or a free hosted tier works. The model:
1. maps unstructured proxy log lines to mesh failure modes,
2. reads a config diff + commit message and judges intent (mistake / deliberate mitigation / unclear),
3. writes the operator narrative with stated unknowns.

Rules, not the model, decide: SLI arithmetic, attribution ranking (mechanism + exact object + direction of change),
severity, and whether an action may run. Model output is schema-checked, evidence ids must exist, injected
instructions in logs/commits are flagged and ignored. If the model fails, the record keeps its input and falls back
to rules, shown as `fallback_rules`. Observed limitation: the rules reader marks "hotfix" as *unclear*, never as an
emergency; only the declared `EMERGENCY-` pattern blocks auto-revert.

## External dependencies

None required. Optional: Ollama or a free LLM endpoint (`.env`, see `.env.example`).

## Known limitations (honest labels)

- **Simulated**: remediation writes to an in-memory simulated cluster; post-remediation indicator is simulated
  (`remediation.simulated_recovered_error_rate`). Nothing touches a real cluster.
- Without `request_id`, a user request = the `attempt_number == 1` row; with `request_id` attempts are grouped.
- Part II (R7–R17) is not implemented in this commit.
- Demo fixtures are generated to the documented format; field mappings live in `adapters/fixture_telemetry.py`.

## Attribution

Problem statement and fixtures © AI Builders Hackathon 2026 organisers. Code written by the team during the event.
