#!/usr/bin/env python3
"""Quick diagnosis of the live stack (v2): short, counted answers."""
import json
import time
import urllib.parse
import urllib.request

C, P, L, T = "http://localhost:4318", "http://localhost:9090", "http://localhost:3100", "http://localhost:3200"


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"HTTP": e.code, "body": e.read().decode()[:160]}
    except Exception as e:
        return {"ERR": str(e)[:160]}


def post(url, body):
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code} {e.read().decode()[:200]}"
    except Exception as e:
        return f"ERR {str(e)[:150]}"


def loki_count(q, lo, hi):
    d = get(f"{L}/loki/api/v1/query_range?query={urllib.parse.quote(q)}&start={lo}&end={hi}&limit=100")
    if "data" not in d:
        return d
    res = d["data"]["result"]
    return {"lines": sum(len(s["values"]) for s in res), "first_stream_labels": list(res[0]["stream"].keys())[:12] if res else []}


now = time.time_ns()
res = {"attributes": [{"key": "service.name", "value": {"stringValue": "debug-svc"}},
                      {"key": "chabagan.scenario", "value": {"stringValue": "DEBUG"}}]}
rec = lambda t, b: {"resourceLogs": [{"resource": res, "scopeLogs": [{"scope": {}, "logRecords": [
    {"timeUnixNano": str(t), "severityText": "ERROR", "body": {"stringValue": b}}]}]}]}
old = 1796240400 * 10**9
print("A send now/old log :", post(C + "/v1/logs", rec(now, "debug now")), post(C + "/v1/logs", rec(old, "debug old")))
time.sleep(8)
H = 3600 * 10**9
print("B loki debug NOW   :", loki_count('{service_name="debug-svc"}', now - H, now + 60 * 10**9))
print("C loki debug OLD   :", loki_count('{service_name="debug-svc"}', old - H, old + H))
print("D loki any, I time :", loki_count('{service_name=~".+"}', old - 2 * H, old + 2 * H))
print("E loki I filter    :", loki_count('{service_name=~".+"} | chabagan_scenario="I"', old - 2 * H, old + 2 * H))
n = int(time.time())
s = get(f"{T}/api/search?limit=50")
print("F tempo no range   :", len(s.get("traces", [])) if "traces" in s else s)
s = get(f"{T}/api/search?start={n - 6 * 3600}&end={n + 600}&limit=50")
print("G tempo 6h range   :", len(s.get("traces", [])) if "traces" in s else s,
      [(t.get("traceID", "")[:8], t.get("startTimeUnixNano", "")[:10]) for t in s.get("traces", [])[:3]])
t = get(f"{T}/api/traces/1bacb788f6226855f8add2be5ced19b3")
print("H tempo trace by id:", ("batches=%d" % len(t.get("batches", []))) if "batches" in t else t)
print("I now epoch        :", n)
