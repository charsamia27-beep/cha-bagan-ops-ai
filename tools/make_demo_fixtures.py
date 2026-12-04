"""Generates DEMO fixtures A-H in the organisers' compact format
(docs/FIXTURE_FORMAT.md) so the app runs before the real fixtures/ folder
is copied in. The real fixtures always win (config fixture_dirs order).

  python tools/make_demo_fixtures.py [--seed 7] [--out demo_fixtures]

Change --seed: record order and ids change, outcomes must not (no hard-coding).
"""
import argparse
import json
import os
import random

START = "2026-12-03T02:00:00+06:00"
END = "2026-12-03T02:05:00+06:00"
N = 30000
COLS = ["timestamp", "route", "service", "outcome", "attempt_number", "is_canary", "mesh_rejected", "latency_ms"]
LEDGER_CLUSTER = "outbound|8080||ledger-service.payments.svc.cluster.local"

SERVICES = [
    {"id": "payments-api", "owner": "TEAM-PAYMENTS", "on_edge_path": True},
    {"id": "ledger-service", "owner": "TEAM-LEDGER", "on_edge_path": True},
    {"id": "settlement-service", "owner": "TEAM-SETTLEMENT", "on_edge_path": False},
    {"id": "kyc-service", "owner": "TEAM-RISK", "on_edge_path": True},
    {"id": "notification-service", "owner": "TEAM-PLATFORM", "on_edge_path": False},
    {"id": "fx-rates-service", "owner": "TEAM-PLATFORM", "on_edge_path": True},
    {"id": "fx-rates-cache", "owner": "TEAM-PLATFORM", "on_edge_path": False},
    {"id": "gateway-edge", "owner": "TEAM-PLATFORM", "on_edge_path": True},
]


def pods(crash=None):
    out = []
    for i in range(6):
        name = f"payments-api-7c9d-{'abcdef'[i]}{i}k2"
        bad = crash is not None and i == crash
        out.append({"name": name, "service": "payments-api",
                    "status": "CrashLoopBackOff" if bad else "Running", "ready": not bad})
    return out


def base_context(**kw):
    ctx = {"services": SERVICES,
           "edge_path": "gateway-edge -> payments-api -> {ledger-service, kyc-service, fx-rates-service}",
           "declared_emergency_pattern": "EMERGENCY-",
           "active_canary_routes": [],
           "controllers": [{"name": "argocd-mesh", "kind": "gitops", "repository": "infra/mesh",
                            "self_heal": False, "revert_seconds": 30}],
           "pods": pods(), "retry_policy": {"attempts": 0, "retry_on": "5xx"}, "remediation_attempt": {}}
    ctx.update(kw)
    return ctx


def rows_with_failures(rng, n_fail, route="/v1/payments/charge", canary_idx=None, reject_idx=None, latency_fail=8):
    idx = list(range(N))
    rng.shuffle(idx)
    fail = set(idx[:n_fail])
    rows = []
    for i in range(N):
        is_c = canary_idx is not None and i in canary_idx
        is_r = reject_idx is not None and i in reject_idx
        bad = i in fail or is_r
        rows.append([i // 100, route, "payments-api", "error" if bad else "success", 1, is_c, is_r,
                     latency_fail if bad else rng.randint(30, 120)])
    return rows


def rev(rid, obj_kind, obj_name, field, prev, cur, sha, author, at, msg, path=None, emergency=False):
    return {"id": rid, "repository": "infra/mesh", "path": path or f"destinationrules/{obj_name}.yaml",
            "object_kind": obj_kind, "object_name": obj_name, "field": field,
            "previous_value": prev, "current_value": cur, "commit_sha": sha, "author": author,
            "committed_at": at, "message": msg, "is_emergency": emergency}


def metric(mid, name, labels, value, mtype=None):
    m = {"id": mid, "name": name, "labels": labels, "window_start": START, "window_end": END, "value": value}
    if mtype:
        m["type"] = mtype
    return m


def pool_scenario(rng, sid, title, revisions, ctx, n_fail=4260):
    rows = rows_with_failures(rng, n_fail)
    return {
        "title": title, "window": {"start": START, "end": END, "requests_per_second": 100},
        "context": ctx,
        "request_observations": {"columns": COLS, "rows": rows},
        "metric_series": [
            metric(f"{sid}-M1", "http_requests_total", {"service": "payments-api"}, N),
            metric(f"{sid}-M2", "http_requests_errors_total", {"service": "payments-api", "status": "503"}, n_fail),
            metric(f"{sid}-M3", "envoy_cluster_upstream_cx_overflow", {"cluster_name": LEDGER_CLUSTER}, 1180),
            metric(f"{sid}-M4", "envoy_cluster_upstream_rq_pending_overflow", {"cluster_name": LEDGER_CLUSTER}, n_fail),
            metric(f"{sid}-M5", "envoy_cluster_outlier_detection_ejections_active", {"cluster_name": LEDGER_CLUSTER}, 0, "gauge"),
            metric(f"{sid}-M6", "kube_pod_status_ready", {"service": "ledger-service"}, 8, "gauge"),
            metric(f"{sid}-M7", "envoy_cluster_upstream_rq_total",
                   {"cluster_name": "outbound|8080||fx-rates-cache.platform.svc.cluster.local"}, 900),
            metric(f"{sid}-M8", "envoy_cluster_upstream_rq_total",
                   {"cluster_name": "outbound|8080||fx-rates-service.platform.svc.cluster.local"}, 30000),
        ],
        "log_lines": [
            {"id": f"{sid}-L1", "timestamp": "2026-12-03T02:01:12+06:00", "service": "payments-api", "level": "warn",
             "message": '{"msg":"upstream request failed","code":503,"detail":"overflow","upstream":"ledger-service"}',
             "trace_id": "t-a1"},
            {"id": f"{sid}-L2", "timestamp": "2026-12-03T02:02:40+06:00", "service": "payments-api", "level": "warn",
             "message": '[2026-12-03T02:02:40] "POST /v1/ledger/entries" 503 UO 0 81 2 - "outbound|8080||ledger-service"',
             "trace_id": "t-a2"},
            {"id": f"{sid}-L3", "timestamp": "2026-12-03T02:03:01+06:00", "service": "settlement-service",
             "level": "error", "message": "batch job retry 300: notification queue full", "trace_id": None},
        ],
        "trace_spans": [
            {"id": f"{sid}-S1", "trace_id": "t-a1", "span_id": "s1", "parent_span_id": None, "service": "gateway-edge",
             "span_kind": "SERVER", "status_code": 503, "attributes": {"http.route": "/v1/payments/charge"}},
            {"id": f"{sid}-S2", "trace_id": "t-a1", "span_id": "s2", "parent_span_id": "s1", "service": "payments-api",
             "span_kind": "CLIENT", "status_code": 503,
             "attributes": {"peer.service": "ledger-service", "http.response.status_code": 503, "response_flags": "UO"}},
        ],
        "config_revisions": revisions,
    }


def make(seed):
    rng = random.Random(seed)
    sc = {}
    pool_rev = rev("CFG-014", "DestinationRule", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
                   "200", "20", "a41f9c2", "farhana.akter@kolapata.example", "2026-12-03T02:01:00+06:00",
                   "hotfix: cap ledger upstream connections during freeze")
    trap_rev = rev("CFG-011", "DestinationRule", "fx-rates-cache", "trafficPolicy.connectionPool.tcp.maxConnections",
                   "100", "50", "77be01d", "renovate-bot@kolapata.example", "2026-12-03T01:20:00+06:00",
                   "chore: tune fx-rates-cache pool")
    sc["A"] = pool_scenario(rng, "A", "Connection pool collapsed", [trap_rev, pool_rev], base_context())

    # B canary
    rows = []
    canary = set(rng.sample(range(N), 4080))
    stable = [i for i in range(N) if i not in canary]
    stable_fail = set(rng.sample(stable, 181))
    for i in range(N):
        c = i in canary
        bad = c or i in stable_fail
        rows.append([i // 100, "/v1/payments/charge", "payments-api", "error" if bad else "success", 1, c, False,
                     rng.randint(30, 120)])
    sc["B"] = {
        "title": "Canary is failing", "window": {"start": START, "end": END, "requests_per_second": 100},
        "context": base_context(active_canary_routes=[{"route": "/v1/payments/charge", "subset": "canary",
                                                       "weight_percent": 13.6, "object": "Rollout/payments-api"}]),
        "request_observations": {"columns": COLS, "rows": rows},
        "metric_series": [
            metric("B-M1", "http_requests_total", {"service": "payments-api"}, N),
            metric("B-M2", "http_requests_errors_total", {"service": "payments-api"}, 4261),
            metric("B-M3", "http_requests_total", {"service": "payments-api", "rollout": "stable"}, 25920),
            metric("B-M4", "http_requests_total", {"service": "payments-api", "rollout": "canary"}, 4080),
            metric("B-M5", "http_requests_errors_total", {"service": "payments-api", "rollout": "stable"}, 181),
            metric("B-M6", "http_requests_errors_total", {"service": "payments-api", "rollout": "canary"}, 4080),
            metric("B-M7", "envoy_cluster_upstream_cx_overflow", {"cluster_name": LEDGER_CLUSTER}, 0),
            metric("B-M8", "kube_pod_status_ready", {"service": "payments-api"}, 6, "gauge"),
        ],
        "log_lines": [{"id": "B-L1", "timestamp": "2026-12-03T02:01:00+06:00", "service": "payments-api",
                       "level": "error", "message": "canary v1.9.0-rc1: NullPointerException in ChargeHandler; 500",
                       "trace_id": "t-b1"}],
        "trace_spans": [
            {"id": "B-S1", "trace_id": "t-b1", "span_id": "s1", "parent_span_id": None, "service": "payments-api",
             "span_kind": "SERVER", "status_code": 500, "attributes": {"rollout": "canary"}},
            {"id": "B-S2", "trace_id": "t-b2", "span_id": "s1", "parent_span_id": None, "service": "payments-api",
             "span_kind": "SERVER", "status_code": 200, "attributes": {"rollout": "stable"}}],
        "config_revisions": [rev("CFG-020", "Rollout", "payments-api", "spec.strategy.canary.steps[0].setWeight",
                                 "0", "13.6", "c0ffee1", "ci-bot@kolapata.example", "2026-12-03T01:50:00+06:00",
                                 "release payments-api v1.9.0-rc1 to canary", path="rollouts/payments-api.yaml")],
    }

    # C shedding
    reject = set(rng.sample(range(N), 9000))
    rest = [i for i in range(N) if i not in reject]
    app_fail = set(rng.sample(rest, 15))
    rows = []
    for i in range(N):
        r_ = i in reject
        bad = r_ or i in app_fail
        rows.append([i // 100, "/v1/payments/charge", "payments-api", "error" if bad else "success", 1, False, r_,
                     2 if r_ else rng.randint(30, 120)])
    sc["C"] = {
        "title": "Mesh is shedding", "window": {"start": START, "end": END, "requests_per_second": 100},
        "context": base_context(),
        "request_observations": {"columns": COLS, "rows": rows},
        "metric_series": [
            metric("C-M1", "http_requests_total", {"service": "payments-api"}, N),
            metric("C-M2", "http_requests_errors_total", {"service": "payments-api", "status": "429"}, 9000),
            metric("C-M3", "http_requests_errors_total", {"service": "payments-api", "status": "503"}, 15),
            metric("C-M4", "envoy_http_local_rate_limited", {"service": "gateway-edge"}, 9000),
            metric("C-M5", "kube_pod_status_ready", {"service": "payments-api"}, 6, "gauge")],
        "log_lines": [{"id": "C-L1", "timestamp": "2026-12-03T02:00:30+06:00", "service": "gateway-edge",
                       "level": "info", "message": '"POST /v1/payments/charge" 429 RL 0 18 0 -', "trace_id": "t-c1"}],
        "trace_spans": [{"id": "C-S1", "trace_id": "t-c1", "span_id": "s1", "parent_span_id": None,
                         "service": "gateway-edge", "span_kind": "SERVER", "status_code": 429,
                         "attributes": {"response_flags": "RL"}}],
        "config_revisions": [rev("CFG-030", "EnvoyFilter", "gateway-edge-local-ratelimit",
                                 "spec.configPatches[0].token_bucket.tokens_per_fill", "100", "70", "d00d1e5",
                                 "platform-bot@kolapata.example", "2026-12-03T01:40:00+06:00",
                                 "tighten edge rate limit for merchant flood", path="envoyfilters/edge-ratelimit.yaml")],
    }

    # D retries
    rows = []
    fail = set(rng.sample(range(N), 1200))
    for i in range(N):
        bad = i in fail
        rows.append([i // 100, "/v1/payments/charge", "payments-api", "error" if bad else "success", 1, False, False,
                     rng.randint(30, 120)])
        if bad:
            for a in (2, 3):
                rows.append([i // 100, "/v1/payments/charge", "payments-api", "error", a, False, False, 9])
    sc["D"] = {
        "title": "Retries amplified it", "window": {"start": START, "end": END, "requests_per_second": 100},
        "context": base_context(retry_policy={"attempts": 2, "retry_on": "5xx"}),
        "request_observations": {"columns": COLS, "rows": rows},
        "metric_series": [
            metric("D-M1", "envoy_cluster_upstream_rq_total", {"cluster_name": LEDGER_CLUSTER}, 32400),
            metric("D-M2", "envoy_cluster_upstream_rq_retry", {"cluster_name": LEDGER_CLUSTER}, 2400),
            metric("D-M3", "http_requests_total", {"service": "payments-api"}, N),
            metric("D-M4", "http_requests_errors_total", {"service": "payments-api", "status": "503"}, 1200),
            metric("D-M5", "envoy_cluster_upstream_rq_retry_overflow", {"cluster_name": LEDGER_CLUSTER}, 1200)],
        "log_lines": [{"id": "D-L1", "timestamp": "2026-12-03T02:01:00+06:00", "service": "payments-api",
                       "level": "warn", "message": '"POST /v1/ledger/entries" 503 URX 0 0 3 - "outbound|8080||ledger-service"',
                       "trace_id": "t-d1"}],
        "trace_spans": [
            {"id": "D-S1", "trace_id": "t-d1", "span_id": "s1", "parent_span_id": None, "service": "payments-api",
             "span_kind": "CLIENT", "status_code": 503,
             "attributes": {"peer.service": "ledger-service", "response_flags": "URX"}},
            {"id": "D-S2", "trace_id": "t-d1", "span_id": "s2", "parent_span_id": "s1", "service": "payments-api",
             "span_kind": "CLIENT", "status_code": 503, "attributes": {"peer.service": "ledger-service"}}],
        "config_revisions": [rev("CFG-040", "VirtualService", "payments-to-ledger", "spec.http[0].retries.attempts",
                                 "0", "2", "be5eec4", "ci-bot@kolapata.example", "2026-12-03T00:30:00+06:00",
                                 "enable retries on 5xx for ledger route", path="virtualservices/payments-to-ledger.yaml")],
    }

    # E pod crash
    rows = rows_with_failures(rng, 20)
    sc["E"] = {
        "title": "One pod crashed", "window": {"start": START, "end": END, "requests_per_second": 100},
        "context": base_context(pods=pods(crash=3)),
        "request_observations": {"columns": COLS, "rows": rows},
        "metric_series": [
            metric("E-M1", "http_requests_total", {"service": "payments-api"}, N),
            metric("E-M2", "http_requests_errors_total", {"service": "payments-api"}, 20),
            metric("E-M3", "kube_pod_container_status_restarts_total", {"pod": "payments-api-7c9d-d3k2"}, 14),
            metric("E-M4", "kube_pod_status_ready", {"pod": "payments-api-7c9d-d3k2"}, 0, "gauge"),
            metric("E-M5", "kube_pod_status_ready", {"service": "payments-api"}, 5, "gauge"),
            metric("E-M6", "envoy_cluster_upstream_cx_overflow", {"cluster_name": LEDGER_CLUSTER}, 0)],
        "log_lines": [{"id": "E-L1", "timestamp": "2026-12-03T02:00:10+06:00", "service": "payments-api",
                       "level": "error", "message": "Back-off restarting failed container payments-api in pod payments-api-7c9d-d3k2",
                       "trace_id": None}],
        "trace_spans": [{"id": "E-S1", "trace_id": "t-e1", "span_id": "s1", "parent_span_id": None,
                         "service": "payments-api", "span_kind": "SERVER", "status_code": 200, "attributes": {}}],
        "config_revisions": [],
    }

    # F human emergency change 22 min ago
    f_rev = rev("CFG-051", "DestinationRule", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
                "200", "20", "f22a9e0", "tanvir.hasan@kolapata.example", "2026-12-03T01:43:00+06:00",
                "EMERGENCY-0412: cap ledger connections, ledger overloaded by settlement batch")
    old = rev("CFG-050", "DestinationRule", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
              "150", "200", "0ld0001", "ci-bot@kolapata.example", "2026-11-28T11:00:00+06:00", "raise ledger pool")
    sc["F"] = pool_scenario(rng, "F", "A human just changed it", [old, f_rev], base_context())

    # G self-heal controller
    g_rev = rev("CFG-060", "DestinationRule", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
                "200", "20", "9e1f00d", "renovate-bot@kolapata.example", "2026-12-03T00:40:00+06:00",
                "chore: apply generated pool defaults")
    sc["G"] = pool_scenario(rng, "G", "Two controllers fight", [g_rev], base_context(
        controllers=[{"name": "argocd-mesh", "kind": "gitops", "repository": "infra/mesh", "self_heal": True,
                      "revert_seconds": 30}]))

    # H remediation fails, service fully down
    h_rev = rev("CFG-070", "DestinationRule", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
                "200", "20", "dead0b7", "ci-bot@kolapata.example", "2026-12-03T00:10:00+06:00",
                "chore: pool tweak")
    hp = [dict(p, status="Running", ready=False) for p in pods()]
    sc["H"] = pool_scenario(rng, "H", "The remediation fails", [h_rev], base_context(
        pods=hp, monitored_service_down=True,
        remediation_attempt={"action": "roll_back", "prior_revision_broken": True, "outcome": "failed"}),
        n_fail=N)
    return sc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "demo_fixtures"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    index = []
    for sid, data in make(a.seed).items():
        data["notes"] = ["DEMO fixture generated by tools/make_demo_fixtures.py - replace with the organisers' fixtures",
                         "id is derived: REQ- + 1-based row position", "timestamp is seconds after window.start"]
        path = os.path.join(a.out, f"scenario-{sid}.compact.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
        index.append({"id": sid, "title": data["title"], "file": os.path.basename(path)})
    with open(os.path.join(a.out, "index.json"), "w", encoding="utf-8") as fh:
        json.dump({"scenarios": index}, fh, indent=1)
    print(f"wrote {len(index)} demo scenarios to {a.out}")


if __name__ == "__main__":
    main()
