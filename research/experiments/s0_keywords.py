"""S0: policy as keyword rules, no LLM. The simplest possible labeler, used as the floor of the ladder.

Patterns were written ONCE from the wording of policy v1 (not tuned on dev or eval). Each match is a verbatim
quote with offsets, then the same code aggregator as S4+ derives the label. It shows what keywords can and cannot do:
they are cheap and grounded, but the policy lives in code (a new section = new regex) and they miss paraphrases.

  python -m experiments.s0_keywords --split dev_bench|eval
"""
import argparse
import json
import re
import time

from lab.aggregate import decide
from lab.data import ROOT, TEXT_FIELDS, clean_posting, load_policy, splits
from lab.metrics import compute

RULES = {  # section -> pattern, from the policy v1 text
    "§1": r"\b(?:pay|paid|purchase|buy)\b[^.]{0,40}\b(?:training|equipment|starter kit|background check|visa|registration)\b"
          r"|\b(?:training|registration|application|processing|starter kit) fee\b",
    "§2": r"\b(?:bank (?:account|details)|routing number|social security(?: number)?|ssn|copy of (?:your )?(?:id|passport|driver'?s licen[cs]e))\b"
          r"|\b(?:whatsapp|telegram|yahoo messenger|skype id|google hangouts?)\b",
    "§3": r"\b(?:reship\w*|forward(?:ing)? (?:packages|payments|funds|money)|payment processing (?:agent|assistant)"
          r"|package (?:inspector|handler)|receive (?:and|&) (?:forward|transfer)|money transfer agent|gift cards?)\b",
    "§4": r"\$\s?(?:[2-9],?\d{3}|\d{2},?\d{3})\+?\s*(?:per|a|/)\s*week\b|\$\s?(?:[3-9]\d{2}|\d,?\d{3})\+?\s*(?:per|a|/)\s*day\b",
}


def label_keywords(posting: dict, policy: dict) -> dict:
    t0 = time.perf_counter()
    checks, spans = {}, []
    for sid, pattern in RULES.items():
        checks[sid] = "no"
        for field in TEXT_FIELDS:
            m = re.search(pattern, posting.get(field) or "", re.I)
            if m:
                checks[sid] = "yes"
                spans.append({"section": sid, "field": field, "quote": m.group(0), "start": m.start(), "end": m.end()})
                break
    # §5 from the policy wording "no company profile"
    checks["§5"] = "yes" if not posting.get("company_profile") else "no"
    label, sections = decide(checks, spans, policy)
    return {"label": label, "policy_sections": sections, "evidence": [s for s in spans if s["section"] in sections],
            "section_checks": checks, "system_generated": False, "llm_calls": 0, "cost_usd": 0.0,
            "latency_ms": max(1, int((time.perf_counter() - t0) * 1000))}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", required=True, choices=["dev_bench", "eval"])
    args = ap.parse_args()
    policy = load_policy("v1")
    rows = [{"job_id": r["job_id"], "gold": int(r["fraudulent"]), **label_keywords(clean_posting(r), policy)}
            for r in splits()[args.split]]
    path = ROOT / "results" / f"{args.split}__s0_keywords.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    m = compute(rows)
    print(path.name, "primary", m["primary"], "screening", m["screening"], "review", m["review_rate"])


if __name__ == "__main__":
    main()
