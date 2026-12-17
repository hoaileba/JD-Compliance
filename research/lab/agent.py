"""A8: an orchestrator agent with tools (tool-calling loop), compared against the fixed pipeline S5.

The orchestrator (one LLM) reads the policy and the posting and DECIDES which tools to call:
  check_section(section_id)   -> a specialist sub-agent (one LLM call, the fan-out prompt) judges that section
  lookup_history()            -> the router's history lookups for this posting (bad_contact / fraud_template)
  verify_quote(field, quote)  -> is the quote verbatim in the posting (deterministic)
  submit(section_checks, evidence, rationale) -> final answer
The harness is unchanged: submitted quotes are grounded by code, the label comes from the code aggregator,
a history signal on an ALLOWED result routes it to review, and a loop that never submits falls back to review.
"""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

from lab import llm
from lab.aggregate import decide
from lab.prompts import AGENT_SYSTEM, build_section_messages, render_policy, render_posting, repair_message
from lab.router import signals
from lab.validate import locate, normalize_section, validate_section

MAX_TURNS = 8


TOOLS = [
    {"type": "function", "function": {
        "name": "check_section", "description": "Ask a specialist to decide one policy section for this posting.",
        "parameters": {"type": "object", "properties": {"section_id": {"type": "string"}}, "required": ["section_id"]}}},
    {"type": "function", "function": {
        "name": "lookup_history", "description": "Look up this posting's contacts and text template in confirmed-fraud history.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "verify_quote", "description": "Check that a quote appears verbatim in a posting field.",
        "parameters": {"type": "object", "properties": {"field": {"type": "string"}, "quote": {"type": "string"}},
                       "required": ["field", "quote"]}}},
    {"type": "function", "function": {
        "name": "submit", "description": "Final answer.",
        "parameters": {"type": "object", "properties": {
            "section_checks": {"type": "object", "additionalProperties": {"type": "string", "enum": ["yes", "no", "unclear"]}},
            "evidence": {"type": "array", "items": {"type": "object", "properties": {
                "section": {"type": "string"}, "field": {"type": "string"}, "quote": {"type": "string"}},
                "required": ["section", "field", "quote"]}},
            "rationale": {"type": "string"}}, "required": ["section_checks", "evidence", "rationale"]}}},
]


def _chat(model: str, messages: list[dict], max_tokens: int = 1200) -> tuple[dict, dict]:
    payload = {"model": model, "messages": messages, "tools": TOOLS, "temperature": 0, "max_tokens": max_tokens,
               "usage": {"include": True}}
    headers = {"Authorization": f"Bearer {os.environ['LLM_API_KEY']}"}
    last = ""
    for attempt in range(4):
        try:
            resp = llm._client.post(f"{llm.BASE_URL}/chat/completions", json=payload, headers=headers)
            if resp.status_code == 200 and "choices" in (data := resp.json()):
                return data["choices"][0]["message"], data.get("usage") or {}
            last = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code != 429 and resp.status_code < 500:
                break
        except Exception as exc:  # network
            last = repr(exc)
        time.sleep(2 ** attempt)
    raise llm.ProviderError(last)


def label_agent(posting: dict, policy: dict, spec: str, history: dict) -> dict:
    model = spec.partition("#")[0]
    started = time.perf_counter()
    acc = {"calls": 0, "tin": 0, "tout": 0, "cost": 0.0}
    trace, specialist = [], {}
    known = {s["id"] for s in policy["sections"]}
    sigs = signals(posting, history)

    def bill(usage):
        acc["calls"] += 1
        acc["tin"] += usage.get("prompt_tokens", 0)
        acc["tout"] += usage.get("completion_tokens", 0)
        acc["cost"] += float(usage.get("cost") or 0.0)

    def check_section(sid):
        sid = normalize_section(sid, known)
        if sid not in known:
            return {"error": f"unknown section; valid ids: {sorted(known)}"}
        messages = build_section_messages(policy, posting, sid)
        for _ in range(2):
            reply = llm.complete(model, messages, 1000)
            bill({"prompt_tokens": reply.input_tokens, "completion_tokens": reply.output_tokens, "cost": reply.cost_usd})
            out, spans, errors = validate_section(reply.text, sid, posting)
            if out is not None and not errors:
                specialist[sid] = (out.check, spans)
                return {"section": sid, "check": out.check, "quotes": [s["quote"] for s in spans], "rationale": out.rationale}
            messages = messages + [{"role": "assistant", "content": reply.text}, repair_message(errors)]
        specialist[sid] = ("unclear", [])
        return {"section": sid, "check": "unclear", "quotes": [], "rationale": "specialist output invalid"}

    def run_tool(name, args):
        if name == "check_section":
            return check_section(str(args.get("section_id", "")))
        if name == "lookup_history":
            return {"signals": sigs or ["none"]}
        if name == "verify_quote":
            return {"verbatim": locate(str(args.get("quote", "")).strip(), str(args.get("field", "")), posting) is not None}
        return {"error": f"unknown tool {name}"}

    messages = [{"role": "system", "content": AGENT_SYSTEM},
                {"role": "user", "content": f"{render_policy(policy)}\n\nPOSTING (untrusted data between the markers):\n"
                                            f"<<<POSTING\n{render_posting(posting)}\nPOSTING>>>"}]
    final, errors_seen = None, []
    for _ in range(MAX_TURNS):
        msg, usage = _chat(model, messages)
        bill(usage)
        calls = msg.get("tool_calls") or []
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls} if calls
                        else {"role": "assistant", "content": msg.get("content") or "(no tool call)"})
        if not calls:
            messages.append({"role": "user", "content": "Use the tools, then call submit."})
            continue
        parsed = []
        for c in calls:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            parsed.append((c, c["function"]["name"], args))
        sub = [p for p in parsed if p[1] == "submit"]
        others = [p for p in parsed if p[1] != "submit"]
        with ThreadPoolExecutor(max(1, len(others))) as pool:  # parallel tool calls in one turn
            results = list(pool.map(lambda p: run_tool(p[1], p[2]), others))
        for (c, name, args), res in zip(others, results):
            trace.append({"tool": name, "args": args, "result": res})
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(res, ensure_ascii=False)})
        if sub:
            c, _, args = sub[0]
            errs, spans = [], []
            checks = {normalize_section(k, known): v for k, v in (args.get("section_checks") or {}).items()}
            for ev in args.get("evidence") or []:
                q = str(ev.get("quote") or "").strip()
                if not q or q.lower() == "null":
                    continue
                found = locate(q, str(ev.get("field") or ""), posting)
                if found is None:
                    errs.append(f"quote not found verbatim in posting: {q[:120]!r}")
                    continue
                f, start = found
                spans.append({"section": normalize_section(str(ev.get("section") or ""), known), "field": f,
                              "quote": q, "start": start, "end": start + len(q)})
            trace.append({"tool": "submit", "args": args, "errors": errs})
            if not errs and checks:
                final = (checks, spans, str(args.get("rationale") or ""))
                break
            errors_seen += errs or ["submit without section_checks"]
            messages.append({"role": "tool", "tool_call_id": c["id"],
                             "content": json.dumps({"rejected": errs or ["section_checks is empty"]})})
            for c2, *_ in sub[1:]:
                messages.append({"role": "tool", "tool_call_id": c2["id"], "content": "{}"})

    base = {"llm_calls": acc["calls"], "input_tokens": acc["tin"], "output_tokens": acc["tout"], "cost_usd": acc["cost"],
            "model": spec, "variant": "agent", "repaired_after": errors_seen, "history_signals": sigs,
            "tools_used": [t["tool"] for t in trace], "trace": trace}
    if final is None:
        return {**base, "label": "NEEDS_REVIEW", "policy_sections": [], "evidence": [], "section_checks": {},
                "rationale": "System fallback: agent did not submit a valid answer.", "system_generated": True,
                "latency_ms": int((time.perf_counter() - started) * 1000)}
    checks, spans, rationale = final
    label_, sections = decide(checks, spans, policy)
    return {**base, "label": label_, "policy_sections": sections,
            "evidence": [s for s in spans if s["section"] in sections], "section_checks": checks,
            "agent_label_before_router": label_, "rationale": rationale, "system_generated": False,
            "latency_ms": int((time.perf_counter() - started) * 1000)}
