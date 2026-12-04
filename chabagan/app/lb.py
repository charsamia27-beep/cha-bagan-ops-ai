"""PERSON 4 - tiny round-robin load balancer for machines without nginx/docker.
Same job as stack/lb/nginx.conf: :8080 -> api-1 :8001, api-2 :8002, with health-based failover.

Run:  python -m chabagan.app.lb   (LB_PORT=8080 UPSTREAMS=127.0.0.1:8001,127.0.0.1:8002)
"""
import itertools
import os
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAMS = os.environ.get("UPSTREAMS", "127.0.0.1:8001,127.0.0.1:8002").split(",")
_rr = itertools.cycle(range(len(UPSTREAMS)))


class LB(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write(f"[lb] {fmt % args}\n")

    def _proxy(self, method):
        body = None
        if method in ("POST", "PATCH"):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
        start = next(_rr)
        for k in range(len(UPSTREAMS)):          # try each upstream once: failover
            up = UPSTREAMS[(start + k) % len(UPSTREAMS)]
            fwd = {"Content-Type": self.headers.get("Content-Type", "application/json")}
            if self.headers.get("Authorization"):
                fwd["Authorization"] = self.headers["Authorization"]   # sessions live in the shared DB
            req = urllib.request.Request(f"http://{up}{self.path}", data=body, method=method, headers=fwd)
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    data, code, ctype, inst = r.read(), r.status, r.headers.get("Content-Type"), r.headers.get("X-Instance", up)
            except urllib.error.HTTPError as e:
                data, code, ctype, inst = e.read(), e.code, e.headers.get("Content-Type"), e.headers.get("X-Instance", up)
            except Exception:
                continue
            self.send_response(code)
            self.send_header("Content-Type", ctype or "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Instance", inst or up)
            self.send_header("X-Upstream", up)
            self.end_headers()
            self.wfile.write(data)
            return
        msg = b'{"error":"NO_UPSTREAM","message":"all API instances are down"}'
        self.send_response(502)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(msg)))
        self.end_headers()
        self.wfile.write(msg)

    def do_GET(self):
        self._proxy("GET")

    def do_POST(self):
        self._proxy("POST")

    def do_PATCH(self):
        self._proxy("PATCH")


def main():
    port = int(os.environ.get("LB_PORT", "8080"))
    print(f"load balancer :{port} -> {UPSTREAMS}")
    ThreadingHTTPServer(("0.0.0.0", port), LB).serve_forever()


if __name__ == "__main__":
    main()
