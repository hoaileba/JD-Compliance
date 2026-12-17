"""Pick few-shot candidates from gold_train (never dev_bench/eval) and label them with a stronger model.

  python -m experiments.fewshot_build            -> writes results/fewshot_candidates.jsonl for manual review
Buckets (what each demo should teach):
  A fraud with explicit §1-§4 text      -> VIOLATING with verbatim quote
  B fraud, no profile, nothing else     -> NEEDS_REVIEW (§5 alone)
  C legit, full profile + logo          -> ALLOWED
  D legit, profile but no logo/salary   -> ALLOWED (missing fields are weak signals)
"""
import json
import random
import re
from concurrent.futures import ThreadPoolExecutor

from lab.data import ROOT, clean_posting, load_policy, splits
from lab.labeler import label

SIGNAL = re.compile(r"\b(fee|western union|moneygram|wire transfer|bank (account|details)|ssn|social security"
                    r"|reship|package|payment processing|starter kit|gift card)\b", re.I)


def txt(r):
    return " ".join(r.get(f) or "" for f in ("company_profile", "description", "requirements", "benefits"))


def main():
    rows = splits()["gold_train"]
    rng = random.Random(7)
    rng.shuffle(rows)
    fraud = [r for r in rows if r["fraudulent"] == "1"]
    legit = [r for r in rows if r["fraudulent"] == "0"]
    buckets = {
        "A": [r for r in fraud if SIGNAL.search(txt(r))][:8],
        "B": [r for r in fraud if not (r["company_profile"] or "").strip() and not SIGNAL.search(txt(r))][:4],
        "C": [r for r in legit if len(r["company_profile"] or "") > 200 and r["has_company_logo"] == "1"][:3],
        "D": [r for r in legit if len(r["company_profile"] or "") > 200 and r["has_company_logo"] == "0"
              and not r["salary_range"]][:3],
    }
    policy = load_policy("v1")
    jobs = [(b, r) for b, rs in buckets.items() for r in rs]
    with ThreadPoolExecutor(8) as pool:
        outs = list(pool.map(lambda j: label(clean_posting(j[1]), policy, "anthropic/claude-sonnet-5.5", "compact"), jobs))
    with open(ROOT / "results" / "fewshot_candidates.jsonl", "w") as f:
        for (b, r), o in zip(jobs, outs):
            f.write(json.dumps({"bucket": b, "job_id": r["job_id"], "gold": int(r["fraudulent"]), **o}) + "\n")
            print(b, r["job_id"], "gold", r["fraudulent"], "->", o["label"], o["policy_sections"],
                  "| ev:", [e["quote"][:60] for e in o["evidence"]], "| sys" if o["system_generated"] else "")


if __name__ == "__main__":
    main()
