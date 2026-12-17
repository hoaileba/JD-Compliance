"""Run the LLM labeler on a split.  Resumable (JSONL), concurrent, measured cost from OpenRouter.

  python -m experiments.run_llm --split dev_bench --model anthropic/claude-haiku-5.5 --variant compact
  python -m experiments.run_llm --split eval ...     # refused unless results/FROZEN.json matches

Writes results/<name>.jsonl and results/<name>.summary.json
"""
import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from lab.data import DATASET_REVISION, ROOT, clean_posting, load_policy, splits
from lab.agent import label_agent
from lab.labeler import label, label_fanout, label_raw
from lab.router import build_history
from lab.metrics import compute
from lab.prompts import prompt_hash

RESULTS = ROOT / "results"


def check_frozen(model: str, variant: str, policy: str, raw: bool) -> None:
    """eval is allowed only for configs frozen BEFORE the run: FROZEN.json (S3) or an entry of FROZEN_LADDER.json."""
    want = {"model": model, "variant": variant, "policy": policy, "raw": raw,
            "prompt_hash": prompt_hash(variant, load_policy(policy)["version"])}
    frozen = [json.loads((RESULTS / "FROZEN.json").read_text()) | {"policy": "v1", "raw": False}]
    ladder = RESULTS / "FROZEN_LADDER.json"
    if ladder.exists():
        frozen += json.loads(ladder.read_text())["eval_configs"]
    if not any(all(f.get(k) == v for k, v in want.items()) for f in frozen):
        raise SystemExit(f"refusing eval: config {want} is not frozen (FROZEN.json / FROZEN_LADDER.json)")


def run_one(row, policy, model, variant, raw, history=None):
    base = {"job_id": row["job_id"], "gold": int(row["fraudulent"])}
    t0 = time.perf_counter()
    try:
        if variant == "agent":
            return {**base, **label_agent(clean_posting(row), policy, model, history)}
        if variant == "fanout":
            return {**base, **label_fanout(clean_posting(row), policy, model)}
        if raw:
            return {**base, **label_raw(clean_posting(row), policy, model, variant)}
        return {**base, **label(clean_posting(row), policy, model, variant)}
    except Exception as exc:  # operational failure: keep the row, no label
        return {**base, "label": None, "error": repr(exc)[:300], "latency_ms": int((time.perf_counter() - t0) * 1000)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", required=True, choices=["dev_bench", "teacher", "eval"])
    ap.add_argument("--model", required=True)
    ap.add_argument("--variant", default="compact", choices=["baseline", "compact", "fewshot", "fanout", "agent"])
    ap.add_argument("--raw", action="store_true", help="S1: no harness (no repair, no fallback, label shipped as-is)")
    ap.add_argument("--policy", default="v1")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--name")
    args = ap.parse_args()
    if args.split == "eval":
        check_frozen(args.model, args.variant, args.policy, args.raw)

    name = args.name or f"{args.split}__{args.variant}__{args.model.replace('/', '_')}"
    out_path = RESULTS / f"{name}.jsonl"
    done = {}
    if out_path.exists():
        for line in out_path.read_text().splitlines():
            r = json.loads(line)
            if r.get("label") is not None:
                done[r["job_id"]] = r
    rows = splits()[args.split]
    if args.limit:
        rows = rows[: args.limit]
    todo = [r for r in rows if r["job_id"] not in done]
    policy = load_policy(args.policy)
    history = None
    if args.variant == "agent":  # same history rule as the router: never contains the rows being scored
        s = splits()
        hist_rows = s["gold_train"] + s["teacher"] + ([] if args.split == "dev_bench" else s["dev_bench"])
        history = build_history(hist_rows)
    print(f"{name}: {len(done)} done, {len(todo)} to run (concurrency {args.concurrency})", flush=True)

    t0 = time.perf_counter()
    with open(out_path, "a") as f, ThreadPoolExecutor(args.concurrency) as pool:
        futures = [pool.submit(run_one, r, policy, args.model, args.variant, args.raw, history) for r in todo]
        for i, fut in enumerate(as_completed(futures), 1):
            res = fut.result()
            done[res["job_id"]] = res
            f.write(json.dumps(res) + "\n")
            f.flush()
            if i % 25 == 0 or i == len(todo):
                print(f"  {i}/{len(todo)}", flush=True)
    wall = time.perf_counter() - t0

    ids = {r["job_id"] for r in rows}
    results = [done[i] for i in ids if i in done]
    summary = compute(results)
    summary["config"] = {"split": args.split, "model": args.model, "variant": args.variant,
                         "prompt_hash": prompt_hash(args.variant, policy["version"]), "policy": args.policy, "raw": args.raw,
                         "dataset_revision": DATASET_REVISION, "concurrency": args.concurrency,
                         "wall_s_this_run": round(wall, 1), "rows_this_run": len(todo),
                         "throughput_per_s": round(len(todo) / wall, 2) if todo and wall else None}
    (RESULTS / f"{name}.summary.json").write_text(json.dumps(summary, indent=2))
    p, s = summary["primary"], summary["screening"]
    print(f"{name}: P={p['precision']} R={p['recall']} F1={p['f1']} | screen R={s['recall']} P={s['precision']}"
          f" | review={summary['review_rate']} | p50={summary['latency_ms']['p50']} p95={summary['latency_ms']['p95']}"
          f" | ${summary['cost_usd_per_1000']}/1k | repaired={summary['repaired']} fallback={summary['system_fallbacks']}"
          f" failed={summary['failed']}")


if __name__ == "__main__":
    main()
