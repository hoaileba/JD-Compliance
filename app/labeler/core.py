"""Labeling agent core: posting normalization, grounding validator & workflow.

One entrypoint used everywhere (worker, evaluation, demo):
    label(posting, policy, provider) -> LabelResult
"""
import hashlib
import json
import re
import time

from pydantic import ValidationError

from app.config import ALL_FIELDS, FLAG_FIELDS
from app.labeler.model import (
    LabelResult,
    LLMResponse,
    ModelOutput,
    ProviderError,
    ValidationResult,
    get_provider,
)
from app.labeler.prompt import (
    POLICY_IMPORT_PROMPT,
    PROMPT_HASH,
    SYSTEM_PROMPT,
    build_messages,
    render_policy,
    render_posting,
    repair_message,
)
from app.labeler.router import detect_signals, route_decision

MAX_REPAIRS = 1


# ---------- 1. Posting normalization ----------

def clean_posting(raw: dict) -> dict:
    """Keep only known fields (drops 'fraudulent'). Empty strings -> None. Text is unaltered."""
    out = {}
    for f in ALL_FIELDS:
        value = raw.get(f)
        if isinstance(value, str) and value.strip() == "":
            value = None
        if f in FLAG_FIELDS and value is not None:
            value = int(value)
        out[f] = value
    return out


def content_hash(content: dict) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


# ---------- 2. Deterministic schema & grounding validator ----------


def parse_json(text: str) -> dict:
    stripped = text.strip()
    try:
        data = json.loads(stripped)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass

    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, re.DOTALL)
    if fenced:
        data = json.loads(fenced.group(1))
        if isinstance(data, dict):
            return data

    decoder = json.JSONDecoder()
    idx = stripped.find("{")
    while idx >= 0:
        try:
            data, _ = decoder.raw_decode(stripped, idx)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        idx = stripped.find("{", idx + 1)
    raise ValueError("no JSON object found")


def locate_quote(quote: str, field_name: str, posting: dict) -> tuple[str, int, int] | None:
    candidates = [field_name] + [f for f in posting if f != field_name]
    for name in candidates:
        value = posting.get(name)
        if isinstance(value, str):
            start = value.find(quote)
            if start >= 0:
                return name, start, value.count(quote)
    return None


def normalize_section(value: str, known: set[str]) -> str:
    """Format fix only: '§5 Unverifiable employer' -> '§5' when it starts with a known section id."""
    if value in known:
        return value
    match = re.match(r"\s*(§\s?\d+)\b", value)
    candidate = match.group(1).replace(" ", "") if match else value
    return candidate if candidate in known else value


def validate(text: str, policy: dict, posting: dict) -> ValidationResult:
    result = ValidationResult()
    try:
        output = ModelOutput.model_validate(parse_json(text))
    except (ValueError, ValidationError) as exc:
        result.errors.append(f"invalid JSON or schema: {str(exc)[:300]}")
        return result

    known_sections = {s["id"] for s in policy["sections"]}
    output.policy_sections = list(dict.fromkeys(normalize_section(s, known_sections) for s in output.policy_sections))
    output.section_checks = {normalize_section(k, known_sections): v for k, v in output.section_checks.items()}
    result.output = output

    for sec in output.policy_sections:
        if sec not in known_sections:
            result.errors.append(f"unknown policy section {sec!r}; valid ids: {sorted(known_sections)}")

    for item in output.evidence:
        item.section = normalize_section(item.section, known_sections)
        quote = item.quote.strip()
        if item.section not in output.policy_sections:
            result.errors.append(f"evidence cites {item.section!r} which is not in policy_sections")
        if not quote or quote.lower() == "null":
            continue
        found = locate_quote(quote, item.field, posting)
        if found is None:
            result.errors.append(f"quote not found verbatim in posting: {quote[:120]!r}")
            continue
        real_field, start, occurrences = found
        if real_field != item.field:
            result.notes.append(f"quote found in field {real_field!r}, model said {item.field!r}")
        if occurrences > 1:
            result.notes.append(f"quote appeared {occurrences} times in {real_field!r}; used first match")
        result.spans.append({"section": item.section, "field": real_field, "quote": quote,
                             "start": start, "end": start + len(quote)})

    if output.label == "VIOLATING":
        if not output.policy_sections:
            result.errors.append("VIOLATING requires at least one policy section")
        if not result.spans:
            result.errors.append("VIOLATING requires at least one verbatim evidence quote")
    elif output.label == "ALLOWED" and output.policy_sections:
        result.errors.append("ALLOWED must not cite violated policy_sections")
    return result


def aggregate_decision(checks: dict[str, str], spans: list[dict], policy: dict) -> tuple[str, list[str]]:
    """S4 declarative aggregator: derive final (label, sections) from per-section checks + policy on_match."""
    quoted = {s["section"] for s in spans}
    fired = [s for s in policy["sections"] if checks.get(s["id"]) in ("yes", "unclear")]
    violating = [
        s["id"] for s in fired
        if checks.get(s["id"]) == "yes" and s.get("on_match", "VIOLATING") == "VIOLATING" and s["id"] in quoted
    ]
    if violating:
        return "VIOLATING", [s["id"] for s in fired]
    if fired:
        return "NEEDS_REVIEW", [s["id"] for s in fired]
    return "ALLOWED", []


# ---------- 3. Bounded labeling workflow ----------


def _call_provider(provider, messages: list[dict], deadline: float | None) -> LLMResponse:
    """Call provider with deadline if supported (keeps simple 1-arg test doubles working)."""
    try:
        return provider.complete(messages, deadline=deadline)
    except TypeError:
        return provider.complete(messages)


def label(
    posting: dict,
    policy: dict,
    provider,
    deadline: float | None = None,
    router_history: dict[str, set[str]] | None = None,
) -> LabelResult:
    started = time.perf_counter()
    messages = build_messages(policy, posting)
    calls = input_tokens = output_tokens = 0
    model_name = getattr(provider, "name", "unknown")
    all_errors: list[str] = []

    for attempt_idx in range(MAX_REPAIRS + 1):
        if deadline is not None and (deadline - time.monotonic()) <= 1.0:
            raise ProviderError(
                f"task deadline exceeded before LLM call #{attempt_idx + 1}",
                code="timeout",
                retryable=True,
            )
        response = _call_provider(provider, messages, deadline)  # may raise ProviderError
        calls += 1
        input_tokens += response.input_tokens
        output_tokens += response.output_tokens
        model_name = response.model

        check = validate(response.text, policy, posting)
        if check.ok:
            out = check.output
            notes = check.notes + [f"repaired after: {e}" for e in all_errors]
            if out.section_checks:
                final_label, final_sections = aggregate_decision(out.section_checks, check.spans, policy)
                if (final_label, final_sections) != (out.label, out.policy_sections):
                    notes.append(f"aggregator set {final_label} {final_sections} (model said {out.label})")
                spans = [sp for sp in check.spans if sp["section"] in final_sections]
            else:
                final_label, final_sections, spans = out.label, out.policy_sections, check.spans
            sigs = detect_signals(posting, router_history)
            route = route_decision(final_label, sigs)
            return LabelResult(
                label=final_label,
                policy_sections=final_sections,
                evidence=spans,
                observations=out.observations,
                rationale=out.rationale,
                confidence=out.confidence,
                policy_version=policy["version"],
                section_checks=out.section_checks,
                router_signals=sigs,
                route=route,
                validation_notes=notes,
                model=model_name,
                prompt_hash=PROMPT_HASH,
                llm_calls=calls,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=int((time.perf_counter() - started) * 1000),
            )

        all_errors.extend(check.errors)
        messages = messages + [{"role": "assistant", "content": response.text}, repair_message(check.errors)]

    sigs = detect_signals(posting, router_history)
    return LabelResult(
        label="NEEDS_REVIEW",
        policy_sections=[],
        evidence=[],
        observations=[],
        rationale="System fallback: the model output failed validation after one repair attempt.",
        confidence=0.0,
        policy_version=policy["version"],
        router_signals=sigs,
        route="review",
        system_generated=True,
        validation_notes=all_errors,
        model=model_name,
        prompt_hash=PROMPT_HASH,
        llm_calls=calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=int((time.perf_counter() - started) * 1000),
    )


# ---------- 4. Policy document -> structured draft helper ----------


def _heuristic_policy_parse(text: str, default_title: str = "Imported Policy") -> dict:
    """Deterministic fallback parser when LLM_PROVIDER=mock (or offline tests)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    title = lines[0][:100] if lines else default_title
    sections: list[dict] = []
    edge_cases: list[str] = []
    in_edge = False
    sec_re = re.compile(r"^(?:§\s*(\d+)|(?:Section\s+)?(\d+)[.):\-])\s*(.+)$", re.IGNORECASE)

    for ln in lines[1:] if len(lines) > 1 else lines:
        low = ln.lower()
        if "edge case" in low or "exception" in low:
            in_edge = True
            continue
        m = sec_re.match(ln)
        if m:
            in_edge = False
            num = m.group(1) or m.group(2)
            rest = m.group(3).strip()
            if ":" in rest:
                stitle, stext = rest.split(":", 1)
            else:
                stitle, stext = rest[:60], rest
            sections.append({"id": f"§{num}", "title": stitle.strip() or f"Section {num}",
                             "text": stext.strip() or rest})
        elif in_edge:
            edge_cases.append(ln.lstrip("-•* "))
        elif sections:
            sections[-1]["text"] += " " + ln

    if not sections:
        body_text = "\n".join(lines)[:2000] or "Policy text imported from document."
        sections = [{"id": "§1", "title": "General Rule", "text": body_text}]

    return {
        "title": title,
        "decision_rule": (
            "A posting is labeled VIOLATING if it matches any section below, subject to exceptions. "
            "Otherwise ALLOWED; if evidence is insufficient, label NEEDS_REVIEW."
        ),
        "sections": sections,
        "edge_cases": edge_cases,
    }


def extract_policy_structure(raw_text: str, provider=None, default_title: str = "Imported Policy") -> tuple[dict, str]:
    """Turn raw policy prose (.pdf/.docx/.txt) into a PolicyBody dict. Returns (body_dict, parser_used)."""
    prov = provider or get_provider()
    if getattr(prov, "name", "") == "mock":
        return _heuristic_policy_parse(raw_text, default_title), "heuristic"

    messages = [
        {"role": "system", "content": POLICY_IMPORT_PROMPT},
        {"role": "user", "content": f"POLICY DOCUMENT:\n{raw_text[:20000]}"},
    ]
    resp = prov.complete(messages)
    return parse_json(resp.text), f"llm:{resp.model}"
