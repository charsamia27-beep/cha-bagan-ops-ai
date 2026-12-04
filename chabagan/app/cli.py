"""Command line helper.

  python -m chabagan.app.cli inspect A      # what keys/values the fixture really has
  python -m chabagan.app.cli run A          # run the chain for one scenario, print a summary
  python -m chabagan.app.cli run-all        # A..H (and any other scenario files found)
  python -m chabagan.app.cli reset          # wipe the local database (demo reset)
"""
import json
import sys
from collections import Counter

from chabagan.app.wiring import build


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
    elif cmd == "reset":
        store.reset_all()
        print("database reset")
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
