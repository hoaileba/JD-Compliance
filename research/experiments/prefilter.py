"""A10: small self-hosted model as a pre-filter in front of Haiku. Offline: no model calls.

Rule (frozen in results/FROZEN_LADDER.json before the eval run):
    if Qwen (fan-out, results/<split>__fanout__qwen3.5-9b#nothink.jsonl or eval__A9_qwen_fanout.jsonl)
    says ALLOWED -> final ALLOWED, no Haiku call; otherwise -> the Haiku S4 label.
    Secondary report: then the S5 router is applied to every final ALLOWED (same code and history as the ladder).

  python -m experiments.prefilter --split dev_bench
  python -m experiments.prefilter --split teacher      # the 2,000-row check (S4 only: no router history excludes it)
  python -m experiments.prefilter --split eval
"""
import argparse
import json

from experiments import ladder as L
from lab.data import splits
from lab.metrics import compute
from lab.router import build_history, route, signals

QWEN = {"dev_bench": "dev_bench__fanout__qwen3.5-9b#nothink", "teacher": "teacher__fanout__qwen3.5-9b#nothink",
        "eval": "eval__A9_qwen_fanout"}
HAIKU_S4 = {"dev_bench": f"dev_bench__compact__{L.HAIKU}", "teacher": f"teacher__compact__{L.HAIKU}",
            "eval": "eval_frozen"}
PREV = 0.048  # real fraud rate


def s4_rows(split: str) -> dict:
    """Haiku compact output with the S4 code aggregator applied (same as the ladder)."""
    spec = ("S4", "", {split: HAIKU_S4[split]}, "v1", True, False)
    captured = {}
    original = L.compute
    L.compute = lambda rows: captured.setdefault("rows", rows) and original(rows)
    try:
        L.build(split, spec, [])
    finally:
        L.compute = original
    return {r["job_id"]: dict(r) for r in captured["rows"]}


def report(name: str, rows: list[dict]) -> dict:
    fraud = [r for r in rows if r["gold"] == 1]
    legit = [r for r in rows if r["gold"] == 0]
    nr_f = sum(r["label"] == "NEEDS_REVIEW" for r in fraud) / len(fraud)
    nr_l = sum(r["label"] == "NEEDS_REVIEW" for r in legit) / len(legit)
    out = {
        "legit_to_violating": f"{sum(r['label'] == 'VIOLATING' for r in legit)}/{len(legit)}",
        "fraud_to_allowed": f"{sum(r['label'] == 'ALLOWED' for r in fraud)}/{len(fraud)}",
        "screening_recall": round(sum(r["label"] != "ALLOWED" for r in fraud) / len(fraud), 3),
        "legit_review": round(nr_l, 3),
        "review_at_4.8pct": round(PREV * nr_f + (1 - PREV) * nr_l, 3),
        "primary": compute(rows)["primary"],
    }
    print(f"{name:34} FP {out['legit_to_violating']:>9}  fraud->ALLOWED {out['fraud_to_allowed']:>8}  "
          f"screenR {out['screening_recall']:.3f}  legit review {out['legit_review']:.3f}  "
          f"review@4.8% {out['review_at_4.8pct']:.3f}")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", required=True, choices=list(QWEN))
    split = ap.parse_args().split

    qwen = L.load(QWEN[split])
    s4 = s4_rows(split)
    ids = [i for i in s4 if i in qwen and s4[i].get("label")]
    skip = {i for i in ids if qwen[i]["label"] == "ALLOWED"}

    results = {"split": split, "n": len(ids), "haiku_calls": round(1 - len(skip) / len(ids), 3)}
    results["haiku_s4"] = report("Haiku S4", [s4[i] for i in ids])
    results["qwen_alone"] = report("Qwen fan-out alone", [qwen[i] for i in ids])
    pre = [dict(s4[i], label="ALLOWED") if i in skip else s4[i] for i in ids]
    results["prefilter_s4"] = report("Qwen pre-filter -> Haiku S4", pre)

    if split != "teacher":  # router history (dev rows) contains the teacher split, so no router there
        s = splits()
        history = s["gold_train"] + s["teacher"] + ([] if split == "dev_bench" else s["dev_bench"])
        bad = build_history(history)
        by_id = {r["job_id"]: r for r in s[split]}
        routed = [dict(r, label="NEEDS_REVIEW") if r["label"] == "ALLOWED"
                  and route("ALLOWED", signals(by_id[r["job_id"]], bad)) == "review" else r for r in pre]
        results["prefilter_s4_router"] = report("Qwen pre-filter -> Haiku S4 + router", routed)

    print(f"Haiku calls: {results['haiku_calls']:.1%} of postings")
    out = L.R / f"{split}__A10_prefilter.summary.json"
    out.write_text(json.dumps(results, indent=2))
    print("wrote", out.name)


if __name__ == "__main__":
    main()
