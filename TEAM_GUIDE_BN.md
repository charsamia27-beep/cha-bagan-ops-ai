# Team guide: ke ki korbe (Banglish)

Code ready ache, R1–R6 kaj kore. Ekhon **tomader kaj holo real fixtures diye test kora, bujha, ar demo dite para.**

## Shobar age (Leader, 15 min)
1. Zip ta unzip koro, nijer GitHub repo-te push koro. Commit: `initial: Part I skeleton`
2. Organiser-der repo theke `fixtures/` folder ta ei project-er root-e copy koro.
3. Terminal-e chalao:
   - `python -m unittest discover -s tests` → shesh-e `OK` dekhte hobe
   - `python -m chabagan.app.cli run-all` → A–H er result dekhabe
   - `python -m chabagan.app.server` → browser-e `http://127.0.0.1:8080`

## Person 1 — Math (R1, R3)
Files: `chabagan/core/sli.py`, `chabagan/core/blast.py`
- `python -m chabagan.app.cli run B` → user-visible error ~0.7%, canary 4080 removed, page NA hobe ✅
- C → shed 9000 removed. D → attempts per failed request = 3.
- UI-te SLO 0.999 → 0.99 kore Apply. Burn 10 gun kome jabe. Ei jinish ta judges-ke dekhabe.
- Q&A practice: "burn rate = error rate ÷ (1 − objective)", "kon exclusion koyta bad dilo".

## Person 2 — Detective (R2)
Files: `chabagan/core/attribution.py`, `chabagan/adapters/fixture_telemetry.py`
- **Sobcheye important:** `python -m chabagan.app.cli inspect A`. Real file-er key gulo dekho.
  Jodi kono key-er naam alada hoy (jemon `controllers`, `pods`), **shudhu** `fixture_telemetry.py` e thik korbe.
- Check: A → `DestinationRule/ledger-service`, maxConnections 200 → 20, a41f9c2. fx-rates-cache "ruled out" e thakbe.
- Q&A: "keno payments-api dosh na": UO flag + upstream_cx_overflow → ledger pool limit.

## Person 3 — AI + Safety (R4, AI)
Files: `chabagan/core/safety.py`, `plan.py`, `guardrails.py`, `chabagan/adapters/reasoning.py`
- F → AWAITING_APPROVAL (human 22 min age + EMERGENCY). G → ESCALATED (self-heal). Egula check koro.
- Ollama install: `ollama pull qwen2.5:7b-instruct`, tarpor `.env`-e `REASONING_ADAPTER=llm`.
  Model bondho thakleo app chole, "fallback_rules" dekhay.
- `REASONING_ADAPTER=fault` diye chalao. Bhul AI output reject hocche, eta dekhao.
- Q&A: "AI ki kore, rule ki kore" README-er AI section mukhostho rakho.

## Person 4 — UI + Server (R5, R6)
Files: `web/index.html`, `chabagan/app/server.py`, `chabagan/adapters/sqlite_store.py`, `core/lifecycle.py`
- A run → role `sre` → Approve ACT-001 → Execute → Replay (2nd bar effect hobe na) → Close.
- Server bondho kore abar chalu koro. Incident thake kina dekho (persistence).
- H → ESCALATED, kintu UI cholte thake (monitored service down, platform up).

## Demo (3 min)
B (no page) → A (cause + evidence) → A-te auto-agent execute → 409 RECENT_HUMAN_CHANGE → F → G → approve+execute+replay+close → SLO change.

## Niyom
- Protita choto change-er por commit dao.
- `.env` kokhono commit korbe na.
- Code freeze-er por kono code change korbe na.

---

## Part II (R7–R17) — ke ki explain korbe

**Person 1 (Telemetry + SLO, R7–R9):** `core/timeseries.py` (72 ghontar counter theke SLI, counter reset, scrape gap = no-data,
burn ladder, OpenSLO export), `core/mechanism.py` (response flag × reporter diye mechanism), `core/correlate.py` (trace_id diye
log-trace join, alert storm), `adapters/advanced_fixture.py` + `adapters/live_telemetry.py` (Prometheus/Loki/Tempo, circuit breaker, failover).
Demo: Query console tab e PromQL chalao; scenario O te "15 alert → 1 incident" dekhao.

**Person 2 (Attribution, R10 + R14):** `core/changes.py` (git/gitops/k8s audit/feature flag sob ek shape e; author vs merger vs bot),
`core/advanced.py` → `attribute_stage` (mechanism diye ranking, ruled-out list, insufficient evidence). Calibration · PIR tab:
confirm/correct → calibration report, correction porer run e kaje lage.
Demo: I (discriminator), J (recent commit ruled out), K, L, P, Q.

**Person 3 (Agent + guardrail + remediation, R11/R12/R15/R16):** `core/agent.py` (bounded loop, protiti step e kill switch/budget check,
trajectory record), `core/agent_guardrails.py` (input/tool/output/policy/budget), `core/saga.py` + `adapters/git_pr.py`
(asol git repo te field-level PR, CI, merge, compensation), `verify_stage` (cause removed vs symptom resolved).
Demo: R button (9/9 rejected), M (L2 e hold → L3 dile execute), http2 te "Edit + approve", Kill switch.

**Person 4 (Platform + HA, R13/R17 + UI):** `core/meta.py` (nijer span/metric/log, own SLO, META-1/2/3 alert),
`adapters/sqlite_store.py` (docs, outbox, lease, heartbeat), `app/worker.py`, `app/lb.py`, `deploy/` (nginx, run_ha.ps1),
`app/routes_advanced.py`, `web/advanced.html`.
Demo: `deploy\run_ha.ps1` chalao → approve → outbox → worker; worker bondho koro → `/api/ready` 503 + META-2 fire.

Judge jodi jiggesh kore "eta ki real?" → `EVIDENCE.md` dekhao (implemented / simulated / measured / proposed).

### Real telemetry (Docker) — Person 1 ar Person 4 er demo
1. Docker Desktop chalu koro (shobuj "Engine running").
2. `powershell -ExecutionPolicy Bypass -File deploy\stack_up.ps1` → Collector, Prometheus, Loki, Tempo chalu hobe ar shob scenario Collector diye pathano hobe. Sheshe `status` table e protiti scenario er series/lines/traces dekhabe.
3. `$env:TELEMETRY_BACKEND="live"; python -m chabagan.app.server` → incident e "metrics: prometheus (live, via the Collector)" lekha ashbe.
4. Judge "ekta port swap koro" bolle: `$env:METRICS_BACKEND="live"` diye server restart → same incident abar run → same answer, source label bodlabe.
5. Fault dekhate: `python tools/live_load.py I --broken-traceparent` (Correlate e "broken traceparent"), `deploy\stack_up.ps1 -Faults` + `python tools/live_load.py I --split` ("split tail sampler"), `stack\faults\collector_outage.ps1 90` (Platform tab e degraded label, pore queue ekbari pathay).

### Login (Person 4 explain korbe)
- Page khullei login. Demo user: rafi/Rafi@2026 (sre), rahim/Rahim@2026 (platform), mitu/Mitu@2026 (manager), guest/Guest@2026 (viewer, shudhu dekhte pare).
- Age browser theke role ashto, server biswas korto. Ekhon server session token theke role ney, browser ja-i pathak overwrite kore. Tai guest "sre" likhe approve korle 403.
- Password file-e thake na, shudhu salt + PBKDF2 hash (`config/users.json`). Token-er shudhu SHA-256 DB-te, tai DB churi holeo token use kora jay na.
- Session shared DB-te, tai api-1 down holeo api-2 same token mane (HA).
- 5 bar bhul password = 5 minute lock. Shob login/fail audit log-e.
- Demo: guest diye login -> Live tab-e "Make the change" chap -> lal toast "role 'viewer' is read-only".
