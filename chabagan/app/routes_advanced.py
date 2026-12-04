"""PERSON 4 - Part II HTTP routes (R7-R17). Registered on the same router as Part I."""
import time
import urllib.parse


def register(route, ADV, STORE, settings_fn, instance):
    @route("GET", "/api/advanced/scenarios")
    def adv_scenarios(m, body, q):
        return 200, ADV.list_scenarios()

    @route("POST", r"/api/advanced/scenarios/(?P<sid>[A-Za-z0-9._-]+)/run")
    def adv_run(m, body, q):
        return 201, ADV.run(m["sid"], body)

    @route("GET", "/api/advanced/incidents")
    def adv_list(m, body, q):
        return 200, ADV.list()

    @route("GET", r"/api/advanced/incidents/(?P<iid>ADV-\d+)")
    def adv_get(m, body, q):
        return 200, ADV.get(m["iid"])

    @route("GET", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/trajectory")
    def adv_traj(m, body, q):
        return 200, ADV.trajectory(m["iid"])

    @route("GET", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/history")
    def adv_hist(m, body, q):
        return 200, ADV.history(m["iid"])

    @route("POST", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/approve")
    def adv_approve(m, body, q):
        return 200, ADV.approve(m["iid"], body)

    @route("POST", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/takeover")
    def adv_takeover(m, body, q):
        return 200, ADV.takeover(m["iid"], body)

    @route("POST", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/release-hold")
    def adv_release(m, body, q):
        return 200, ADV.release_hold(m["iid"], body)

    @route("POST", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/reconcile")
    def adv_reconcile(m, body, q):
        return 200, ADV.reconcile(m["iid"], body)

    @route("POST", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/review")
    def adv_review(m, body, q):
        return 200, ADV.review(m["iid"], body)

    @route("POST", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/ask")
    def adv_ask(m, body, q):
        return 200, ADV.ask(m["iid"], body)

    @route("GET", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/pir")
    def adv_pir(m, body, q):
        return 200, ADV.pir(m["iid"])

    @route("POST", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/safety")
    def adv_safety(m, body, q):
        d = ADV.get(m["iid"])
        step = ADV._step_of(d, body.get("step", "STEP-01"))
        return 200, ADV.safety_chain(d, step, ADV.tel.load(d["scenario"]), body.get("actor", "operator"), body.get("role"))

    @route("POST", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/close")
    def adv_close(m, body, q):
        return 200, ADV.close(m["iid"], body)

    @route("GET", r"/api/advanced/incidents/(?P<iid>ADV-\d+)/rebuild")
    def adv_rebuild(m, body, q):
        return 200, ADV.rebuild(m["iid"])

    @route("GET", "/api/pipeline")
    def pipeline(m, body, q):
        return 200, ADV.meta.pipeline()

    @route("GET", "/api/notifications")
    def notifications(m, body, q):
        return 200, STORE.list_docs("notification")

    @route("GET", "/api/agent/control")
    def ctl_get(m, body, q):
        return 200, ADV.control()

    @route("POST", "/api/agent/autonomy")
    def ctl_autonomy(m, body, q):
        return 200, ADV.set_autonomy(body)

    @route("POST", "/api/agent/kill-switch")
    def ctl_kill(m, body, q):
        return 200, ADV.set_kill_switch(body)

    @route("POST", "/api/agent/fault-replay")
    def fault_replay(m, body, q):
        return 201, ADV.replay_faults(body)

    @route("POST", "/api/agent/check-timeouts")
    def timeouts(m, body, q):
        return 200, {"escalated": ADV.check_timeouts(time.time() + float(body.get("advance_s", 0)))}

    @route("GET", r"/api/query/(?P<lang>promql|logql|traceql)")
    def query(m, body, q):
        return 200, ADV.query(q.get("scenario", "I"), m["lang"], urllib.parse.unquote_plus(q.get("q", "")))

    @route("GET", "/api/slo/export")
    def openslo(m, body, q):
        return 200, ADV.openslo()

    @route("GET", "/api/calibration")
    def calibration(m, body, q):
        return 200, ADV.calibration()

    @route("GET", "/api/platform")
    def platform(m, body, q):
        p = ADV.platform()
        p["instance"] = instance
        return 200, p

    @route("GET", "/api/outbox")
    def outbox(m, body, q):
        return 200, STORE.outbox_list(100)

    @route("GET", "/api/git/log")
    def gitlog(m, body, q):
        return 200, {"backend": ADV.git.backend, "log": ADV.git.log(20), "prs": STORE.list_docs("pr")}

    @route("GET", "/api/cluster")
    def cluster(m, body, q):
        return 200, {d_key: v for d_key, v in [(x, STORE.get_doc("cluster", x)) for x in
                                                 ["DestinationRule/ledger-service", "VirtualService/payments-to-ledger"]] if v}
