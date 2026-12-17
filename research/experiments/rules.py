"""Deterministic rule signals (from INSIGHTS.md) used as a ROUTER next to the LLM labeler. They never set the label.

  salary_anomaly    salary_range looks monthly (max < 10k), absurd (max > 500k) or very wide (max >= 3x min)
  bad_contact       an #EMAIL/#URL/#PHONE hash that appeared in confirmed fraud and never in legit, in HISTORY
  fraud_template    same description prefix or same company_profile as a confirmed fraud (and no legit) in HISTORY

HISTORY = labeled dev rows outside dev_bench (gold_train + teacher), i.e. "postings we already know about".
Scored on dev_bench: postings the LLM labeled ALLOWED but a rule fires are sent to review ("rule-routed").

  python -m experiments.rules --llm results/dev_bench__compact__anthropic_claude-haiku-5.5.jsonl
"""
import argparse
import json
import re
from collections import defaultdict

from lab.data import splits

CONTACT = re.compile(r"#(?:EMAIL|URL|PHONE)_[0-9a-f]{8,}#")


def salary_anomaly(row) -> bool:
    m = re.fullmatch(r"\s*(\d+)\s*-\s*(\d+)\s*", row.get("salary_range") or "")
    if not m:
        return False
    lo, hi = int(m.group(1)), int(m.group(2))
    if hi == 0:
        return False
    return hi < 10_000 or hi > 500_000 or (lo > 0 and hi >= 3 * lo)


def text(row) -> str:
    return " ".join(row.get(f) or "" for f in ("company_profile", "description", "requirements", "benefits"))


def keys(row) -> dict[str, set[str]]:
    desc = re.sub(r"\s+", " ", (row.get("description") or "").lower())[:300]
    prof = re.sub(r"\s+", " ", (row.get("company_profile") or "").lower())
    template = set()
    if len(desc) > 50:
        template.add(f"d:{desc}")
    if len(prof) > 50:
        template.add(f"p:{prof}")
    return {"contact": set(CONTACT.findall(text(row))), "template": template}


def build_history(rows):
    seen = {"contact": defaultdict(lambda: [0, 0]), "template": defaultdict(lambda: [0, 0])}
    for r in rows:
        y = int(r["fraudulent"])
        for kind, ks in keys(r).items():
            for k in ks:
                seen[kind][k][y] += 1
    # fraud-only keys: seen in >=1 fraud and 0 legit
    return {kind: {k for k, (legit, fraud) in d.items() if fraud >= 1 and legit == 0} for kind, d in seen.items()}


def signals(row, bad) -> dict[str, bool]:
    k = keys(row)
    return {"salary_anomaly": salary_anomaly(row),
            "bad_contact": bool(k["contact"] & bad["contact"]),
            "fraud_template": bool(k["template"] & bad["template"])}


def report(name, rows):
    f = [r for r in rows if r["gold"] == 1]
    l = [r for r in rows if r["gold"] == 0]
    flagged = [r for r in rows if r["flag"]]
    rec = sum(r["flag"] for r in f) / len(f)
    rev = sum(r["review"] for r in rows) / len(rows)
    prec = sum(r["gold"] for r in flagged) / len(flagged) if flagged else 0
    print(f"{name:42} screenR={rec:.2f} screenP={prec:.2f} review={rev:.0%} legit-review={sum(r['review'] for r in l) / len(l):.0%}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", required=True, help="LLM results JSONL on dev_bench")
    args = ap.parse_args()
    s = splits()
    bad = build_history(s["gold_train"] + s["teacher"])
    llm = {r["job_id"]: r for r in map(json.loads, open(args.llm)) if r.get("label")}
    bench = [r for r in s["dev_bench"] if r["job_id"] in llm]

    # rule-only precision/recall (reference)
    print(f"history: {len(bad['contact'])} fraud-only contacts, {len(bad['template'])} fraud-only templates\n")
    for name in ("salary_anomaly", "bad_contact", "fraud_template"):
        fired = [r for r in bench if signals(r, bad)[name]]
        tp = sum(r["fraudulent"] == "1" for r in fired)
        nf = sum(r["fraudulent"] == "1" for r in bench)
        print(f"rule {name:16} fires on {len(fired):3}  precision {tp / max(1, len(fired)):.2f}  recall {tp / nf:.2f}")
    print()

    def combine(use):
        out = []
        for r in bench:
            lab = llm[r["job_id"]]["label"]
            fire = any(v for k, v in signals(r, bad).items() if k in use)
            review = lab == "NEEDS_REVIEW" or (lab == "ALLOWED" and fire)  # rule only ROUTES allowed -> review
            out.append({"gold": int(r["fraudulent"]), "review": review, "flag": review or lab == "VIOLATING"})
        return out

    report("LLM only", combine(set()))
    for use in ({"salary_anomaly"}, {"bad_contact"}, {"fraud_template"}, {"bad_contact", "fraud_template"},
                {"salary_anomaly", "bad_contact", "fraud_template"}):
        report("LLM + route ALLOWED if " + "+".join(sorted(use)), combine(use))

    # prioritisation inside the review queue
    nr = [r for r in bench if llm[r["job_id"]]["label"] == "NEEDS_REVIEW"]
    hit = [r for r in nr if any(signals(r, bad).values())]
    miss = [r for r in nr if not any(signals(r, bad).values())]
    rate = lambda rs: sum(r["fraudulent"] == "1" for r in rs) / max(1, len(rs))
    print(f"\nreview queue: {len(nr)} items; with a rule signal {len(hit)} (fraud {rate(hit):.0%}),"
          f" without {len(miss)} (fraud {rate(miss):.0%})")


if __name__ == "__main__":
    main()
