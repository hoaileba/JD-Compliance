"""Offline simulation of "fast model first, heavy model only when needed" on dev_bench.

Both models were already run on every dev_bench row, so each routing rule can be scored without new calls:
final label = heavy label if the rule escalates the row, else the fast label.
Cost = fast cost on all rows + heavy cost on escalated rows. Latency = fast (+ heavy if escalated, sequential).

  python -m experiments.cascade --fast results/dev_bench__compact__anthropic_claude-haiku-5.5.jsonl \
                                --heavy results/dev_bench__compact__anthropic_claude-opus-5.5.jsonl
"""
import argparse
import json

from lab.metrics import compute

HARD = {"§1", "§2", "§3", "§4"}


def unclear_hard(r):
    return any(v == "unclear" for k, v in (r.get("section_checks") or {}).items() if k in HARD)


RULES = {
    "fast only": lambda r: False,
    "escalate NEEDS_REVIEW": lambda r: r["label"] == "NEEDS_REVIEW",
    "escalate §1-4 'unclear'": unclear_hard,
    "escalate NR except §5-only": lambda r: r["label"] == "NEEDS_REVIEW" and r.get("policy_sections") != ["§5"],
    "escalate not ALLOWED": lambda r: r["label"] != "ALLOWED",
    "escalate fallback/repaired": lambda r: r.get("system_generated") or r.get("llm_calls", 1) > 1,
    "heavy only": lambda r: True,
}


def load(path):
    return {r["job_id"]: r for r in map(json.loads, open(path)) if r.get("label")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fast", required=True)
    ap.add_argument("--heavy", required=True)
    args = ap.parse_args()
    fast, heavy = load(args.fast), load(args.heavy)
    ids = sorted(set(fast) & set(heavy))
    print(f"rows: {len(ids)}\n")
    print(f"{'rule':30} {'esc%':>5} {'P':>5} {'R':>5} {'scrR':>5} {'scrP':>5} {'rev%':>5} {'FP':>3}"
          f" {'$/1k':>6} {'p50s':>5} {'p95s':>5}")
    for name, rule in RULES.items():
        rows, esc = [], 0
        for i in ids:
            f, h = fast[i], heavy[i]
            if name == "heavy only":
                r = dict(h)
            elif rule(f):
                esc += 1
                r = {**h, "cost_usd": f["cost_usd"] + h["cost_usd"], "latency_ms": f["latency_ms"] + h["latency_ms"]}
            else:
                r = f
            rows.append(r)
        if name == "heavy only":
            esc = len(ids)
        m = compute(rows)
        p, s = m["primary"], m["screening"]
        print(f"{name:30} {esc / len(ids):5.0%} {p['precision']:5.2f} {p['recall']:5.2f} {s['recall']:5.2f}"
              f" {s['precision']:5.2f} {m['review_rate']['all']:5.0%} {p['fp']:3} {m['cost_usd_per_1000']:6.2f}"
              f" {m['latency_ms']['p50'] / 1000:5.1f} {m['latency_ms']['p95'] / 1000:5.1f}")


if __name__ == "__main__":
    main()
