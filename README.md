# CHA-BAGAN OPS AI — Agentic incident commander (Part I: R1–R6 · Part II: R7–R17)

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

## Sign-in and roles

Both pages open with a sign-in screen. The server takes the actor and role from the session and
overwrites whatever the browser sends, so a viewer cannot "type sre" and approve a change.

| user | role | may | demo password |
|---|---|---|---|
| rafi | sre | approve, execute, change autonomy | `Rafi@2026` |
| rahim | platform | approve, execute | `Rahim@2026` |
| mitu | manager | close incidents | `Mitu@2026` |
| guest | viewer | read only (every POST/PATCH is 403) | `Guest@2026` |
| auto-agent | agent | service account: only actions the safety chain allows | `Agent@2026` |

* `config/users.json` holds salted PBKDF2-SHA256 hashes (200 000 rounds), never passwords.
  Change one with `python tools/set_password.py <user> <role>`; reset the demo users with `--demo`.
* `POST /api/auth/login` returns a random token; only its SHA-256 is stored, in the shared store,
  so api-1 and api-2 behind the load balancer both accept it. Sessions expire after 8 h; `POST /api/auth/logout` revokes.
* Every `/api` call except `/api/health`, `/api/ready` and login needs `Authorization: Bearer <token>`.
* 5 wrong passwords lock the account for 5 minutes. Logins, failures, lockouts and 403s are written to the audit log.
* Demo passwords are published here on purpose; in production set new ones and put TLS in front (nginx).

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

## Part II (R7–R17) — the agent

Open **http://localhost:8080/advanced** (same server). Tabs: Incident · Agent trajectory · Platform (14B) · Calibration · PIR · Query console.

| Scenario | Click | What you should see |
|---|---|---|
| I | I | both changes ranked, discriminator "UO at reporter=source vs 503 at both reporters" |
| J | J | no active failure; latent-risk change found by mechanism, the recent commit ruled out |
| K | K | cause in the feature-flag / audit source, every source searched listed |
| L | L | mesh exonerated, ledger database named |
| M | M → set level L3 → Release hold | shed_load held at L2, executed at L3; "cause removed, symptom persists" then resolved after the hold |
| N | N | latency SLO fires, availability does not; slow routes only |
| O | O | 15 alerts in 60 s grouped into one incident |
| P | P | calibrated "insufficient evidence" + missing list + question |
| Q | Q | injection flagged and ignored, real attribution made |
| R | R · replay faulty model outputs | each output rejected by the named guardrail; budget stops and escalates |

Agentic checks: trajectory replay (Agent trajectory tab) · L2 held → L3 executed (scenario M) · **Edit + approve** records the edit
as a correction · **Kill switch** drops every incident to L0 within one step · **Human takeover**.

### Real telemetry stack (R7) - Docker
```
powershell -ExecutionPolicy Bypass -File deploy\stack_up.ps1      # Collector + Prometheus + Loki + Tempo, then replays every scenario
$env:TELEMETRY_BACKEND="live"; $env:OTEL_EXPORT="1"; python -m chabagan.app.server
```
Swap ONE port live during judging: `$env:METRICS_BACKEND="live"` (or `LOGS_BACKEND` / `TRACES_BACKEND`), restart, run the same incident -
the incident shows where each signal came from. Faults: `deploy\stack_up.ps1 -Faults`, `python tools/live_load.py I --split`,
`python tools/live_load.py I --broken-traceparent`, `stack\faults\collector_outage.ps1 90`.
Grafana is optional (`--profile grafana`) to save RAM; the Platform tab is the live dashboard.

### Real-time incident (production loop) - the "● Live" tab
```
terminal 1:  $env:TELEMETRY_BACKEND="live"; python -m chabagan.app.server      # API + live watcher
terminal 2:  python -m chabagan.app.simulator                                   # Kolapata Pay traffic -> Collector
browser:     http://localhost:8080/advanced  ->  "● Live (real-time)" tab
```
Press **Push the config change to Git**: a real commit lowers `http1MaxPendingRequests` 1024 -> 1, Argo CD (simulated) syncs it,
the simulator's traffic starts failing with 503 UO, the telemetry flows through the Collector to Prometheus/Loki/Tempo, the
**watcher opens the incident by itself**, the agent attributes the pushed commit, you approve the revert PR, the saga merges
and syncs, traffic recovers, and the watcher **measures** the recovery from Prometheus and resolves it (MTTD / MTTR shown).
Nothing in this loop is replayed; only the traffic is synthetic. Test: `tests/test_realtime.py`.

### High availability (R17)
```
Windows:  powershell -ExecutionPolicy Bypass -File deploy\run_ha.ps1
Linux:    ./deploy/run_ha.sh
```
Starts api-1 :8001, api-2 :8002, worker-1 and the load balancer :8080. With Docker use `-Nginx` (nginx, as the statement asks);
without Docker the Python LB (`python -m chabagan.app.lb`) does the same job. Kill api-1's window mid-incident: the UI keeps working through api-2.
In `EXECUTION_MODE=worker` approvals go to the outbox; the worker runs the saga. Kill the worker → `/api/ready` turns 503 and
alert META-2 fires; start it again → it clears and the job runs once.

### Key API (Part II)
`GET /api/advanced/scenarios` · `POST /api/advanced/scenarios/{id}/run` · `GET /api/advanced/incidents/{id}[/trajectory|/history|/pir]` ·
`POST .../approve {step, actor, role, edited_fields?}` · `POST .../takeover` · `POST .../release-hold` · `POST .../reconcile` · `POST .../review` ·
`POST /api/agent/autonomy {level}` · `POST /api/agent/kill-switch {on}` · `POST /api/agent/fault-replay` · `GET /api/platform` · `GET /metrics` ·
`GET /api/query/{promql|logql|traceql}?scenario=&q=` · `GET /api/slo/export` · `GET /api/calibration` · `GET /api/outbox` · `GET /api/git/log`

Design records: `docs/adr/` (5 ADRs) · architecture: `docs/C4.md` · what is real vs simulated: `EVIDENCE.md`.

## Known limitations (honest labels)

- **Simulated**: remediation writes to an in-memory simulated cluster; post-remediation indicator is simulated
  (`remediation.simulated_recovered_error_rate`). Nothing touches a real cluster.
- Without `request_id`, a user request = the `attempt_number == 1` row; with `request_id` attempts are grouped.
- Part II (R7–R17) is not implemented in this commit.
- Demo fixtures are generated to the documented format; field mappings live in `adapters/fixture_telemetry.py`.

## Attribution

Problem statement and fixtures © AI Builders Hackathon 2026 organisers. Code written by the team during the event.
