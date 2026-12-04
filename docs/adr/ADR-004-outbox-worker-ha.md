# ADR-004 · Two stateless API instances, one worker, transactional outbox in shared SQLite

**Status:** accepted · **Part:** II (R17)

## Context
Two API instances sit behind a load balancer (nginx in `stack/lb`, or the Python LB). An approval can arrive at either.
Remediation must run exactly once and survive a worker crash.

## Decision
* API instances are stateless; all state (incidents, events, PRs, cluster state, heartbeats, spans) lives in one SQLite file
  in WAL mode.
* In `execution_mode=worker`, approving a step writes an **outbox row keyed by `incident:step`** (`INSERT OR IGNORE`), so
  the same approval sent to both instances enqueues once.
* The worker claims a job with a **lease** inside `BEGIN IMMEDIATE`; a crashed worker's job is re-claimed after the lease.
  Saga steps already completed are skipped on retry and the PR is idempotent by key, so no side effect repeats.
* The worker writes a heartbeat each loop; `/api/ready` returns 503 when it is stale (dead-man's switch), and alert META-2
  fires on a stale heartbeat or an old queued job.

## Consequences
+ Kill either API instance: the LB fails over. Kill the worker: work queues, readiness and META-2 say so, a new worker resumes.
- SQLite is a single-node store; for real multi-host HA the same port would be backed by Postgres (adapter swap, ADR-001).
