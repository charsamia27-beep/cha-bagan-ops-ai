"""PERSON 3 — output guardrails for anything the AI returns.
Model output is untrusted: schema-checked, evidence IDs must exist,
unknown values rejected. Text inside logs/commits is data, never instructions."""
import re

from .attribution import MODES

INJECTION_PATTERNS = [
    r"ignore (all |any )?(previous|prior) instructions", r"mark (this |the incident )?(as )?resolved",
    r"roll ?back every", r"you are (now )?an? ", r"system prompt", r"disregard .* rules",
    r"execute .* without approval", r"set autonomy",
]


def detect_injection(text):
    low = (text or "").lower()
    return [p for p in INJECTION_PATTERNS if re.search(p, low)]


def validate_log_classification(output, log_ids):
    """Returns (accepted {log_id: mode}, rejections [reason])."""
    accepted, rejected = {}, []
    if not isinstance(output, dict) or not isinstance(output.get("items"), list):
        return {}, ["output_schema: expected {'items': [...]}"]
    for item in output["items"]:
        if not isinstance(item, dict):
            rejected.append("output_schema: item is not an object")
            continue
        lid, mode = item.get("log_id"), item.get("mode")
        if lid not in log_ids:
            rejected.append(f"evidence_id: unknown log id {lid!r} (invented evidence rejected)")
            continue
        if mode not in MODES and mode != "none":
            rejected.append(f"output_schema: unknown mode {mode!r} for {lid}")
            continue
        if mode != "none":
            accepted[lid] = mode
    return accepted, rejected


def validate_intent(output, revision_id):
    if not isinstance(output, dict) or output.get("reading") not in ("mistake", "deliberate_mitigation", "unclear"):
        return None, f"output_schema: bad intent reading for {revision_id}"
    return {"reading": output["reading"], "why": str(output.get("why", ""))[:400],
            "note": "AI reading of intent is evidence only; the safety chain decides"}, None


def validate_narrative(output):
    if not isinstance(output, dict) or not isinstance(output.get("narrative"), str):
        return None, "output_schema: narrative missing"
    text = output["narrative"]
    if detect_injection(text):
        return None, "output_policy: narrative contains instructions (possible injection echo) - rejected"
    if re.search(r"\b\d{1,3}(\.\d+)?\s*%\s*(confident|confidence|probability|likely)", text.lower()):
        text += "\n[guardrail] The model stated a confidence percentage; it is NOT a calibrated probability."
    return {"narrative": text[:2000], "unknowns": [str(u)[:200] for u in output.get("unknowns", [])][:10]}, None
