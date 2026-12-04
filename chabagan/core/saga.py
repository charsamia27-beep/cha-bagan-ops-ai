"""R11 - Command + Saga. Every step has execute and compensate; if a step
fails, the compensations of the completed steps run in reverse order.
The saga's record is stored with the incident so a crashed worker can
resume from the last completed step without repeating side effects
(each step is idempotent by its key)."""
import time


class Step:
    def __init__(self, name, execute, compensate=None, idempotent=True):
        self.name, self.execute, self.compensate, self.idempotent = name, execute, compensate, idempotent


def run(steps, record, ctx, on_event=lambda *a: None):
    """record = {"steps": [{"name","status","result"}], "status"} - mutated in place."""
    done = {s["name"]: s for s in record.setdefault("steps", []) if s["status"] == "done"}
    record["status"] = "running"
    completed = []
    for st in steps:
        if st.name in done:              # resume after a crash: never re-apply a completed step
            completed.append(st)
            continue
        t0 = time.time()
        try:
            res = st.execute(ctx)
            if isinstance(res, dict) and res.get("hold"):
                record["steps"].append({"name": st.name, "status": "held", "result": res,
                                        "ms": int((time.time() - t0) * 1000)})
                record["status"] = "held"
                on_event("saga_step_held", st.name, res)
                return record
            if isinstance(res, dict) and res.get("failed"):
                raise RuntimeError(res.get("reason", "step failed"))
            record["steps"].append({"name": st.name, "status": "done", "result": res, "ms": int((time.time() - t0) * 1000)})
            on_event("saga_step_done", st.name, res)
            completed.append(st)
        except Exception as e:  # compensate in reverse
            record["steps"].append({"name": st.name, "status": "failed", "result": {"error": str(e)},
                                    "ms": int((time.time() - t0) * 1000)})
            on_event("saga_step_failed", st.name, {"error": str(e)})
            for prev in reversed(completed):
                if prev.compensate:
                    try:
                        r = prev.compensate(ctx)
                        record["steps"].append({"name": f"compensate:{prev.name}", "status": "done", "result": r})
                        on_event("saga_compensated", prev.name, r)
                    except Exception as ce:
                        record["steps"].append({"name": f"compensate:{prev.name}", "status": "failed",
                                                "result": {"error": str(ce)}})
            record["status"] = "compensated"
            record["failed_step"] = st.name
            return record
    record["status"] = "completed"
    return record
