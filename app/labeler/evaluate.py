"""Labeler metrics + offline dev/eval runner.

  python -m app.labeler.evaluate --split dev --sample 40          # development (tune model/prompt here)
  python -m app.labeler.evaluate --split eval --concurrency 4     # fixed 400 (only after freezing config)

Calls label() directly (same code as worker), appends resumable JSONL rows to artifacts/.
"""
import argparse
import hashlib
import json
import math
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from app.config import ROOT_DIR, settings
from app.labeler.core import PROMPT_HASH, clean_posting, label
from app.labeler.model import get_provider
from app.labeler.router import build_history, load_history

LABELS = ["VIOLATING", "NEEDS_REVIEW", "ALLOWED"]


# ---------- Pure evaluation metrics ----------

def prf(tp: int, fp: int, fn: int) -> dict:
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"precision": round(precision, 4), "recall": round(recall, 4), "f1": round(f1, 4),
            "tp": tp, "fp": fp, "fn": fn}


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def compute(rows: list[dict], price_in_per_m: float = 0.0, price_out_per_m: float = 0.0) -> dict:
    """Compute 2x3 confusion matrix, primary/screening P/R/F1, latency p50/p95 & cost/1k."""
    matrix = {"fraud": dict.fromkeys(LABELS, 0), "legit": dict.fromkeys(LABELS, 0)}
    failed = 0
    for row in rows:
        lbl = row.get("label") or "NEEDS_REVIEW"
        if row.get("label") is None:
            failed += 1
        matrix["fraud" if row["gold"] == 1 else "legit"][lbl] += 1

    f, l = matrix["fraud"], matrix["legit"]
    primary = prf(tp=f["VIOLATING"], fp=l["VIOLATING"], fn=f["NEEDS_REVIEW"] + f["ALLOWED"])
    screening = prf(tp=f["VIOLATING"] + f["NEEDS_REVIEW"], fp=l["VIOLATING"] + l["NEEDS_REVIEW"], fn=f["ALLOWED"])
    sr_tp = sum(1 for r in rows if r["gold"] == 1 and (r.get("label") in ("VIOLATING", "NEEDS_REVIEW") or r.get("label") is None or r.get("route") == "review"))
    sr_fp = sum(1 for r in rows if r["gold"] == 0 and (r.get("label") in ("VIOLATING", "NEEDS_REVIEW") or r.get("label") is None or r.get("route") == "review"))
    sr_fn = sum(1 for r in rows if r["gold"] == 1) - sr_tp
    router_routed_allowed = sum(1 for r in rows if r.get("label") == "ALLOWED" and r.get("route") == "review")
    n_fraud, n_legit = sum(f.values()), sum(l.values())

    latencies = [r["latency_ms"] for r in rows if r.get("latency_ms") is not None]
    tokens_in = sum(r.get("input_tokens", 0) for r in rows)
    tokens_out = sum(r.get("output_tokens", 0) for r in rows)
    cost = (tokens_in * price_in_per_m + tokens_out * price_out_per_m) / 1e6

    return {
        "n": len(rows),
        "failed": failed,
        "confusion_matrix": matrix,
        "primary_violating_only": primary,
        "screening_violating_or_review": screening,
        "screening_with_router": prf(tp=sr_tp, fp=sr_fp, fn=sr_fn),
        "router_routed_allowed": router_routed_allowed,
        "false_positive_rate": round(l["VIOLATING"] / n_legit, 4) if n_legit else 0.0,
        "review_rate": {
            "fraud": round(f["NEEDS_REVIEW"] / n_fraud, 4) if n_fraud else 0.0,
            "legit": round(l["NEEDS_REVIEW"] / n_legit, 4) if n_legit else 0.0,
        },
        "latency_ms": {"p50": percentile(latencies, 50), "p95": percentile(latencies, 95)},
        "tokens": {"input": tokens_in, "output": tokens_out},
        "cost_usd_total": round(cost, 4),
        "cost_usd_per_1000": round(cost / len(rows) * 1000, 4) if rows else 0.0,
    }


# ---------- CLI runner ----------

def pick_rows(args) -> list[dict]:
    from utils.dataset import split

    eval_rows, dev_rows = split()
    if args.split == "eval":
        return eval_rows
    rng = random.Random(args.seed)
    fraud = [r for r in dev_rows if r["fraudulent"] == "1"]
    legit = [r for r in dev_rows if r["fraudulent"] == "0"]
    n_fraud = args.sample // 4
    return rng.sample(fraud, n_fraud) + rng.sample(legit, args.sample - n_fraud)


def run_one(row: dict, policy: dict, provider, router_history: dict[str, set[str]] | None = None) -> dict:
    posting = clean_posting(row)  # drops 'fraudulent'
    out = {"job_id": row["job_id"], "gold": int(row["fraudulent"])}
    started = time.perf_counter()
    try:
        result = label(posting, policy, provider, router_history=router_history)
        out.update(result.to_dict())
    except Exception as exc:
        out.update(label=None, error=repr(exc)[:500],
                   latency_ms=int((time.perf_counter() - started) * 1000))
    return out


def _eval_router_history(args, target_rows: list[dict]) -> dict[str, set[str]]:
    if args.split == "eval":
        hist = load_history()
        if hist["contact"] or hist["template"]:
            return hist
    from utils.dataset import split

    _, dev_rows = split()
    exclude = {str(r["job_id"]) for r in target_rows}
    return build_history([r for r in dev_rows if str(r["job_id"]) not in exclude])


def main():
    from utils.dataset import REVISION

    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=["dev", "eval"], default="dev")
    parser.add_argument("--sample", type=int, default=40, help="dev sample size")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--policy", default="policies/v2-s5.json")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--name", default=None, help="output file prefix in artifacts/")
    args = parser.parse_args()

    policy = json.loads((ROOT_DIR / args.policy).read_text())
    provider = get_provider()
    model = getattr(provider, "name", "unknown")
    if model == "mock":
        print("WARNING: LLM_PROVIDER=mock. Output is NOT a model result; do not report it.")

    name = args.name or f"{args.split}_{model.replace('/', '_')}"
    out_path = ROOT_DIR / "artifacts" / f"{name}.jsonl"
    out_path.parent.mkdir(exist_ok=True)

    target_rows = pick_rows(args)
    router_history = _eval_router_history(args, target_rows)
    target_ids = {r["job_id"] for r in target_rows}
    done = {}
    failed_prev = {}
    if out_path.exists():
        for line in out_path.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row["job_id"] not in target_ids:
                continue
            if row.get("label") is not None:
                done[row["job_id"]] = row
                failed_prev.pop(row["job_id"], None)
            elif row["job_id"] not in done:
                failed_prev[row["job_id"]] = row

    rows = [r for r in target_rows if r["job_id"] not in done]
    print(f"{len(done)} already done, {len(rows)} to run with concurrency={args.concurrency}")

    wall = time.perf_counter()
    with open(out_path, "a") as f, ThreadPoolExecutor(args.concurrency) as pool:
        futures = [pool.submit(run_one, r, policy, provider, router_history) for r in rows]
        for i, fut in enumerate(as_completed(futures), 1):
            res = fut.result()
            if res.get("label") is not None:
                done[res["job_id"]] = res
                failed_prev.pop(res["job_id"], None)
            else:
                failed_prev[res["job_id"]] = res
            f.write(json.dumps(res) + "\n")
            f.flush()
            print(f"[{i}/{len(rows)}] {res['job_id']} gold={res['gold']} -> {res.get('label')}"
                  f" {res.get('policy_sections', '')} {res.get('error') or ''}")

    combined = {**failed_prev, **done}
    results = [combined[r["job_id"]] for r in target_rows if r["job_id"] in combined]
    metrics = compute(results, settings.price_input_per_m, settings.price_output_per_m)
    metrics["config"] = {
        "split": args.split, "dataset_revision": REVISION, "provider": settings.llm_provider,
        "model": model, "temperature": settings.llm_temperature, "prompt_hash": PROMPT_HASH,
        "policy_version": policy["version"],
        "policy_hash": hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()[:16],
        "concurrency": args.concurrency, "max_field_chars": settings.max_field_chars,
        "price_input_per_m": settings.price_input_per_m, "price_output_per_m": settings.price_output_per_m,
        "run_wall_s_this_session": round(time.perf_counter() - wall, 1),
        "system_generated_fallbacks": sum(1 for r in results if r.get("system_generated")),
        "repaired": sum(1 for r in results if (r.get("llm_calls") or 0) > 1),
    }
    summary_path = out_path.with_name(f"{name}_summary.json")
    summary_path.write_text(json.dumps(metrics, indent=2))
    print(json.dumps(metrics, indent=2))

    errors = [r for r in results if (r["gold"] == 1) != (r.get("label") == "VIOLATING")]
    print(f"\n{len(errors)} misclassified (primary mapping). First 10:")
    for r in errors[:10]:
        print(f"- {r['job_id']} gold={r['gold']} label={r.get('label')} {r.get('policy_sections')}:"
              f" {(r.get('rationale') or r.get('error') or '')[:160]}")
    print(f"\nwrote {out_path} and {summary_path}")


if __name__ == "__main__":
    main()
