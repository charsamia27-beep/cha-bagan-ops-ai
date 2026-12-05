# EVIDENCE · what is implemented, simulated, measured or only proposed

Labels: **implemented** (code runs, tested) · **simulated** (runs, but against a simulated world) ·
**measured** (number produced by running it here) · **proposed** (designed, not exercised in this build).

| Req | What | Label | Where / how to check |
|---|---|---|---|
| R7 | Real OpenTelemetry Collector (otlp + prometheus receivers; memory_limiter, batch, resource, transform, tail_sampling keeping error and slow traces) → Prometheus (remote write) / Loki / Tempo; `tools/live_load.py` replays every scenario through it; live adapters rebuild the scenario per signal through the same ACL; per-port swap by configuration; faults noticed: broken traceparent (callee starts a new trace), split tail sampler (error traces arrive partial - pipeline accounting), dropped exemplars (backend returns none), Collector outage (own spans queued and sent once; backend outage → that signal from the fixture, labelled, never mixed) | stack + adapters **implemented**; adapters **tested against an HTTP fake** of the four APIs (`tests/fake_stack.py`); **measured on the real stack (laptop, Docker Desktop, 2026-12-05)**: 4 containers up; scenario I replayed through the Collector → Prometheus 20 series, Loki 4 lines, Tempo 5 traces; pipeline accounting 4/4; incident shows `prometheus / loki / tempo (live)` | `stack/`, `tools/live_load.py`, `adapters/live_telemetry.py`, `tests/test_live.py` |
| R8 | 72h counters, resets, gaps as no-data, latency from buckets, per-merchant SLI, low-traffic guard, occurrences vs timeslices, burn ladder, OpenSLO + Prometheus rules export | **implemented** | `core/timeseries.py`, `GET /api/slo/export`, test `R8Counters` |
| R9 | Mechanism from flags × reporter, trace/log join, orphan spans, gaps, alert-storm grouping, mini PromQL/LogQL/TraceQL | **implemented** | `core/mechanism.py`, `core/correlate.py`, Query console tab |
| R10 | All change sources, authorship (author/merger/bot/service account), ranking by mechanism, ruled-out list, injection flagged | **implemented** | `core/changes.py`, `core/advanced.py`, tests I/J/K/L/Q |
| R11 | Field-level Git PR saga with compensations on a **real local git repo**; sync windows; flux revert prediction | saga + git **implemented**; cluster and GitOps sync **simulated** | `core/saga.py`, `adapters/git_pr.py`, `GET /api/git/log`, tests `test_saga_*` |
| R12 | Cause removed vs symptom resolved recorded separately; metastable hold; the post-change burn is computed by the **R8 evaluator** on the next N minutes of counters | evaluator **implemented**; the post-change minutes are **simulated** (series of the removed mechanism stop growing, the rest keep their rate) and labelled | `post_change_burn`, `verify_stage`, scenario M |
| R13 | Own spans/metrics/logs, `/metrics`, own SLO, heartbeat dead-man's switch, three 14B alerts with fire/clear history, degraded mode, optional OTLP export | **implemented**; OTLP export **implemented, off by default** | Platform tab, `/metrics`, test `test_self_heal_revert_fires_meta3` |
| R14 | Operator review, calibration report (precision, correct abstention, evidence-path validity), PIR generator, correction reuse | **implemented**; numbers are **measured** only from reviews made in the demo | Calibration · PIR tab, test `test_correction_reused_on_next_run` |
| R15 | L0-L3 autonomy, kill switch within one step, human takeover, L2→L3 release, edited plan as correction, reject with rationale, close with rationale, NEEDS_REVIEW with one question, approval timeout → escalate, trajectory replay, state rebuilt from the event stream | **implemented** | Agent trajectory tab, "Rebuild from events", tests in `AgenticChecks` |
| §19 | Ports MetricsQuery/LogQuery/TraceQuery/ChangeEvent/Notification/Remediation/Reasoning/AuditStore/Clock; State (transition table), Saga, Outbox (actions + notifications), Event Sourcing, ACL, Circuit Breaker (LLM + each telemetry backend), Observer (event bus) | **implemented** | `core/ports.py`, `core/adv_lifecycle.py`, `core/bus.py`, `adapters/reasoning.py::BreakerReasoning` |
| R16 | Guardrail layers input/tool/output/policy/budget; scenario R replay | **implemented** | `core/agent_guardrails.py`, button "R · replay faulty model outputs" |
| R17 | 2 API instances + LB + separate worker, transactional outbox, lease, chaos test, readiness reflects DB + worker | **implemented**; nginx config provided, Python LB used where nginx is absent | `deploy/`, `app/worker.py`, `app/lb.py`, tests `HighAvailability` |

| RT | Real-time incident: synthetic traffic -> real Collector -> Prometheus/Loki/Tempo -> watcher opens the incident -> agent -> approval -> Git revert PR merged + synced -> traffic recovers -> recovery **measured** from Prometheus | loop **implemented**; traffic **simulated**; telemetry, detection, attribution, Git and verification **real** | `app/simulator.py`, `app/live.py`, "● Live" tab, `tests/test_realtime.py` |
| AUTH | Sign-in; server-side roles (client role ignored); viewer read-only; PBKDF2 hashes; token sessions shared across instances; lockout; audit | **implemented** | `app/auth.py`, `web/auth.js`, `tools/set_password.py`, `tests/test_auth.py` |

## Measured in this build
* `python -m unittest discover -s tests` → all Part I + Part II tests pass (count printed by the run).
* Scenario R: 9/9 faulty outputs rejected by the expected guardrail; agent stopped by the budget and escalated.
* **Real-time loop on the real Docker stack (ADV-013, 2026-12-05):** git push 1024 → 1 at 05:44:30; watcher opened the
  incident at T+1m 7s (**MTTD 1m 8s**), agent blamed the pushed commit (onset 05:45 BST), SRE `rafi` approved the revert PR,
  saga merged + synced, Prometheus showed the 2-minute error ratio back under 0.10 %, **RESOLVED, MTTR 4m 51s**.
  Live impact panel during the outage: ~2,600 failed payments, ~৳48 lakh at risk (avg ৳1,850 from settings).
* Bugs found by running it live, fixed and covered by tests: incident opened before the failing minute reached the
  per-minute series (blamed an older change) → watcher waits; reset re-paged on the draining window → 3-min quiet period;
  two faults glued into one episode → 4-min calm gap; double click produced a no-op commit → refused, and no-op changes
  are ruled out.
* Login: `guest` (viewer) POST → 403; wrong password ×5 → 429 lock; one token accepted by api-1 and api-2 behind the LB.
* Fresh clone of `main` (e153f37) → `python -m unittest discover -s tests` → **59 tests OK**.
* HA run: approval sent to both API instances → one outbox row; worker killed → `/api/ready` 503 and META-2 fired after
  30 s; new worker started → META-2 cleared and the job completed once.

## How to measure R7 on the real stack (do this once, paste the numbers above)
1. `powershell -ExecutionPolicy Bypass -File deploy\stack_up.ps1` → `python tools/live_load.py status` prints series / lines / traces per scenario.
2. `$env:TELEMETRY_BACKEND="live"; python -m chabagan.app.server` → run I; the incident shows `metrics: prometheus (live, via the Collector)` etc.
3. Faults: `stack_up.ps1 -Faults` then `python tools/live_load.py I --split` → "split tail sampler" in pipeline accounting;
   `python tools/live_load.py I --broken-traceparent` → "broken traceparent" in Correlate; Platform tab → "dropped exemplars";
   `stack\faults\collector_outage.ps1 90` while running an incident → degraded label, exporter queue drains once afterwards.

## Honest limits
* No real Kubernetes cluster: object state lives in the store (`/api/cluster`) and the GitOps sync is simulated.
* Post-remediation burn is simulated for the fixture scenarios (labelled `simulated`); for LIVE it is measured from Prometheus.
* Traffic in the live loop is synthetic (the simulator), so impact numbers are illustrative, not Kolapata Pay data.
* Calibration has no ground truth here (organisers hold it); it reports only operator reviews.
