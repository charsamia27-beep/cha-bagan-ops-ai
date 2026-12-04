# ADR-002 · Remediate through Git; never fight the GitOps controller

**Status:** accepted · **Part:** II (R11)

## Context
Argo CD / Flux own the mesh objects. An out-of-band `kubectl` fix is silently reverted at the next reconcile
(Flux every 10 min in `gitops-flux-slow`), and a whole-commit `git revert` can undo a later emergency fix
(`gitops-revert-conflict`).

## Decision
* The default remediation is a **field-level Git PR**: only the attributed fields change; emergency-owned fields are
  protected by the safety chain and by CI (the PR fails CI if it touches them).
* Saga: safety chain → open PR → CI → human approval → merge → GitOps sync confirmed → verify, each with a compensation
  (close PR, revert merge + resync) run in reverse on failure.
* Out-of-band apply is allowed only when a **deny sync window** is active (the controller will not revert it during the
  window), and always together with the Git PR. The platform predicts the revert ("flux will reconcile within 10 min").
* If a controller still reverts one of our actions, alert **META-3** fires with the evidence.

## Consequences
+ The platform and the controller never fight; Git stays the single source of truth.
+ Every remediation has a reviewable diff and an audit trail.
- Relief is slower than a direct write (CI + merge + sync); the deny-window path covers the urgent case.
