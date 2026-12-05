"""PERSON 4 — HTTP API + operator UI (Python standard library only).

Run:  python -m chabagan.app.server            (port from config, or PORT env)
Two instances for the load balancer: PORT=8081 ... and PORT=8082 ...
"""
import json
import os
import re
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from chabagan.core.errors import DomainError
from chabagan.app.wiring import build, build_advanced, load_settings, ROOT
from chabagan.app import routes_advanced
from chabagan.app.auth import Auth

SETTINGS = load_settings()
SERVICE, STORE = build(SETTINGS)
ADV = build_advanced(STORE, SERVICE.settings)
INSTANCE = os.environ.get("INSTANCE_NAME", f"api-{os.getpid()}")
STATS = {"requests": 0, "errors": 0, "started": time.time()}

ROUTES = []
AUTH = Auth(STORE, os.environ.get("USERS_FILE", os.path.join(ROOT, "config", "users.json")), audit=ADV._event)


def route(method, pattern):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn))
        return fn
    return deco


@route("GET", "/api/health")
def health(m, body, q):
    return 200, {"status": "alive", "instance": INSTANCE}


@route("GET", "/api/ready")
def ready(m, body, q):
    """Readiness = the shared DB answers AND (in worker mode) a worker heartbeat is fresh."""
    try:
        STORE.ping()
    except Exception as e:
        return 503, {"ready": False, "instance": INSTANCE, "store": str(e)}
    mode = SERVICE.settings().get("execution_mode", "inline")
    out = {"ready": True, "instance": INSTANCE, "store": "ok", "execution_mode": mode}
    if mode == "worker":
        hb = ADV.meta.workers()
        age = min((time.time() - w["at"] for w in hb), default=None)
        out["worker_heartbeat_age_s"] = round(age, 1) if age is not None else None
        if age is None or age > SERVICE.settings()["meta"]["worker_stall_seconds"]:
            out.update(ready=False, reason="worker heartbeat missing or stale: actions would queue but not run")
            return 503, out
    return 200, out


@route("POST", "/api/auth/login")
def login(m, body, q):
    return AUTH.login(body)


@route("POST", "/api/auth/logout")
def logout(m, body, q):
    return 200, {"logged_out": True}   # handled in _handle (needs the header)


@route("GET", "/api/auth/me")
def me(m, body, q):
    return 200, {"user": body.get("actor"), "role": body.get("role")}


@route("GET", "/api/status")
def status(m, body, q):
    incs = STORE.list_incidents()
    return 200, {"instance": INSTANCE, "uptime_s": round(time.time() - STATS["started"]),
                 "requests": STATS["requests"], "errors": STATS["errors"],
                 "incidents": len(incs), "open": sum(1 for i in incs if i["status"] != "RESOLVED"),
                 "note": "platform status comes from its own store; it stays readable when the monitored service is down"}


@route("GET", "/api/scenarios")
def scenarios(m, body, q):
    return 200, SERVICE.list_scenarios()


@route("POST", r"/api/scenarios/(?P<sid>[A-Za-z0-9]+)/run")
def run(m, body, q):
    return 201, SERVICE.run_scenario(m["sid"], actor=body.get("actor", "operator"))


@route("GET", "/api/slo")
def get_slo(m, body, q):
    return 200, SERVICE.public_settings()


@route("PATCH", "/api/slo")
def patch_slo(m, body, q):
    return 200, SERVICE.update_settings(body, body.get("actor", "operator"))


@route("GET", "/api/services")
def services(m, body, q):
    return 200, SERVICE.services()


@route("GET", "/api/incidents")
def incidents(m, body, q):
    items = STORE.list_incidents()
    for key in ("severity", "status"):
        if q.get(key):
            items = [i for i in items if i.get(key) == q[key]]
    return 200, [{k: i.get(k) for k in ("id", "scenario", "scenario_title", "summary", "severity", "status",
                                        "created_at")} for i in items]


@route("GET", r"/api/incidents/(?P<iid>INC-\d+)")
def incident(m, body, q):
    return 200, SERVICE._load(m["iid"])


@route("PATCH", r"/api/incidents/(?P<iid>[^/]+)")
def patch_incident(m, body, q):
    return 200, SERVICE.change_severity(m["iid"], body)


@route("POST", r"/api/incidents/(?P<iid>[^/]+)/attribution")
def attribution(m, body, q):
    return 200, SERVICE.attribution_decision(m["iid"], body)


@route("POST", r"/api/incidents/(?P<iid>[^/]+)/approvals")
def approvals(m, body, q):
    return 200, SERVICE.approve(m["iid"], body)


@route("POST", r"/api/incidents/(?P<iid>[^/]+)/actions")
def actions(m, body, q):
    return 200, SERVICE.execute(m["iid"], body)


@route("POST", r"/api/incidents/(?P<iid>[^/]+)/verification")
def verification(m, body, q):
    return 200, SERVICE.verify(m["iid"], body)


@route("POST", r"/api/incidents/(?P<iid>[^/]+)/closure")
def closure(m, body, q):
    return 200, SERVICE.close(m["iid"], body)


@route("POST", r"/api/incidents/(?P<iid>[^/]+)/reopen")
def reopen(m, body, q):
    return 200, SERVICE.reopen(m["iid"], body)


@route("POST", r"/api/incidents/(?P<iid>[^/]+)/resume")
def resume(m, body, q):
    return 200, SERVICE.resume(m["iid"], body)


@route("GET", r"/api/history/(?P<eid>[^/]+)")
def history(m, body, q):
    return 200, SERVICE.history(m["eid"])


@route("GET", "/api/revisions")
def revisions(m, body, q):
    if not q.get("scenario"):
        return 422, {"error": "VALIDATION_ERROR", "message": "query parameter scenario is required",
                     "detail": "e.g. /api/revisions?scenario=A"}
    return 200, SERVICE.revisions(q["scenario"])


@route("POST", "/api/reset")
def reset(m, body, q):
    if body.get("confirm") != "RESET":
        return 422, {"error": "VALIDATION_ERROR", "message": "send {\"confirm\": \"RESET\"}", "detail": ""}
    STORE.reset_all()
    return 200, {"reset": True}


routes_advanced.register(route, ADV, STORE, SERVICE.settings, INSTANCE)

from chabagan.app.live import LiveControl  # noqa: E402
LIVECTL = LiveControl(ADV, STORE, SERVICE.settings, INSTANCE)


@route("GET", "/api/live/status")
def live_status(m, body, q):
    st = LIVECTL.status()
    st["watcher"] = STORE.get_doc("live", "watcher_last")
    return 200, st


@route("POST", "/api/live/inject")
def live_inject(m, body, q):
    r = LIVECTL.inject(body)
    return (409 if r.get("error") else 201), r


@route("POST", "/api/live/reset")
def live_reset(m, body, q):
    return 200, LIVECTL.reset(body)


class Handler(BaseHTTPRequestHandler):
    server_version = "ChaBaganOps/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{INSTANCE}] {self.address_string()} {fmt % args}\n")

    def _send(self, code, payload, ctype="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Instance", INSTANCE)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method):
        STATS["requests"] += 1
        path, _, qs = self.path.partition("?")
        q = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
        if method == "GET" and path in ("/", "/index.html", "/advanced", "/advanced.html"):
            page = "advanced.html" if path.startswith("/advanced") else "index.html"
            with open(os.path.join(ROOT, "web", page), "rb") as fh:
                return self._send(200, fh.read(), "text/html; charset=utf-8")
        if method == "GET" and path in ("/auth.js", "/motion.js"):
            with open(os.path.join(ROOT, "web", path[1:]), "rb") as fh:
                return self._send(200, fh.read(), "text/javascript; charset=utf-8")
        if method == "GET" and path == "/metrics":
            if "openmetrics" in (self.headers.get("Accept") or ""):
                return self._send(200, ADV.meta.prometheus_text(openmetrics=True).encode(),
                                  "application/openmetrics-text; version=1.0.0; charset=utf-8")
            return self._send(200, ADV.meta.prometheus_text().encode(), "text/plain; version=0.0.4")
        body = {}
        if method in ("POST", "PATCH"):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self._send(400, {"error": "BAD_JSON", "message": "body is not valid JSON", "detail": ""})
                if not isinstance(body, dict):
                    return self._send(422, {"error": "VALIDATION_ERROR", "message": "body must be a JSON object",
                                            "detail": ""})
        denied = AUTH.guard(method, path, self.headers, body)
        if denied:
            return self._send(*denied)
        if method == "POST" and path == "/api/auth/logout":
            return self._send(*AUTH.logout(self.headers))
        if method == "GET" and path == "/api/auth/me":
            s = AUTH.session(self.headers)
            return self._send(200, {"user": s["user"], "role": s["role"], "name": s["name"], "expires": s["expires"]})
        for m_, rx, fn in ROUTES:
            if m_ != method:
                continue
            mt = rx.match(path)
            if mt:
                try:
                    code, payload = fn(mt.groupdict(), body, q)
                    return self._send(code, payload)
                except DomainError as e:
                    STATS["errors"] += 1
                    return self._send(e.http_status, e.to_dict())
                except Exception as e:  # never crash the platform
                    STATS["errors"] += 1
                    traceback.print_exc()
                    return self._send(500, {"error": "INTERNAL", "message": str(e), "detail": "see server log"})
        return self._send(404, {"error": "NOT_FOUND", "message": f"no route {method} {path}", "detail": ""})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PATCH(self):
        self._handle("PATCH")


def _live_enabled():
    tb = SERVICE.settings().get("telemetry_backend", {})
    return os.environ.get("LIVE_WATCH", "") not in ("", "0") or "live" in (tb.get("preferred"), tb.get("metrics"))


def main():
    if _live_enabled():
        LIVECTL.start()
        print("live watcher started (real-time incidents)")
    host = os.environ.get("HOST", SETTINGS["server"]["host"])
    port = int(os.environ.get("PORT", SETTINGS["server"]["port"]))
    print(f"CHA-BAGAN OPS AI [{INSTANCE}] on http://{host}:{port}  reasoning={SETTINGS['reasoning']['adapter']}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
