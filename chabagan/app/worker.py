"""PERSON 4 - the separate worker process (R17 / section 14A).

API instances never execute remediation in worker mode: they write an outbox row
(idempotent by key) in the SAME transaction-backed SQLite file. This worker:
  * claims one job at a time with a lease (a crashed worker's job is re-claimed after the lease),
  * runs the saga - completed saga steps are never repeated on retry (idempotent by key),
  * writes a heartbeat every loop (dead-man's switch for alert META-2 and /api/ready),
  * escalates approvals that timed out.

Run:  python -m chabagan.app.worker          (EXECUTION_MODE=worker on the API instances)
"""
import os
import socket
import sys
import time
import traceback

from chabagan.app.wiring import build, build_advanced, load_settings

LEASE_S = 30


def make(worker_id=None):
    settings = load_settings()
    svc, store = build(settings)
    adv = build_advanced(store, svc.settings)
    return adv, store, worker_id or os.environ.get("WORKER_ID", f"worker-{socket.gethostname()}-{os.getpid()}")


def run_once(adv, store, wid, crash_after_claim=False):
    """One loop iteration. Returns the job handled (or None)."""
    adv.meta.heartbeat(wid, {"pid": os.getpid()})
    adv.check_timeouts()
    job = store.outbox_claim(wid, LEASE_S)
    if not job:
        return None
    if crash_after_claim:          # chaos test hook: die holding the lease
        raise SystemExit("simulated crash after claim")
    p = job["payload"]
    if job["kind"] == "notify":
        res = adv.notifier.notify(p["to"], p["subject"], p["body"], p.get("incident"))
        store.outbox_done(job["id"], res)
        return job
    try:
        with adv.meta.span(adv.meta.new_trace(), "worker.execute_step", "tool", job=job["key"], attempt=job["attempts"]):
            d = adv.process_step(p["incident"], p["step"], p["actor"], p["role"], fail_at=p.get("fail_at"))
        store.outbox_done(job["id"], {"status": d["status"]})
        adv.meta.log("INFO", f"{wid} done {job['key']}", status=d["status"])
    except Exception as e:
        traceback.print_exc()
        store.outbox_done(job["id"], {"error": str(e)[:200]}, status="failed")
        adv.meta.log("ERROR", f"{wid} failed {job['key']}", error=str(e)[:200])
    return job


def main():
    adv, store, wid = make()
    print(f"CHA-BAGAN worker {wid} polling the outbox (lease {LEASE_S}s)")
    while True:
        try:
            run_once(adv, store, wid)
        except Exception:
            traceback.print_exc()
        time.sleep(float(os.environ.get("WORKER_POLL_S", "1")))


if __name__ == "__main__":
    sys.exit(main())
