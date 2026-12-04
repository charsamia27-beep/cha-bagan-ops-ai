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
