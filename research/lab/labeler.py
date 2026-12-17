"""LLM labeler for experiments: same workflow as the app (call -> validate -> one repair -> fallback)."""
import time

from lab import llm
from lab.prompts import build_messages, prompt_hash, repair_message
from lab.validate import validate

MAX_TOKENS = {"baseline": 2500, "compact": 1500, "fewshot": 1500}

# A model "spec" is "<openrouter model id>[#mode]". Modes control hidden reasoning tokens,
# which are billed as output and dominate latency:  #noreason, #low (effort low), default = provider default.
MODES = {"noreason": {"reasoning": {"enabled": False}}, "low": {"reasoning": {"effort": "low"}},
         "minimal": {"reasoning": {"effort": "minimal"}},
         # self-hosted Qwen3.x on vLLM: thinking is a chat-template switch; thinking needs a larger token budget
         "nothink": {"chat_template_kwargs": {"enable_thinking": False}},
         "think": {"chat_template_kwargs": {"enable_thinking": True}, "max_tokens": 8000}}


def parse_spec(spec: str) -> tuple[str, dict]:
    model, _, mode = spec.partition("#")
    return model, MODES.get(mode, {})


def label(posting: dict, policy: dict, spec: str, variant: str) -> dict:
    model, extra = parse_spec(spec)
    started = time.perf_counter()
    messages = build_messages(variant, policy, posting)
    calls = tin = tout = 0
    cost = 0.0
    errors_seen: list[str] = []
    for _ in range(2):  # first call + one repair
        reply = llm.complete(model, messages, MAX_TOKENS[variant], extra)
        calls += 1
        tin += reply.input_tokens
        tout += reply.output_tokens
        cost += reply.cost_usd
        out, spans, errors = validate(reply.text, policy, posting)
        if out is not None and not errors:
            return {"label": out.label, "policy_sections": out.policy_sections, "evidence": spans,
                    "section_checks": out.section_checks, "observations": out.observations,
                    "rationale": out.rationale, "confidence": out.confidence, "system_generated": False,
                    "repaired_after": errors_seen, "llm_calls": calls, "input_tokens": tin, "output_tokens": tout,
                    "cost_usd": cost, "latency_ms": int((time.perf_counter() - started) * 1000),
                    "model": spec, "variant": variant, "prompt_hash": prompt_hash(variant, policy["version"]), "raw": reply.text}
        errors_seen += errors
        messages = messages + [{"role": "assistant", "content": reply.text}, repair_message(errors)]
    return {"label": "NEEDS_REVIEW", "policy_sections": [], "evidence": [], "section_checks": {},
            "observations": [], "rationale": "System fallback: output invalid after one repair.", "confidence": 0.0,
            "system_generated": True, "repaired_after": errors_seen, "llm_calls": calls, "input_tokens": tin,
            "output_tokens": tout, "cost_usd": cost, "latency_ms": int((time.perf_counter() - started) * 1000),
            "model": spec, "variant": variant, "prompt_hash": prompt_hash(variant, policy["version"]), "raw": ""}


def label_raw(posting: dict, policy: dict, spec: str, variant: str) -> dict:
    """S1, NO harness: one call, the model's label is shipped as-is. Grounding is only MEASURED, never enforced."""
    model, extra = parse_spec(spec)
    started = time.perf_counter()
    reply = llm.complete(model, build_messages(variant, policy, posting), MAX_TOKENS[variant], extra)
    out, spans, errors = validate(reply.text, policy, posting)
    base = {"llm_calls": 1, "input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens,
            "cost_usd": reply.cost_usd, "latency_ms": int((time.perf_counter() - started) * 1000),
            "model": spec, "variant": variant + "+raw", "prompt_hash": prompt_hash(variant, policy["version"]),
            "raw": reply.text, "harness_errors": errors}
    if out is None:  # unparseable: without a harness there is no label at all
        return {**base, "label": None, "error": errors[0]}
    return {**base, "label": out.label, "policy_sections": out.policy_sections, "evidence": spans,
            "section_checks": out.section_checks, "rationale": out.rationale, "confidence": out.confidence,
            "system_generated": False}


def label_fanout(posting: dict, policy: dict, spec: str) -> dict:
    """One call per policy section in parallel (each: call -> validate -> one repair -> fallback 'unclear'),
    then the code aggregator derives the label. Latency = slowest section."""
    from concurrent.futures import ThreadPoolExecutor

    from lab.aggregate import decide
    from lab.prompts import build_section_messages
    from lab.validate import validate_section

    model, extra = parse_spec(spec)
    started = time.perf_counter()

    def one(section_id):
        messages = build_section_messages(policy, posting, section_id)
        acc = {"calls": 0, "tin": 0, "tout": 0, "cost": 0.0, "errors": []}
        for _ in range(2):
            reply = llm.complete(model, messages, 1000, extra)
            acc["calls"] += 1
            acc["tin"] += reply.input_tokens
            acc["tout"] += reply.output_tokens
            acc["cost"] += reply.cost_usd
            out, spans, errors = validate_section(reply.text, section_id, posting)
            if out is not None and not errors:
                return section_id, out.check, spans, out.rationale, acc, False
            acc["errors"] += errors
            messages = messages + [{"role": "assistant", "content": reply.text}, repair_message(errors)]
        return section_id, "unclear", [], "fallback", acc, True

    ids = [s["id"] for s in policy["sections"]]
    with ThreadPoolExecutor(len(ids)) as pool:
        parts = list(pool.map(one, ids))
    checks = {sid: check for sid, check, *_ in parts}
    spans = [sp for _, _, sps, *_ in parts for sp in sps]
    label_, sections = decide(checks, spans, policy)
    accs = [p[4] for p in parts]
    return {"label": label_, "policy_sections": sections, "evidence": [s for s in spans if s["section"] in sections],
            "section_checks": checks, "observations": [],
            "rationale": " ".join(f"{sid}: {r}" for sid, c, _, r, *_ in parts if c != "no"),
            "confidence": 0.5, "system_generated": any(p[5] for p in parts),
            "repaired_after": [e for a in accs for e in a["errors"]],
            "llm_calls": sum(a["calls"] for a in accs), "input_tokens": sum(a["tin"] for a in accs),
            "output_tokens": sum(a["tout"] for a in accs), "cost_usd": sum(a["cost"] for a in accs),
            "latency_ms": int((time.perf_counter() - started) * 1000), "model": spec, "variant": "fanout",
            "prompt_hash": prompt_hash("fanout", policy["version"]), "raw": ""}
