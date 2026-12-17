"""Rule router: deterministic lookups against labeled HISTORY. It never sets the label, it only routes.

  bad_contact     an #EMAIL/#URL/#PHONE hash seen in confirmed fraud and never in legit
  fraud_template  same description prefix or same company_profile as a confirmed fraud (and no legit)
Use: an LLM-ALLOWED posting with a signal goes to the review queue; signals also sort the queue.
History must not contain the postings being scored (dev_bench -> gold_train+teacher; eval -> all dev).
"""
import re
from collections import defaultdict

CONTACT = re.compile(r"#(?:EMAIL|URL|PHONE)_[0-9a-f]{8,}#")
TEXT = ("company_profile", "description", "requirements", "benefits")


def keys(row: dict) -> dict[str, set[str]]:
    desc = re.sub(r"\s+", " ", (row.get("description") or "").lower())[:300]
    prof = re.sub(r"\s+", " ", (row.get("company_profile") or "").lower())
    template = set()
    if len(desc) > 50:
        template.add(f"d:{desc}")
    if len(prof) > 50:
        template.add(f"p:{prof}")
    contact = set(CONTACT.findall(" ".join(row.get(f) or "" for f in TEXT)))
    return {"contact": contact, "template": template}


def build_history(rows: list[dict]) -> dict[str, set[str]]:
    """Keys seen in >= 1 fraud and 0 legit postings."""
    seen = {"contact": defaultdict(lambda: [0, 0]), "template": defaultdict(lambda: [0, 0])}
    for r in rows:
        y = int(r["fraudulent"])
        for kind, ks in keys(r).items():
            for k in ks:
                seen[kind][k][y] += 1
    return {kind: {k for k, (legit, fraud) in d.items() if fraud and not legit} for kind, d in seen.items()}


def signals(row: dict, bad: dict[str, set[str]]) -> list[str]:
    k = keys(row)
    return [name for name, kind in (("bad_contact", "contact"), ("fraud_template", "template")) if k[kind] & bad[kind]]


def route(label: str, sigs: list[str]) -> str:
    """'review' if a human must look at it, 'auto' otherwise. VIOLATING goes to the takedown queue as before."""
    if label == "NEEDS_REVIEW" or (label == "ALLOWED" and sigs):
        return "review"
    return "auto"
