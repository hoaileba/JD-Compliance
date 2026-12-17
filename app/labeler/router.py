"""S5 deterministic rule router: flags repeat fraud contacts/templates without changing the AI label."""
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path

from app.config import settings

CONTACT_RE = re.compile(r"#(?:EMAIL|URL|PHONE)_[0-9a-f]{8,}#")
TEXT_FIELDS_ROUTER = ("company_profile", "description", "requirements", "benefits")

_cache: dict[str, tuple[float, dict[str, set[str]]]] = {}


def _hash_template(kind: str, text: str) -> str:
    return hashlib.sha256(f"{kind}:{text}".encode()).hexdigest()[:16]


def extract_keys(posting: dict) -> dict[str, set[str]]:
    """Extract anonymized contact tokens and normalized description/profile template hashes."""
    desc = re.sub(r"\s+", " ", (posting.get("description") or "").lower())[:300]
    prof = re.sub(r"\s+", " ", (posting.get("company_profile") or "").lower())
    template: set[str] = set()
    if len(desc) > 50:
        template.add(_hash_template("d", desc))
    if len(prof) > 50:
        template.add(_hash_template("p", prof))
    joined = " ".join(posting.get(f) or "" for f in TEXT_FIELDS_ROUTER if isinstance(posting.get(f), str))
    return {"contact": set(CONTACT_RE.findall(joined)), "template": template}


def build_history(rows: list[dict]) -> dict[str, set[str]]:
    """Build key sets seen in >= 1 confirmed fraud/violating posting and 0 legit/approved postings."""
    seen = {"contact": defaultdict(lambda: [0, 0]), "template": defaultdict(lambda: [0, 0])}
    for r in rows:
        y = int(r["fraudulent"])
        for kind, ks in extract_keys(r).items():
            for k in ks:
                seen[kind][k][y] += 1
    return {kind: {k for k, (legit, fraud) in d.items() if fraud and not legit} for kind, d in seen.items()}


def load_history(path: str | None = None) -> dict[str, set[str]]:
    """Load precomputed dev-only fraud router history (cached by mtime)."""
    target = settings.router_history_path if path is None else path
    if not target:
        return {"contact": set(), "template": set()}
    p = Path(target)
    if not p.exists():
        return {"contact": set(), "template": set()}
    mtime = p.stat().st_mtime
    cached = _cache.get(str(p))
    if cached is not None and cached[0] == mtime:
        return cached[1]
    data = json.loads(p.read_text(encoding="utf-8"))
    hist = {"contact": set(data.get("contact", ())), "template": set(data.get("template", ()))}
    _cache[str(p)] = (mtime, hist)
    return hist


def merge_history(base: dict[str, set[str]], extra: dict[str, set[str]]) -> dict[str, set[str]]:
    return {
        "contact": base.get("contact", set()) | extra.get("contact", set()),
        "template": base.get("template", set()) | extra.get("template", set()),
    }


def detect_signals(posting: dict, history: dict[str, set[str]] | None) -> list[str]:
    if not history:
        return []
    k = extract_keys(posting)
    return [
        name
        for name, kind in (("bad_contact", "contact"), ("fraud_template", "template"))
        if k[kind] & history.get(kind, set())
    ]


def route_decision(label: str, sigs: list[str]) -> str:
    """Return 'review' if analyst review is needed, else 'auto'. Never mutates the label."""
    if label == "NEEDS_REVIEW" or (label == "ALLOWED" and sigs):
        return "review"
    return "auto"
