"""The solution ladder: simple -> advanced, every rung measured with the same metrics on the same split.

  python -m experiments.ladder --split dev_bench      # choose here (selection rule below)
  python -m experiments.ladder --split eval           # report only; every eval run was frozen first

Rungs (each adds ONE thing to the previous one):
  S0  keyword rules from the policy text, no LLM
  S1  one LLM call, simple prompt, NO harness (label shipped as-is)
  S2  + harness: schema, verbatim grounding, one repair, fallback to review
  S3  + compact prompt: per-section checklist before the label, output limits
  S4  + code aggregator: label derived from the checklist by rules declared in the policy JSON
  S5  + rule router: history lookups send LLM-ALLOWED postings with a fraud signal to review
  S6  + clarified §5 wording (a policy change: the policy team's decision)
Alternatives (built on S4, compared against it): heavier models, other vendors, few-shot, one call per section,
  and an agent that decides which tools to call (A8; history lookup is one of its tools, so it is compared with S5).
Router and aggregator are applied here, offline, on the stored LLM outputs (they are deterministic code).
"""
import argparse
import json

from lab.aggregate import decide
from lab.data import ROOT, load_policy, splits
from lab.metrics import compute
from lab.router import build_history, route, signals

R = ROOT / "results"
HAIKU = "anthropic_claude-haiku-5.5"

# name, description, source file per split, policy, apply aggregator, apply router
RUNGS = [
    ("S0", "Keyword rules (no LLM)", {"dev_bench": "dev_bench__s0_keywords", "eval": "eval__s0_keywords"}, "v1", False, False),
    ("S1", "1 LLM call, simple prompt, no harness", {"dev_bench": "dev_bench__S1_raw", "eval": "eval__S1_raw"}, "v1", False, False),
    ("S2", "+ harness (grounding, repair, fallback)", {"dev_bench": f"dev_bench__baseline__{HAIKU}", "eval": "eval__S2_baseline"}, "v1", False, False),
    ("S3", "+ compact prompt (section checklist)", {"dev_bench": f"dev_bench__compact__{HAIKU}", "eval": "eval_frozen"}, "v1", False, False),
    ("S4", "+ code aggregator (decision rule from policy JSON)", {"dev_bench": f"dev_bench__compact__{HAIKU}", "eval": "eval_frozen"}, "v1", True, False),
    ("S5", "+ rule router (contact / template history)", {"dev_bench": f"dev_bench__compact__{HAIKU}", "eval": "eval_frozen"}, "v1", True, True),
    ("S6", "+ clarified §5 (policy change)", {"dev_bench": "dev_bench__compact__haiku__policy-v2-s5", "eval": "eval__S6_v2s5"}, "v2-s5", True, True),
]
ALTERNATIVES = [  # compare against S4 (same aggregator, no router)
    ("A1", "S4 + few-shot (4 worked examples)", {"dev_bench": "dev_bench__A_fewshot", "eval": "eval__A_fewshot"}, "v1", True, False),
    ("A2", "One Haiku call per section (fan-out) + aggregator", {"dev_bench": "dev_bench__A_fanout", "eval": "eval__A_fanout"}, "v1", True, False),
    ("A8", "Orchestrator agent + tools (specialist sub-agents, history lookup, quote check)",
     {"dev_bench": "dev_bench__A_agent", "eval": "eval__A_agent"}, "v1", True, False),
    ("A3", "S4 with Sonnet 5.5", {"dev_bench": "dev_bench__compact__anthropic_claude-sonnet-5.5"}, "v1", True, False),
    ("A4", "S4 with Opus 5.5", {"dev_bench": "dev_bench__compact__anthropic_claude-opus-5.5"}, "v1", True, False),
    ("A5", "S4 with GPT-5.6 Luna", {"dev_bench": "dev_bench__compact__openai_gpt-5.6-luna#low"}, "v1", True, False),
    ("A6", "S4 with Mistral Large", {"dev_bench": "dev_bench__compact__mistralai_mistral-large-2512__h3"}, "v1", True, False),
    ("A7", "S4 with Llama 4 Maverick", {"dev_bench": "dev_bench__compact__meta-llama_llama-4-maverick__h3"}, "v1", True, False),
]

# Selection rule, fixed BEFORE any ladder run on eval (written into FROZEN_LADDER.json):
#   1. no false accusation: 0 legit postings labeled VIOLATING
#   2. human review workload at 4.8% prevalence <= the frozen S3 config + 2 points (same team size)
#   3. p95 <= 20 s (a third of the 60 s budget) and cost <= $2 per 1k
#   4. among those, the highest screening recall; ties -> lower workload, lower cost, then the later rung
# (revised once on dev: the first draft "lowest workload with recall >= S3" rejected a +16-point recall gain
#  for +1 point of workload, which is not the trade-off a T&S team wants. Fixed before any ladder eval run.)
# The optimum is chosen under the brief's policy v1; S6 (policy change) is reported as a recommendation.


def load(name):
    path = R / f"{name}.jsonl"
    if not path.exists():
        return None
    rows = {}
    for line in path.read_text().splitlines():
        r = json.loads(line)
        rows[r["job_id"]] = r  # last write wins (resumed runs)
    return rows


def first_pass_ungrounded(r):
    errs = r.get("harness_errors") or (r.get("repaired_after") or [])
    return any("quote not found" in e for e in errs)


def build(split, spec, history_rows):
    rung, desc, files, policy_name, aggregate, router = spec
    if split not in files:
        return None
    src = load(files[split])
    if src is None:
        return None
    policy = load_policy(policy_name)
    ids = [r["job_id"] for r in splits()[split]]
    by_id = {r["job_id"]: r for r in splits()[split]}
    bad = build_history(history_rows) if router else None
    rows, agree, routed = [], 0, 0
    for i in ids:
        r = dict(src[i]) if i in src else {"job_id": i, "gold": int(by_id[i]["fraudulent"]), "label": None}
        if aggregate and r.get("label") and not r.get("system_generated"):
            code_label, _ = decide(r.get("section_checks") or {}, r.get("evidence") or [], policy)
            agree += code_label == r["label"]
            r["label"] = code_label
        if router and r.get("label") == "ALLOWED" and route("ALLOWED", signals(by_id[i], bad)) == "review":
            r["label"], r["routed"] = "NEEDS_REVIEW", True
            routed += 1
        rows.append(r)
    m = compute(rows)
    labeled = [r for r in rows if r.get("label")]
    m["extra"] = {
        "rows_with_output": len(src),
        "first_pass_ungrounded_rows": sum(first_pass_ungrounded(r) for r in rows),
        # without a harness these outputs are SHIPPED: invalid JSON (no label) or quotes not in the posting
        "shipped_invalid": sum(bool(r.get("harness_errors")) for r in rows) if rung == "S1" else 0,
        "violating_without_valid_quote": sum(r.get("label") == "VIOLATING" and not r.get("evidence") for r in labeled),
        "aggregator_agrees_with_llm": f"{agree}/{len(labeled)}" if aggregate else None,
        "router_routed": routed,
    }
    return {"rung": rung, "description": desc, "source": files[split], "policy": policy_name, "metrics": m}


def row(res):
    m, x = res["metrics"], res["metrics"]["extra"]
    p, s = m["primary"], m["screening"]
    return (f"| {res['rung']} | {res['description']} | {p['precision']:.2f} / {p['recall']:.2f} | {p['fp']} "
            f"| {s['recall']:.2f} | {m['per_label']['ALLOWED_vs_legit']['precision']:.2f} "
            f"| {m['review_rate']['all']:.0%} | {m['review_rate_at_4_8pct']:.0%} | {m['latency_ms']['p95'] / 1000:.1f} s "
            f"| {m['cost_usd_per_1000']:.2f} | {m['repaired']} / {m['system_fallbacks']} / {m['failed']} "
            f"| {x['first_pass_ungrounded_rows']} |")


def select(results, s3_workload):
    ok = [r for r in results if r["policy"] == "v1" and r["metrics"]["primary"]["fp"] == 0
          and r["metrics"]["review_rate_at_4_8pct"] <= s3_workload + 0.02
          and r["metrics"]["latency_ms"]["p95"] <= 20_000 and r["metrics"]["cost_usd_per_1000"] <= 2.0]
    order = {res["rung"]: i for i, res in enumerate(results)}
    return min(ok, key=lambda r: (-r["metrics"]["screening"]["recall"], r["metrics"]["review_rate_at_4_8pct"],
                                  r["metrics"]["cost_usd_per_1000"], -order[r["rung"]]), default=None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", required=True, choices=["dev_bench", "eval"])
    args = ap.parse_args()
    s = splits()
    history = s["gold_train"] + s["teacher"] if args.split == "dev_bench" else s["gold_train"] + s["teacher"] + s["dev_bench"]
    results = [res for spec in RUNGS + ALTERNATIVES if (res := build(args.split, spec, history))]
    print("| Rung | Solution | Primary P / R | FP | Screening R | ALLOWED P | Review | Review @4.8% | p95 | $/1k "
          "| Repairs / fallbacks / failed | 1st-pass ungrounded |")
    print("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|")
    for res in results:
        print(row(res))
    for res in results:
        x = res["metrics"]["extra"]
        notes = {k: v for k, v in x.items() if v not in (0, None) and k != "rows_with_output"}
        if notes:
            print(f"  {res['rung']}: {notes}")
    out = {"split": args.split, "results": results}
    if args.split == "dev_bench":
        s3 = next(r for r in results if r["rung"] == "S3")
        best = select(results, s3["metrics"]["review_rate_at_4_8pct"])
        out["selected"] = best["rung"] if best else None
        print(f"\nselected under policy v1 by the fixed rule: {out['selected']}")
    (R / f"ladder_{args.split}.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
