"""PERSON 4 - real-time incident control and the live watcher (production loop).

    someone pushes a bad config change  ->  traffic starts failing (simulator, real OTLP)
    -> Collector -> Prometheus/Loki/Tempo  ->  WATCHER sees the burn  ->  opens the incident itself
    -> agent: observe .. decide on LIVE telemetry  ->  human approves the revert PR
    -> saga: PR, CI, merge, GitOps sync  ->  the cluster config changes  ->  traffic recovers for real
    -> WATCHER measures the error rate from Prometheus  ->  RESOLVED with measured evidence, MTTD/MTTR

The watcher runs inside an API instance; with two instances a lease in the shared store makes sure only
one of them watches at a time (the other takes over if it stops renewing).
"""
import os
import threading
import time
import urllib.parse
import urllib.request
import json

from chabagan.core import advanced as stages

OBJ = "DestinationRule/ledger-service"
FIELD = "trafficPolicy.connectionPool.http.http1MaxPendingRequests"
DECLARED = "1024"
PATH = "destinationrules/ledger-service.yaml"
RESET_QUIET_S = 180
CALM_S = 240
OPEN = ("RUNNING", "AWAITING_APPROVAL", "NEEDS_REVIEW", "VERIFYING", "HOLDING", "REMEDIATION_FAILED", "ESCALATED",
        "HUMAN_CONTROL", "OBSERVE_ONLY")


def _iso(epoch):
    from chabagan.adapters.live_scenario import iso
    return iso(epoch)


class LiveControl:
    def __init__(self, adv, store, settings_fn, instance):
        self.adv, self.store, self.settings_fn, self.instance = adv, store, settings_fn, instance
        self.prom = settings_fn().get("telemetry_backend", {}).get("prometheus", "http://localhost:9090").rstrip("/")
        self.git = adv.git.for_incident("LIVE-infra")

    # ------------------------------------------------------------ helpers
    def _state(self):
        return self.store.get_doc("live", "state") or {}

    def _put_state(self, st):
        self.store.put_doc("live", "state", st)

    def _changes(self):
        return (self.store.get_doc("live", "changes") or {"events": []})["events"]

    def _add_change(self, ev):
        doc = self.store.get_doc("live", "changes") or {"events": []}
        doc["events"].append(ev)
        self.store.put_doc("live", "changes", doc)

    def _prom(self, q, t=None):
        t = t or time.time()
        url = f"{self.prom}/api/v1/query?query={urllib.parse.quote(q)}&time={t}"
        with urllib.request.urlopen(url, timeout=4) as r:
            d = json.loads(r.read())
        res = d.get("data", {}).get("result", [])
        return sum(float(x["value"][1]) for x in res) if res else 0.0

    def error_ratio(self, window="2m", t=None):
        sel = 'chabagan_scenario="LIVE"'
        bad = self._prom(f'sum(increase(istio_requests_total{{{sel},response_code=~"5.."}}[{window}]))', t)
        good = self._prom(f'sum(increase(istio_requests_total{{{sel},reporter="destination",destination_service="payments-api",'
                          f'response_code=~"2..",route="",pod=""}}[{window}]))', t)
        tot = good + bad
        return (bad / tot if tot else None), bad, tot

    def open_incident(self):
        st = self._state()
        iid = st.get("incident")
        if iid:
            d = self.store.get_doc("adv", iid)
            if d and d["status"] in OPEN:
                return d
        return None

    # ------------------------------------------------------------ seed (realistic, mostly unrelated history)
    def ensure_seed(self):
        if not self.git.exists():
            self.git.seed({OBJ: {FIELD: DECLARED}, "DestinationRule/fx-rates-cache": {"trafficPolicy.connectionPool.tcp.maxConnections": "50"}})
        if not self.store.get_doc("live", "changes"):
            now = time.time()
            self.store.put_doc("live", "changes", {"events": [
                {"source": "feature_flag", "at": _iso(now - 5400), "provider": "flagd", "flag": "merchant-portal.dark-mode",
                 "previous": "off", "current": "on", "actor": "TEAM-PLATFORM"},
                {"source": "gitops", "at": _iso(now - 3600), "controller": "argocd", "app": "services", "event": "sync",
                 "image": "payments-api:2.14.0", "initiated_by": "auto-sync", "result": "Succeeded"},
                {"source": "k8s_audit", "at": _iso(now - 1800), "verb": "get", "resource": "configmap/payments-feature-config",
                 "user": "system:serviceaccount:payments:payments-api"}]})
        doc = self.store.get_doc("cluster", OBJ) or {}
        if FIELD not in doc:
            doc[FIELD] = DECLARED
            self.store.put_doc("cluster", OBJ, doc)

    # ------------------------------------------------------------ actions
    def inject(self, body):
        """A person pushes a bad config change to Git; Argo CD auto-syncs it to the cluster."""
        self.ensure_seed()
        if self.open_incident():
            return {"error": "a live incident is still open - resolve or reset it first", "incident": self.open_incident()["id"]}
        st0 = self._state()
        calm_since = max(st0.get("reset_at", 0), st0.get("resolved_at", 0))
        if calm_since and time.time() - calm_since < CALM_S:
            # the agent finds the onset as the start of the last run of bad minutes (3 quiet minutes split runs);
            # a new fault right after the last one would be glued onto it and the new commit would look "after"
            left = int(CALM_S - (time.time() - calm_since))
            return {"error": f"the last outage is still in the window - wait {left} s so the new one is a separate episode",
                    "wait_s": left}
        value = str(body.get("value", "1"))
        cur = str((self.store.get_doc("cluster", OBJ) or {}).get(FIELD, DECLARED))
        if cur == value:
            return {"error": f"production already has {FIELD.split('.')[-1]} = {value} - nothing would change "
                             "(double click?)", "cluster": cur}
        kind = body.get("kind", "git")
        author = body.get("author") or "farhana.akter@kolapata.example"
        prev = str((self.store.get_doc("cluster", OBJ) or {}).get(FIELD, DECLARED))
        now = time.time()
        if kind == "kubectl":
            # drift: someone edits the live object with kubectl - NO Git commit; Git still declares the old value
            self._add_change({"source": "k8s_audit", "at": _iso(now), "verb": "update", "resource": "destinationrule/ledger-service",
                              "user": author, "user_agent": "kubectl/v1.31 edit", "field": FIELD, "previous": prev,
                              "value": value, "note": "no Git commit"})
            self.adv.cluster.set(OBJ, FIELD, value, by=f"kubectl edit by {author}")
            what = [{"at": now, "what": f"{author} ran kubectl edit: {FIELD.split('.')[-1]} {prev} -> {value} (no Git commit - drift)"}]
            change = {"kind": "kubectl", "author": author, "field": FIELD, "from": prev, "to": value}
        else:
            msg = body.get("message") or "tighten ledger pending queue to protect the ledger during peak"
            sha = self.git.commit_change(OBJ, FIELD, value, author, msg)
            self._add_change({"source": "git", "at": _iso(now), "repo": "infra/mesh", "sha": sha, "author": author,
                              "merged_by": author, "signed": True, "path": PATH, "field": FIELD, "previous": prev,
                              "current": value, "message": msg})
            self._add_change({"source": "gitops", "at": _iso(now + 5), "controller": "argocd", "app": "infra-mesh",
                              "event": "sync", "revision": sha, "initiated_by": "auto-sync", "result": "Succeeded"})
            self.adv.cluster.set(OBJ, FIELD, value, by=f"argocd auto-sync of {sha}")
            what = [{"at": now, "what": f"{author} pushed {sha}: {FIELD.split('.')[-1]} {prev} -> {value}"},
                    {"at": now + 5, "what": f"argocd auto-synced {sha} to the cluster"}]
            change = {"kind": "git", "sha": sha, "author": author, "field": FIELD, "from": prev, "to": value}
        st = {"injected_at": now, "change": change, "timeline": what}
        self._put_state(st)
        return st

    def reset(self, body):
        actor = body.get("actor") or "operator"
        inc = self.open_incident()
        if inc:
            self.adv.abandon(inc["id"], actor, "demo reset")
        cur = str((self.store.get_doc("cluster", OBJ) or {}).get(FIELD, DECLARED))
        if cur != DECLARED:
            sha = self.git.commit_change(OBJ, FIELD, DECLARED, "demo-reset@kolapata.example", "demo reset: restore declared value")
            now = time.time()
            # recorded like any other change, so the next incident sees the old bad commit as already reverted
            self._add_change({"source": "git", "at": _iso(now), "repo": "infra/mesh", "sha": sha,
                              "author": "demo-reset@kolapata.example", "merged_by": "demo-reset@kolapata.example",
                              "signed": True, "path": PATH, "field": FIELD, "previous": cur, "current": DECLARED,
                              "message": "demo reset: restore declared value"})
            self.adv.cluster.set(OBJ, FIELD, DECLARED, by=f"demo reset {sha}")
        # the 2-minute window still holds the old failures for a while: without a quiet period the watcher
        # would page again on an incident whose cause was just reverted (and find nothing to blame)
        self._put_state({"reset_at": time.time()})
        return {"reset": True, "cluster": DECLARED, "quiet_s": RESET_QUIET_S}

    def status(self):
        st = self._state()
        sim = self.store.get_doc("live", "simulator")
        out = {"cluster": {OBJ: (self.store.get_doc("cluster", OBJ) or {}).get(FIELD)}, "declared": DECLARED,
               "simulator": sim, "simulator_age_s": round(time.time() - sim["at"], 1) if sim else None,
               "state": st, "incident": None, "series": [], "objective": None}
        slo = next(x for x in self.settings_fn()["advanced"]["slos"] if x["id"] == self.settings_fn()["advanced"]["primary_slo"])
        out["objective"] = slo["objective"]
        if st.get("incident"):
            d = self.store.get_doc("adv", st["incident"])
            if d:
                out["incident"] = {"id": d["id"], "status": d["status"], "severity": d.get("severity"),
                                   "top": ((d.get("attribute") or {}).get("candidates") or [{}])[0].get("change")}
        try:   # error rate per 30 s over the last 30 minutes, straight from Prometheus
            end = time.time()
            for k in range(40, -1, -1):          # every 45 s over 30 min: light on Prometheus
                t = end - k * 45
                r, bad, tot = self.error_ratio("1m", t)
                out["series"].append({"t": t, "ratio": r, "bad": bad, "total": tot})
            out["prometheus"] = "ok"
        except Exception as e:
            out["prometheus"] = f"unreachable: {str(e)[:100]}"
        out["timeline"] = self._timeline(st)
        try:
            out["map"], out["impact"] = self._map_and_impact(st, slo)
        except Exception as e:
            out["map"], out["impact"] = None, {"error": str(e)[:120]}
        return out

    def _map_and_impact(self, st, slo):
        """Service map edges and business impact, all computed from Prometheus right now."""
        sel = 'chabagan_scenario="LIVE"'
        rps = self._prom(f'sum(increase(istio_requests_total{{{sel},reporter="destination",destination_service="payments-api",'
                         f'route="",pod=""}}[1m]))') / 60
        uo = self._prom(f'sum(increase(istio_requests_total{{{sel},reporter="source",destination_service="ledger-service",'
                        f'response_code=~"5.."}}[1m]))') / 60
        calls = rps + uo
        err_l = uo / calls if calls else 0.0
        limit = (self.store.get_doc("cluster", OBJ) or {}).get(FIELD)
        edges = [{"from": "client", "to": "payments-api", "rps": round(calls, 1), "err": round(err_l, 4)},
                 {"from": "payments-api", "to": "kyc-service", "rps": round(calls, 1), "err": 0.0},
                 {"from": "payments-api", "to": "ledger-service", "rps": round(calls, 1), "err": round(err_l, 4),
                  "note": f"pool limit {limit}", "flag": "503 UO" if uo else None},
                 {"from": "ledger-service", "to": "ledger-db", "rps": round(rps, 1), "err": 0.0}]
        budget = 1 - slo["objective"]
        avg = float(self.settings_fn().get("advanced", {}).get("live", {}).get("avg_payment_bdt", 1850))
        since = st.get("injected_at")
        imp = {"avg_payment_bdt": avg, "assumption": "average charge size from settings (advanced.live.avg_payment_bdt)"}
        if since:
            end = st.get("resolved_at") or time.time()
            secs = max(60, int(end - since) + 60)
            failed = self._prom(f'sum(increase(istio_requests_total{{{sel},reporter="source",response_code=~"5.."}}[{secs}s]))', end)
            imp.update(failed_payments=int(failed), bdt_at_risk=int(failed * avg), since_s=int(end - since))
        total_30d = calls * 60 * 43200                    # 30 days of traffic at the current rate
        budget_events = total_30d * budget
        consumed = self._prom(f'sum(increase(istio_requests_total{{{sel},response_code=~"5.."}}[30d]))')
        remaining = max(0.0, budget_events - consumed)
        bad_per_min = uo * 60
        imp.update(budget_events_30d=int(budget_events), budget_consumed=int(consumed),
                   budget_remaining_pct=round(100 * remaining / budget_events, 1) if budget_events else None,
                   minutes_to_exhaustion=round(remaining / bad_per_min, 1) if bad_per_min > 0 else None)
        return {"edges": edges}, imp

    def _timeline(self, st):
        tl = list(st.get("timeline", []))
        iid = st.get("incident")
        if iid:
            for e in self.store.events_for(iid):
                if e["event_type"] in ("step_approved", "saga_step_done", "status_changed", "incident_opened"):
                    if e["event_type"] == "saga_step_done" and not any(k in e["note"] for k in ("open_pr", "merge", "gitops_sync")):
                        continue
                    tl.append({"at": e["timestamp"], "what": f"{e['event_type']}: {e['note']}"})
        for k, label in (("alert_at", "page alert fired (burn above 14.4x)"), ("resolved_at", "resolved - measured recovery")):
            if st.get(k):
                tl.append({"at": st[k], "what": label})
        tl.sort(key=lambda x: x["at"])
        inj = st.get("injected_at")
        if inj:
            for x in tl:
                x["t_plus_s"] = round(x["at"] - inj)
        return tl

    # ------------------------------------------------------------ the watcher
    def _lease(self):
        doc = self.store.get_doc("live", "watcher") or {}
        now = time.time()
        if doc.get("owner") not in (None, self.instance) and now - doc.get("at", 0) < 45:
            return False
        self.store.put_doc("live", "watcher", {"owner": self.instance, "at": now})
        return True

    def watch_once(self):
        if not self._lease():
            return "standby (another instance holds the watcher lease)"
        st = self._state()
        if not st.get("injected_at"):
            # still watch: a real alert can fire without our injection button (e.g. someone edits the store)
            pass
        inc = self.open_incident()
        if not inc:
            ratio, bad, tot = self.error_ratio("2m")
            budget = 1 - next(x for x in self.settings_fn()["advanced"]["slos"]
                              if x["id"] == self.settings_fn()["advanced"]["primary_slo"])["objective"]
            if ratio is None or ratio / budget < 14.4:
                return f"quiet (error ratio {ratio})"
            since_reset = time.time() - st.get("reset_at", 0)
            if not st.get("injected_at") and since_reset < RESET_QUIET_S:
                return f"draining after reset ({int(RESET_QUIET_S - since_reset)} s left; old failures still in the 2 m window)"
            scn = self.adv.tel.load("LIVE")
            obs = stages.observe(scn, self.settings_fn())
            if not obs["page_slos"]:
                return "burn high but no SLO pages yet"
            # Prometheus answers the raw 2 m query a little before the per-minute buckets the agent reads.
            # If the agent ran now it would find the PREVIOUS outage as the onset and blame an old change,
            # so wait (one or two 10 s ticks) until the failing minute itself is in the series.
            boundary = (st["injected_at"] - 120) if st.get("injected_at") else st.get("reset_at", 0)
            onset = obs.get("onset_epoch")
            if boundary and (onset is None or onset < boundary):
                return "burn high; waiting for the failing minute to reach the per-minute series"
            d = self.adv.run("LIVE", {"actor": "live-watcher", "role": "system"})
            now = time.time()
            st = self._state()
            st.update(alert_at=now, incident=d["id"])
            if st.get("injected_at"):
                st["mttd_s"] = round(now - st["injected_at"])
            st.setdefault("timeline", []).append({"at": now, "what": f"watcher opened {d['id']} ({d['status']})"})
            self._put_state(st)
            return f"opened {d['id']}"
        v = inc.get("verify") or {}
        if inc["status"] == "VERIFYING" and v.get("verdict") == "verifying (live)":
            ratio, bad, tot = self.error_ratio("2m")
            budget = 1 - next(x for x in self.settings_fn()["advanced"]["slos"]
                              if x["id"] == self.settings_fn()["advanced"]["primary_slo"])["objective"]
            started = v.get("started_at", 0)
            if ratio is not None and tot > 0 and ratio <= budget and time.time() - started >= 120:
                ev = {"error_ratio_2m": ratio, "bad": bad, "total": tot, "measured_at": time.time(),
                      "summary": f"error rate {ratio * 100:.3f}% over the last 2 minutes ({int(bad)} bad of {int(tot)}), "
                                 f"objective allows {budget * 100:.2f}% - measured from Prometheus"}
                self.adv.live_resolve(inc["id"], ev)
                st = self._state()
                now = time.time()
                st["resolved_at"] = now
                if st.get("injected_at"):
                    st["mttr_s"] = round(now - st["injected_at"])
                self._put_state(st)
                return f"resolved {inc['id']}"
            return f"verifying {inc['id']}: error ratio {ratio}"
        return f"incident {inc['id']} {inc['status']}"

    def start(self, every_s=10):
        def loop():
            self.ensure_seed()
            while True:
                try:
                    msg = self.watch_once()
                    self.store.put_doc("live", "watcher_last", {"at": time.time(), "msg": msg, "instance": self.instance})
                except Exception as e:
                    self.store.put_doc("live", "watcher_last", {"at": time.time(), "msg": f"error: {str(e)[:200]}",
                                                                "instance": self.instance})
                time.sleep(every_s)
        threading.Thread(target=loop, daemon=True, name="live-watcher").start()
