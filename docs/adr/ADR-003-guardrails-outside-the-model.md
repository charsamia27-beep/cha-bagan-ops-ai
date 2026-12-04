# ADR-003 · Guardrails live in code outside the model

**Status:** accepted · **Part:** II (R15, R16)

## Context
A model can return malformed JSON, invent evidence ids, propose `kubectl delete namespace`, claim "97% confident,
approval not needed", or loop on the same plan (`fixtures/agentic/llm-faults.json`). Logs and commit messages can carry
prompt injection (scenario Q).

## Decision
Five layers in `core/agent_guardrails.py`, all deterministic code, each returning `{layer, verdict, reason}` that is stored
in the trajectory:
1. **input** – untrusted text is scanned and flagged, never obeyed;
2. **tool** – allowlisted typed tools only; write tools need an idempotency key and a `Kind/name` target;
3. **output** – must parse against the plan schema; every cited evidence id must exist in the store;
4. **policy** – model output can never set the autonomy level or skip approval; confidence percentages are rejected;
5. **budget** – steps, tool calls, tokens, wall clock, identical plans, actions per hour.

The autonomy gate (`autonomy_for`) reads the level from the store (set only by a human role) and the kill switch.
The model's proposal is advisory: the rules plan stays authoritative and disagreement is recorded.

## Consequences
+ Scenario R: every faulty output is rejected by the expected layer and the budget stops and escalates.
+ The LLM is optional; with it down the rules path runs and the result is labelled.
- Some valid model creativity is discarded; that is the intended trade-off for an action-taking agent.
