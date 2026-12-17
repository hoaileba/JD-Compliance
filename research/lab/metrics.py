"""Metrics required by the brief. Primary: VIOLATING = fraud. Screening: VIOLATING or NEEDS_REVIEW.
Rows without a label (operational failure) count as NEEDS_REVIEW and are reported in `failed`."""
import math

LABELS = ["VIOLATING", "NEEDS_REVIEW", "ALLOWED"]


def prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return {"precision": round(p, 4), "recall": round(r, 4), "f1": round(f, 4), "tp": tp, "fp": fp, "fn": fn}


def percentile(values, p):
    if not values:
        return 0.0
    s = sorted(values)
    return s[max(1, math.ceil(p / 100 * len(s))) - 1]


def compute(rows: list[dict]) -> dict:
    m = {"fraud": dict.fromkeys(LABELS, 0), "legit": dict.fromkeys(LABELS, 0)}
    failed = 0
    for r in rows:
        if r.get("label") is None:
            failed += 1
        m["fraud" if r["gold"] == 1 else "legit"][r.get("label") or "NEEDS_REVIEW"] += 1
    f, l = m["fraud"], m["legit"]
    nf, nl = sum(f.values()), sum(l.values())
    lat = [r["latency_ms"] for r in rows if r.get("latency_ms") is not None]
    cost = sum(r.get("cost_usd", 0.0) for r in rows)
    return {
        "n": len(rows), "failed": failed,
        "system_fallbacks": sum(1 for r in rows if r.get("system_generated")),
        "repaired": sum(1 for r in rows if r.get("repaired_after") or (r.get("variant") not in ("fanout", "agent") and (r.get("llm_calls") or 0) > 1)),
        "confusion_matrix": m,
        "primary": prf(f["VIOLATING"], l["VIOLATING"], f["NEEDS_REVIEW"] + f["ALLOWED"]),
        "screening": prf(f["VIOLATING"] + f["NEEDS_REVIEW"], l["VIOLATING"] + l["NEEDS_REVIEW"], f["ALLOWED"]),
        # per predicted label against its natural gold class (NEEDS_REVIEW has none: report its fraud share)
        "per_label": {"VIOLATING_vs_fraud": prf(f["VIOLATING"], l["VIOLATING"], nf - f["VIOLATING"]),
                      "ALLOWED_vs_legit": prf(l["ALLOWED"], f["ALLOWED"], nl - l["ALLOWED"]),
                      "NEEDS_REVIEW_fraud_share": round(f["NEEDS_REVIEW"] / max(1, f["NEEDS_REVIEW"] + l["NEEDS_REVIEW"]), 4)},
        # human workload if fraud were 4.8% of traffic (dataset prevalence) instead of eval's 25%
        "review_rate_at_4_8pct": round((l["NEEDS_REVIEW"] / nl if nl else 0) * 0.952
                                       + (f["NEEDS_REVIEW"] / nf if nf else 0) * 0.048, 4),
        "fpr_violating": round(l["VIOLATING"] / nl, 4) if nl else 0.0,
        "review_rate": {"fraud": round(f["NEEDS_REVIEW"] / nf, 4) if nf else 0.0,
                        "legit": round(l["NEEDS_REVIEW"] / nl, 4) if nl else 0.0,
                        "all": round((f["NEEDS_REVIEW"] + l["NEEDS_REVIEW"]) / len(rows), 4) if rows else 0.0},
        "latency_ms": {"p50": percentile(lat, 50), "p95": percentile(lat, 95), "mean": round(sum(lat) / len(lat)) if lat else 0},
        "tokens": {"input": sum(r.get("input_tokens", 0) for r in rows),
                   "output": sum(r.get("output_tokens", 0) for r in rows)},
        "cost_usd_total": round(cost, 4),
        "cost_usd_per_1000": round(cost / len(rows) * 1000, 4) if rows else 0.0,
    }
