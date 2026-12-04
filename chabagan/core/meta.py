"""R13 - the platform's own telemetry, own SLO and dead-man's switch.

Every agent stage, tool call and LLM call becomes a span (stored in SQLite,
optionally exported as OTLP/HTTP JSON by an adapter). Counters/gauges are
derived from the stored spans so every API instance and the worker agree.

The three alerts of section 14B are evaluated here, each with fire/clear
evidence:
  META-1  an SLO indicator of a watched incident crosses the page burn
  META-2  worker stall: heartbeat older than N s, or outbox queue age above M s
  META-3  a self-heal controller reverted an action of this platform
"""
import contextlib
import time
import uuid


class Meta:
    def __init__(self, store, settings_fn, exporter=None):
        self.store, self.settings_fn, self.exporter = store, settings_fn, exporter
        self.telemetry = None      # attached by wiring: health() of the telemetry adapters
        self.reasoning = None      # attached by wiring: breaker state of the LLM adapter

    def attach(self, telemetry=None, reasoning=None):
        self.telemetry, self.reasoning = telemetry, reasoning

    def new_trace(self):
        return uuid.uuid4().hex

    @contextlib.contextmanager
    def span(self, trace_id, name, kind="stage", **attrs):
        t0 = time.time()
        box = {"ok": True, "attrs": dict(attrs)}
        try:
            yield box
        except Exception as e:
            box["ok"] = False
            box["attrs"]["error"] = str(e)[:200]
            raise
        finally:
            ms = (time.time() - t0) * 1000
            self.store.meta_span(trace_id, name, kind, t0, ms, box["ok"], box["attrs"])
            if self.exporter:
                self.exporter.export(trace_id, name, kind, t0, ms, box["ok"], box["attrs"])

    def log(self, level, msg, **attrs):
        self.store.meta_log(level, msg, attrs)
        if self.exporter:
            self.exporter.export_log(level, msg, attrs)

    # ------------------------------------------------------------ heartbeat
    def heartbeat(self, worker_id, extra=None):
        self.store.put_doc("heartbeat", worker_id, dict({"worker": worker_id, "at": time.time()}, **(extra or {})))

    def workers(self):
        return self.store.list_docs("heartbeat")

    # ------------------------------------------------------------ own SLO
    def own_slo(self):
        meta = self.settings_fn()["meta"]
        spans = [s for s in self.store.meta_spans(2000) if s["kind"] in ("stage", "tool")]
        total = len(spans)
        good = sum(1 for s in spans if s["ok"])
        sli = good / total if total else 1.0
        obj = meta["own_slo_objective"]
        burn = (1 - sli) / (1 - obj) if total else 0.0
        return {"name": "agent stage success", "objective": obj, "sli": round(sli, 4), "good": good, "total": total,
                "burn": round(burn, 2), "definition": "fraction of agent stage/tool spans that finished without error"}

    def metrics(self):
        spans = self.store.meta_spans(2000)
        by = {}
        for s in reversed(spans):            # oldest first, so the exemplar is the newest trace
            k = (s["kind"], s["name"])
            b = by.setdefault(k, {"count": 0, "errors": 0, "ms": 0.0, "trace_id": None, "at": None})
            b["count"] += 1
            b["errors"] += 0 if s["ok"] else 1
            b["ms"] += s["ms"]
            b["trace_id"], b["at"] = s["trace_id"], s["start"]
        return by

    def prometheus_text(self, openmetrics=False):
        """/metrics. With Accept: application/openmetrics-text the counters carry exemplars
        (trace_id of the newest span), so a backend can jump from a metric to the trace (R9/R13)."""
        lines = ["# HELP chabagan_agent_steps agent stages, tool calls and LLM calls recorded by the platform",
                 "# TYPE chabagan_agent_steps counter"]
        for (kind, name), b in sorted(self.metrics().items()):
            ex = f' # {{trace_id="{b["trace_id"][:32]}"}} 1.0 {b["at"]:.3f}' if openmetrics and b["trace_id"] else ""
            lines.append(f'chabagan_agent_steps_total{{kind="{kind}",name="{name}"}} {b["count"]}{ex}')
        lines += ["# TYPE chabagan_agent_step_errors counter"]
        for (kind, name), b in sorted(self.metrics().items()):
            lines.append(f'chabagan_agent_step_errors_total{{kind="{kind}",name="{name}"}} {b["errors"]}')
        lines += ["# TYPE chabagan_agent_step_ms_sum gauge"]
        for (kind, name), b in sorted(self.metrics().items()):
            lines.append(f'chabagan_agent_step_ms_sum{{kind="{kind}",name="{name}"}} {b["ms"]:.1f}')
        slo = self.own_slo()
        lines += ["# TYPE chabagan_own_slo_sli gauge", f"chabagan_own_slo_sli {slo['sli']}",
                  "# TYPE chabagan_own_slo_burn gauge", f"chabagan_own_slo_burn {slo['burn']}",
                  "# TYPE chabagan_outbox_oldest_pending_seconds gauge",
                  f"chabagan_outbox_oldest_pending_seconds {self.store.outbox_oldest_pending_age():.1f}",
                  "# TYPE chabagan_worker_heartbeat_age_seconds gauge"]
        for w in self.workers():
            lines.append(f'chabagan_worker_heartbeat_age_seconds{{worker="{w["worker"]}"}} {time.time() - w["at"]:.1f}')
        if self.exporter:
            st = self.exporter.status()
            lines += ["# TYPE chabagan_otlp_queued gauge", f"chabagan_otlp_queued {sum(st['queued'].values())}"]
        return "\n".join(lines) + ("\n# EOF\n" if openmetrics else "\n")

    # ------------------------------------------------------------ 14B alerts
    def evaluate_alerts(self, incidents, execution_mode):
        meta = self.settings_fn()["meta"]
        now = time.time()
        state = self.store.get_doc("meta", "alerts") or {}
        current = {}
        # META-1 page burn of a watched SLO indicator
        burning = [(i["id"], s) for i in incidents for s in (i.get("observe") or {}).get("page_slos", [])
                   if i.get("status") not in ("CLOSED", "RESOLVED", "CLOSED_NO_ACTION")]
        own = self.own_slo()
        page = self.settings_fn()["burn_ladder"][0]["threshold"]
        current["META-1"] = {
            "name": "SLO indicator crosses the page burn rate (watched service or the platform's own SLO)",
            "firing": bool(burning) or own["burn"] >= page,
            "evidence": ([f"{iid}: {slo} fired tiers {self._tiers(incidents, iid, slo)}" for iid, slo in burning]
                         or ["no open incident has a page-level burn"])
            + [f"own SLO burn {own['burn']}x (page at {page}x)"]}
        # META-2 worker stall / queue age (only meaningful in worker mode)
        hb = self.workers()
        age = min((now - w["at"] for w in hb), default=None)
        q_age = self.store.outbox_oldest_pending_age()
        stalled = execution_mode == "worker" and (age is None or age > meta["worker_stall_seconds"]
                                                 or q_age > meta["queue_age_seconds"])
        current["META-2"] = {
            "name": "worker stall (dead-man's switch) or outbox queue age", "firing": stalled,
            "evidence": [f"newest heartbeat age {age:.0f}s (limit {meta['worker_stall_seconds']}s)" if age is not None
                         else "no worker heartbeat ever received",
                         f"oldest pending job age {q_age:.0f}s (limit {meta['queue_age_seconds']}s)",
                         f"execution_mode={execution_mode}"]}
        # META-3 a self-heal controller reverted one of our actions
        reverts = [(i["id"], i["attribute"]["controller_reverted_platform_action"]) for i in incidents
                   if (i.get("attribute") or {}).get("controller_reverted_platform_action")]
        reverts += [(i["id"], r) for i in incidents for r in i.get("self_heal_reverts", [])]
        current["META-3"] = {
            "name": "self-heal controller reverted a platform action", "firing": bool(reverts),
            "evidence": [f"{iid}: {r.get('note') or r}" for iid, r in reverts] or ["no platform action was reverted"]}
        out = []
        for aid, a in current.items():
            prev = state.get(aid, {"firing": False, "history": []})
            hist = prev.get("history", [])
            if a["firing"] != prev.get("firing"):
                hist.append({"at": now, "event": "fire" if a["firing"] else "clear", "evidence": a["evidence"]})
                self.log("WARN" if a["firing"] else "INFO", f"{aid} {'FIRING' if a['firing'] else 'CLEARED'}",
                         alert=aid, evidence=a["evidence"])
            state[aid] = {"firing": a["firing"], "history": hist[-20:]}
            out.append(dict(a, id=aid, history=hist[-20:]))
        self.store.put_doc("meta", "alerts", state)
        return out

    @staticmethod
    def _tiers(incidents, iid, slo):
        for i in incidents:
            if i["id"] == iid:
                return i["observe"]["slos"][slo]["fired_tiers"]
        return []

    def degraded(self, execution_mode, llm_ok=True, telemetry_backend="fixture"):
        """Labelled degraded mode: what still works when a dependency of the platform is down."""
        reasons = []
        r = self.reasoning
        if r is not None and getattr(r, "breaker", None) and r.breaker.state != "closed":
            reasons.append(f"LLM unavailable (breaker {r.breaker.state}: {r.breaker.last_error}): rules reasoning in use, "
                           "results labelled 'rules (fallback)'")
        elif not llm_ok:
            reasons.append("LLM unavailable: rules reasoning in use (labelled 'rules')")
        t = self.telemetry
        if t is not None and hasattr(t, "health"):
            h = t.health()
            for sig, b in h.get("breakers", {}).items():
                if h["mode"].get(sig) == "live" and b["state"] != "closed":
                    reasons.append(f"{sig} backend down (breaker {b['state']}: {b['last_error']}): that signal comes from the "
                                   "stored fixture, labelled 'fixture (failover)' - never mixed, so nothing is counted twice")
        if self.exporter:
            st = self.exporter.status()
            if st["collector_down_for_s"]:
                reasons.append(f"OpenTelemetry Collector unreachable for {st['collector_down_for_s']}s: own spans/logs queued "
                               f"({sum(st['queued'].values())}), sent once when it returns")
        if execution_mode == "worker":
            hb = self.workers()
            if not hb or min(time.time() - w["at"] for w in hb) > self.settings_fn()["meta"]["worker_stall_seconds"]:
                reasons.append("worker not heard from: approvals are queued in the outbox, nothing executes until it returns")
        return {"degraded": bool(reasons), "reasons": reasons}

    def pipeline(self):
        """R7: state of the telemetry pipeline as the platform sees it."""
        out = {"exporter": self.exporter.status() if self.exporter else {"enabled": False}}
        t = self.telemetry
        if t is not None and hasattr(t, "health"):
            out["telemetry"] = t.health()
            if hasattr(t, "any_live") and t.any_live():
                out["collector_up"] = t.collector_up()
                ex = t.exemplars_present()
                out["exemplars"] = ex
                if ex.get("checked") and ex.get("exemplars") == 0:
                    out["exemplar_gap"] = ("dropped exemplars: /metrics exposes exemplars but the metrics backend returned none "
                                           "- metric->trace joins fall back to trace_id from logs and spans")
        return out
