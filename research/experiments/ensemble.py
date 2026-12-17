"""Offline simulation of a multi-model decision (models called in parallel, then a vote), on dev_bench.

  python -m experiments.ensemble results/A.jsonl results/B.jsonl results/C.jsonl

Vote rules (all keep the policy's labels; evidence comes from the models that voted VIOLATING):
  majority        most common label, ties -> NEEDS_REVIEW
  strict          VIOLATING only if ALL models say VIOLATING; any flag -> NEEDS_REVIEW; else ALLOWED
  any-flag        VIOLATING if a majority says so; otherwise any NEEDS_REVIEW/VIOLATING -> NEEDS_REVIEW
Cost = sum of the models; latency = max of the models (parallel calls).
"""
import json
import sys
from collections import Counter

from lab.metrics import compute


def load(path):
    return {r["job_id"]: r for r in map(json.loads, open(path)) if r.get("label")}


def vote(labels, rule):
    c = Counter(labels)
    n = len(labels)
    if rule == "majority":
        top, k = c.most_common(1)[0]
        return top if k > n / 2 else "NEEDS_REVIEW"
    if rule == "strict":
        if c["VIOLATING"] == n:
            return "VIOLATING"
        return "NEEDS_REVIEW" if c["VIOLATING"] + c["NEEDS_REVIEW"] else "ALLOWED"
    if rule == "any-flag":
        if c["VIOLATING"] > n / 2:
            return "VIOLATING"
        return "NEEDS_REVIEW" if c["VIOLATING"] + c["NEEDS_REVIEW"] else "ALLOWED"


def main():
    runs = [load(p) for p in sys.argv[1:]]
    ids = sorted(set.intersection(*(set(r) for r in runs)))
    print("models:", [p.split("__")[2] for p in sys.argv[1:]], f"rows: {len(ids)}")
    for rule in ("majority", "strict", "any-flag"):
        rows = []
        for i in ids:
            rs = [run[i] for run in runs]
            rows.append({"gold": rs[0]["gold"], "label": vote([r["label"] for r in rs], rule),
                         "cost_usd": sum(r.get("cost_usd", 0) for r in rs),
                         "latency_ms": max(r.get("latency_ms", 0) for r in rs)})
        m = compute(rows)
        p, s = m["primary"], m["screening"]
        print(f"  {rule:9} P={p['precision']:.2f} R={p['recall']:.2f} FP={p['fp']} | screenR={s['recall']:.2f}"
              f" screenP={s['precision']:.2f} | review={m['review_rate']['all']:.0%} | ${m['cost_usd_per_1000']:.2f}/1k"
              f" | p95={m['latency_ms']['p95'] / 1000:.1f}s")


if __name__ == "__main__":
    main()
