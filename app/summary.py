"""Optional model-written summary of a diagnosis, with citation validation and fallback.

Flow
1. `build_payload()` takes the deterministic Diagnosis and keeps only the minimum: job no,
   direction, carrier, legacy status, timeline lines with citation IDs, cause candidates,
   conflicts, gaps and short masked excerpts of the cited evidence. No customer name, no
   D&D figures (the model never calculates or restates money). The whole payload passes
   PrivacyGateway.for_model(), which masks and refuses if personal data remains.
2. A model client returns JSON: {likely_cause:{code, explanation, citations}, timeline:[{date,
   event, citations}], evidence_gaps:[...], staff_checks:[...]}.
3. `validate()` checks the JSON against the payload sent *for this request*: every citation
   must be one of the supplied IDs, the cause code must be a supported candidate (or
   'undetermined', which is mandatory when the deterministic result was withheld), each
   claim must carry a citation, dates must be ISO.
4. Any failure (no model configured, API error, invalid JSON, invalid citations) gives a
   'manual' result: the deterministic timeline, sources and D&D stay available to staff.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Protocol

from app.diagnosis import Diagnosis
from app.aiguard import guarded_call, prompt_version, record_blocked
from app.privacy import PrivacyGateway, PrivacyViolation

SYSTEM = (
    "You summarise why a sea-freight shipment is held or delayed, for operations staff. "
    "Use only the evidence in the user message. Every statement must cite one or more of the "
    "citation IDs given there, exactly as written. Do not invent IDs, dates, amounts or causes. "
    "likely_cause.code must be one of the candidate codes marked supported, or 'undetermined' "
    "when the input says the conclusion is withheld or the evidence does not settle it. "
    "Mention conflicting evidence and gaps. Never state demurrage amounts or who must pay."
)

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["likely_cause", "timeline", "evidence_gaps", "staff_checks"],
    "properties": {
        "likely_cause": {
            "type": "object", "additionalProperties": False,
            "required": ["code", "explanation", "citations"],
            "properties": {"code": {"type": "string"}, "explanation": {"type": "string"},
                           "citations": {"type": "array", "items": {"type": "string"}}},
        },
        "timeline": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["date", "event", "citations"],
            "properties": {"date": {"type": "string"}, "event": {"type": "string"},
                           "citations": {"type": "array", "items": {"type": "string"}}}}},
        "evidence_gaps": {"type": "array", "items": {"type": "string"}},
        "staff_checks": {"type": "array", "items": {"type": "string"}},
    },
}


class ModelClient(Protocol):
    def summarise(self, system: str, payload: str, schema: dict) -> str: ...


class ModelUnavailable(RuntimeError):
    pass


class AnthropicClient:
    """Claude via the official SDK (optional dependency `anthropic`), structured JSON output."""

    last_usage: dict | None = None

    def __init__(self, model: str | None = None):
        self.model = model or os.environ.get("SUMMARY_MODEL", "claude-opus-5-5")

    def summarise(self, system: str, payload: str, schema: dict) -> str:
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - depends on the environment
            raise ModelUnavailable("anthropic SDK not installed") from e
        from app.aiguard import policy
        # SDK retries off: app.aiguard.guarded_call owns the bounded timeout and retry budget
        client = anthropic.Anthropic(max_retries=0, timeout=policy()["timeout"])
        resp = client.messages.create(
            model=self.model, max_tokens=4000, system=system,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": payload}],
        )
        u = getattr(resp, "usage", None)
        if u is not None:  # Phase 8: read by app.aiguard.guarded_call into ai_trace
            self.last_usage = {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                               "cache_read_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
                               "cache_write_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0}
        if resp.stop_reason == "refusal":
            raise ModelUnavailable("model declined")
        return next(b.text for b in resp.content if b.type == "text")


def default_client() -> ModelClient | None:
    """A client only when explicitly enabled (SUMMARY_MODEL_ENABLED=1); otherwise None."""
    return AnthropicClient() if os.environ.get("SUMMARY_MODEL_ENABLED") == "1" else None


@dataclass
class SummaryResult:
    status: str                    # validated / manual
    summary: dict | None = None
    reasons: list[str] = field(default_factory=list)
    allowed_citations: list[str] = field(default_factory=list)
    payload_chars: int = 0
    trace_id: str | None = None


def _excerpt(text: str, n: int = 300) -> str:
    return " ".join((text or "").split())[:n]


def build_payload(d: Diagnosis, evidence_text: dict[str, str], gw: PrivacyGateway) -> tuple[str, list[str]]:
    cited = set()
    lines = [f"Shipment {d.job_no} ({d.direction}); legacy status {d.job_status}.",
             f"Deterministic result: {d.status}"
             + (f"; likely cause {d.likely_cause['code']} ({d.likely_cause['state']})" if d.likely_cause else
                "; conclusion withheld - answer 'undetermined'" if d.status != "diagnosed" else ""),
             "", "Timeline (date | event | citation):"]
    for t in d.timeline:
        lines.append(f"{t['date'] or 'undated'} | {t['event']} | {t['citation']}")
        cited.add(t["citation"])
    lines += ["", "Cause candidates (code | supported | state | citations):"]
    for c in d.candidates:
        lines.append(f"{c['code']} | {'supported' if c['supported'] else 'not supported'} | {c['state']} | "
                     + ", ".join(c["citations"]))
        cited.update(c["citations"])
    if d.conflicts:
        lines += ["", "Conflicting evidence:"] + [f"- {c['detail']} [{', '.join(c['citations'])}]" for c in d.conflicts]
        for c in d.conflicts:
            cited.update(c["citations"])
    if d.mismatches:
        lines += ["", "Document comparisons:"] + [f"- {m['detail']} [{m['citation']}]" for m in d.mismatches]
        cited.update(m["citation"] for m in d.mismatches)
    if d.gaps:
        lines += ["", "Known gaps:"] + [f"- {g}" for g in d.gaps]
    excerpts = [cid for c in d.candidates for cid in c["citations"] if cid in evidence_text]
    if excerpts:
        lines += ["", "Excerpts of cited evidence (masked):"]
        lines += [f"[{cid}] {_excerpt(evidence_text[cid])}" for cid in sorted(set(excerpts))]
    payload = gw.for_model("\n".join(lines))
    allowed = sorted(c for c in cited if c in d.sources)
    return payload, allowed


def validate(raw: str, d: Diagnosis, allowed: list[str]) -> tuple[dict | None, list[str]]:
    errs: list[str] = []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None, ["model output is not valid JSON"]
    if not isinstance(data, dict) or not all(k in data for k in SCHEMA["required"]):
        return None, ["model output does not have the required fields"]
    ok = set(allowed)
    lc = data.get("likely_cause") or {}
    supported = {c["code"] for c in d.candidates if c["supported"]}
    code = lc.get("code")
    if d.status != "diagnosed" and code != "undetermined":
        errs.append(f"model concluded '{code}' but the evidence does not support a conclusion")
    elif d.status == "diagnosed" and code not in supported | {"undetermined"}:
        errs.append(f"cause code '{code}' is not a supported candidate")
    if code != "undetermined" and not lc.get("citations"):
        errs.append("likely cause has no citation")
    bad = sorted({c for c in lc.get("citations", []) if c not in ok})
    for t in data.get("timeline") or []:
        if not t.get("citations"):
            errs.append(f"timeline entry '{_excerpt(t.get('event', ''), 40)}' has no citation")
        bad += [c for c in t.get("citations", []) if c not in ok]
        if t.get("date") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(t["date"])):
            errs.append(f"timeline date '{t['date']}' is not ISO")
    if bad:
        errs.append("unknown citation IDs: " + ", ".join(sorted(set(bad))))
    return (data if not errs else None), errs


PROMPT_VERSION = prompt_version("diagnosis-summary", SYSTEM, SCHEMA)


def summarise(d: Diagnosis, evidence_text: dict[str, str], gw: PrivacyGateway,
              client: ModelClient | None, con=None) -> SummaryResult:
    """With `con`, every model attempt (or privacy block) leaves a masked ai_trace row (Phase 7)."""
    if d.job_no is None:
        return SummaryResult("manual", reasons=["no single shipment identified"])
    try:
        payload, allowed = build_payload(d, evidence_text, gw)
    except PrivacyViolation as e:
        if client is not None:
            record_blocked(con, "diagnosis_summary", PROMPT_VERSION, str(e), job_no=d.job_no)
        return SummaryResult("manual", reasons=[f"not sent to model: {e}"])
    res = SummaryResult("manual", allowed_citations=allowed, payload_chars=len(payload))
    if client is None:
        res.reasons.append("no model configured: deterministic diagnosis shown")
        return res
    data, trace = guarded_call(con, "diagnosis_summary", client, SYSTEM, payload, SCHEMA, version=PROMPT_VERSION,
                               validate=lambda obj: validate(json.dumps(obj), d, allowed)[1], job_no=d.job_no)
    res.trace_id = trace["trace_id"]
    if data is None:  # any model/API/validation failure falls back to manual handling
        res.reasons.append(trace["fallback_reason"])
        res.reasons += json.loads(trace.get("validation_json") or "[]")
        return res
    res.status, res.summary = "validated", data
    return res
