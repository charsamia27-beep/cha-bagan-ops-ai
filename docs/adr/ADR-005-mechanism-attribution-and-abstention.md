# ADR-005 · Attribute by failure mechanism, abstain with a calibrated statement

**Status:** accepted · **Part:** I and II (R8-R10, R14)

## Context
The most recent change is often innocent (scenario J); app deploys and mesh commits land together (I); causes sit outside
Git (K) or outside the mesh (L); evidence can be missing (P).

## Decision
* R8 computes SLIs from 72 h cumulative counters (resets and scrape gaps handled) with a multi-window burn ladder.
* R9 classifies `response_flags × reporter` into a mechanism (UO at reporter=source → pool overflow; plain 503 at both
  reporters → genuine upstream failure; UO at a waypoint → shared waypoint limit; HTTP/2 active overflow …) and joins
  traces and logs by `trace_id`.
* R10 ranks changes from **all** sources (git, gitops, k8s audit, feature flags) by mechanism compatibility
  (object, field, direction, timing), lists every source searched and every change ruled out with a reason.
* With two or more evidence classes missing, the platform says "insufficient evidence", lists what is missing and asks a
  question instead of guessing. No confidence percentages anywhere.
* R14: operator confirm/correct feeds a calibration report; corrections are reused on the next run.

## Consequences
+ Robust to renamed ids and regenerated fixtures (no hard-coded answers).
- Needs the mechanism table to be extended when a new failure flag appears.
