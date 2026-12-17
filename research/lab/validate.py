"""Deterministic checks shared by the API LLM and the local SLM (same rules as the main app).

Schema + known section ids + every quote found VERBATIM in the posting (offsets computed here)
+ VIOLATING needs at least one valid quote.
"""
import json
import re
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

LABELS = ("VIOLATING", "NEEDS_REVIEW", "ALLOWED")


class Evidence(BaseModel):
    section: str
    field: str
    quote: str


class Output(BaseModel):
    section_checks: dict[str, str] = {}
    label: Literal["VIOLATING", "ALLOWED", "NEEDS_REVIEW"]
    policy_sections: list[str] = []
    evidence: list[Evidence] = []
    observations: list[str] = []
    rationale: str = ""
    confidence: float = Field(default=0.5, ge=0, le=1)


def parse_json(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("no JSON object found")
    return json.loads(match.group(0))


def locate(quote: str, field: str, posting: dict) -> tuple[str, int] | None:
    for name in [field] + [f for f in posting if f != field]:
        value = posting.get(name)
        if isinstance(value, str):
            start = value.find(quote)
            if start >= 0:
                return name, start
    return None


def normalize_section(value: str, known: set[str]) -> str:
    """Format fix only: "§5 Unverifiable employer" -> "§5" when it starts with a known id. Evidence is untouched."""
    if value in known:
        return value
    match = re.match(r"\s*(§\s?\d+)\b", value)
    candidate = match.group(1).replace(" ", "") if match else value
    return candidate if candidate in known else value


def validate(text: str, policy: dict, posting: dict) -> tuple[Output | None, list[dict], list[str]]:
    """Returns (output, spans, errors). The output is usable only when errors is empty."""
    try:
        out = Output.model_validate(parse_json(text))
    except (ValueError, ValidationError) as exc:
        return None, [], [f"invalid JSON or schema: {str(exc)[:300]}"]

    errors, spans = [], []
    known = {s["id"] for s in policy["sections"]}
    out.policy_sections = [normalize_section(s, known) for s in out.policy_sections]
    out.section_checks = {normalize_section(k, known): v for k, v in out.section_checks.items()}
    for ev in out.evidence:
        ev.section = normalize_section(ev.section, known)
    for sec in out.policy_sections:
        if sec not in known:
            errors.append(f"unknown policy section {sec!r}; valid ids: {sorted(known)}")
    for ev in out.evidence:
        quote = ev.quote.strip()
        if ev.section not in out.policy_sections:
            errors.append(f"evidence cites {ev.section!r} which is not in policy_sections")
        if not quote or quote.lower() == "null":
            continue  # an empty quote claims nothing: ignore it (VIOLATING still needs a real quote below)
        found = locate(quote, ev.field, posting)
        if found is None:
            errors.append(f"quote not found verbatim in posting: {quote[:120]!r}")
            continue
        field, start = found
        spans.append({"section": ev.section, "field": field, "quote": quote, "start": start, "end": start + len(quote)})
    if out.label == "VIOLATING" and (not out.policy_sections or not spans):
        errors.append("VIOLATING requires at least one policy section and one verbatim evidence quote")
    return out, spans, errors


class SectionOutput(BaseModel):
    check: Literal["yes", "no", "unclear"]
    evidence: list[dict] = []
    rationale: str = ""


def validate_section(text: str, section_id: str, posting: dict) -> tuple[SectionOutput | None, list[dict], list[str]]:
    """fanout: one section's answer. Same grounding rule: every non-empty quote is found verbatim."""
    try:
        out = SectionOutput.model_validate(parse_json(text))
    except (ValueError, ValidationError) as exc:
        return None, [], [f"invalid JSON or schema: {str(exc)[:300]}"]
    errors, spans = [], []
    for ev in out.evidence:
        quote = str(ev.get("quote") or "").strip()
        if not quote or quote.lower() == "null":
            continue
        found = locate(quote, str(ev.get("field") or ""), posting)
        if found is None:
            errors.append(f"quote not found verbatim in posting: {quote[:120]!r}")
            continue
        field, start = found
        spans.append({"section": section_id, "field": field, "quote": quote, "start": start, "end": start + len(quote)})
    return out, spans, errors  # a "yes" without a quote cannot produce VIOLATING: the aggregator requires one
