# Demo script (3 minute) · CHA-BAGAN OPS AI

Age theke chalu: Docker stack, `$env:TELEMETRY_BACKEND="live"; python -m chabagan.app.server`, `python -m chabagan.app.simulator`.
Demo-r 5 minute age **Reset demo** chepe rakho (graph sobuj, badge "quiet").

| Somoy | Ki dekhabo | Ki bolbo |
|---|---|---|
| 0:00 | Login page | "Role browser theke ashe na. Server session theke ney. Guest approve korle 403." |
| 0:15 | Live tab: graph, map, impact | "Simulated traffic, kintu telemetry real: OpenTelemetry Collector → Prometheus, Loki, Tempo." |
| 0:30 | **Make the change in production** (ekbar) | "Ekjon engineer Git-e push korlo, Argo CD sync korlo. Amra platform ke kichui bolini." |
| 0:45 | Map lal, failed payments, ৳ at risk barche | "Business impact live: koto payment fail, koto taka jhuki-te, budget kotokkhon-e shesh." |
| 1:30 | Badge → ADV AWAITING_APPROVAL, MTTD | "Watcher nijei page korlo. Agent trace + log + change log mile thik commit dhorlo." |
| 1:45 | Open incident: Observe/Correlate/Attribute, ruled out | "Proti dabi-r evidence id ache. Onno change gulo keno bad, seta-o likha." |
| 2:00 | Plan STEP-01 "→ 1024", **Approve** | "Field-level revert PR. Autonomy L2, tai manush approve kore. Saga: PR → CI → merge → sync → verify." |
| 2:20 | Ask the commander | "LLM shudhu ei incident-er evidence theke uttor dey; guardrail input/output/policy check kore." |
| 2:40 | RESOLVED, MTTR | "Prometheus mepe dekhlo error SLO-r niche. Ekhane RESOLVED, kono simulated verdict na." |

Backup: kichu bhenge gele scenario **I** (fixture) chalao, ba recorded video.

## Viva-te jodi jiggesh kore
* **Simulated ki?** Traffic generator ar cluster state (real Kubernetes nai). Telemetry pipeline, detection, attribution, Git, verification real.
* **Bhul commit dhore felle?** Guardrail evidence-less proposal reject kore; L2-te manush approve chara kichu merge hoy na; kill switch ache.
* **Live-e ki shikhechi?** 4 ta bug ber hoyeche shudhu real stack chaliye (EVIDENCE.md "Measured"), proti ta test diye dhora.
