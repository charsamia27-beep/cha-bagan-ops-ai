"""Command line helper.

  python -m chabagan.app.cli inspect A      # what keys/values the fixture really has
  python -m chabagan.app.cli run A          # run the chain for one scenario, print a summary
  python -m chabagan.app.cli run-all        # A..H (and any other scenario files found)
  python -m chabagan.app.cli reset          # wipe the local database (demo reset)
  python -m chabagan.app.cli adv-all        # Part II: run the agent on I..Q + variants, then scenario R
"""
import json
import sys
from collections import Counter

from chabagan.app.wiring import build, build_advanced


def adv_all(svc, store):
    adv = build_advanced(store, svc.settings)
    print(f"{'scenario':24s} {'status':18s} {'sev':12s} {'attribution':24s} mechanism / top cause")
    for sc in adv.list_scenarios():
        if sc["id"] == "LIVE":          # the real-time scenario needs the Docker stack + simulator
            continue
        d = adv.run(sc["id"])
        a = d.get("attribute") or {}
        top = (a.get("candidates") or [{}])[0]
        cause = (f"{top.get('object')} {top.get('field', '')}".strip() if top else "") or (a.get("dependency") or {}).get("name", "")
        print(f"{sc['id']:24s} {d['status']:18s} {str(d.get('severity')):12s} {str(a.get('status')):24s} "
              f"{a.get('mechanism')} | {cause}")
    r = adv.replay_faults({"actor": "cli"})
    ok = sum(x["match"] for x in r["fault_replay"]["rows"])
    print(f"{'R (fault replay)':24s} {r['status']:18s} {ok}/{len(r['fault_replay']['rows'])} rejected by the expected guardrail")


def inspect(svc, sid):
    scn, raw, source = svc.telemetry.load_scenario(sid)
    data = json.loads(raw)
    print(f"file: {source}")
    print("top-level keys:", sorted(data.keys()))
    print("context keys:", sorted((data.get("context") or {}).keys()))
    print("context (normalised):", json.dumps({k: v for k, v in scn["context"].items() if k != "raw"}, indent=1, default=str)[:3000])
    print("request columns:", (data.get("request_observations") or {}).get("columns"))
    print("requests:", len(scn["requests"]), "outcomes:", Counter(r["outcome"] for r in scn["requests"]).most_common(5))
    for key in ("metric_series", "log_lines", "trace_spans", "config_revisions"):
        items = data.get(key) or []
        print(f"\n{key}: {len(items)}")
        for it in items[:6]:
            print("  ", json.dumps(it, default=str)[:300])


def summary(inc):
    ind, lad = inc["indicator"], inc["ladder"]
    a = inc.get("attribution") or {}
    c = a.get("cause") or {}
    print(f"\n=== {inc['id']} scenario {inc['scenario']} -> status {inc['status']}  severity {inc.get('severity')}")
    print(f"  raw error {ind['raw_error_rate']:.2%}  user-visible {ind['error_rate']:.2%}  "
          f"burn {lad['single_window_burn']:.1f}x  tiers fired {lad['fired_tiers']}")
    for e in ind["exclusions"]:
        print(f"  exclusion {e['rule']:16s} removed {e['removed']:6d}  error without it {e['error_rate_without_this_exclusion']:.2%}")
    print(f"  mode {a.get('mode')}  attribution {a.get('status')}  "
          f"cause {c.get('object')} {c.get('field')} {c.get('previous_value')}->{c.get('current_value')} {c.get('change_event')}")
    if a.get("missing"):
        print("  missing:", a["missing"])
    for act in (inc.get("plan") or {}).get("actions", []):
        ev = inc["plan"]["evaluations"][act["id"]]
        print(f"  plan {act['id']} {act['ladder_level']:10s} {act['target']:35s} -> {ev['decision']}")
        for v in ev["blocking"]:
            print(f"       [{v['guard']}] {v['reason']}")
    print(f"  severity reason: {inc.get('severity_reason')}")


def main(argv):
    svc, store = build()
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return
    cmd = argv[0]
    if cmd == "inspect":
        inspect(svc, argv[1])
    elif cmd == "run":
        summary(svc.run_scenario(argv[1]))
    elif cmd == "run-all":
        for s in svc.list_scenarios():
            summary(svc.run_scenario(s["id"]))
    elif cmd == "adv-all":
        adv_all(svc, store)
    elif cmd == "reset":
        store.reset_all()
        print("database reset")
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
