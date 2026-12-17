"""Lightweight stress & load test against a running API (Docker Compose).

Measures:
  1. Online burst (POST /api/postings -> poll until done): ingest p50/p95, end-to-end p50/p95 (SLO <= 60s), throughput.
  2. Batch submission (POST /api/batches -> poll until done): batch ingest & drain throughput.
  3. Redis hot read cache (GET /api/postings/{job_id}/latest): read p50/p95, QPS, cache hit ratio.

Usage:
  python -m stress_test.run --mode mixed --total 100 --concurrency 10
  python -m stress_test.run --mode batch --total 200 --batch-size 25 --concurrency 4
  python -m stress_test.run --mode read-cache --reads 300 --concurrency 20
"""
import argparse
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx

from app.labeler import percentile


def _synthetic_posting(run_id: str, idx: int) -> dict:
    return {
        "job_id": f"stress-{run_id}-{idx}",
        "title": f"Operations Coordinator #{idx}",
        "company_profile": "Acme Logistics is an established regional supply-chain firm.",
        "description": (
            f"Stress test posting {run_id}-{idx}. Full-time office role coordinating deliveries. "
            "Apply directly through the job board."
        ),
        "requirements": "1+ year of administrative experience.",
        "salary_range": "45000-55000",
        "employment_type": "Full-time",
        "telecommuting": 0,
        "has_company_logo": 1,
        "has_questions": 1,
    }


def _poll_task(client: httpx.Client, task_id: int, submitted_at: float, timeout_s: float) -> tuple[str, float]:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        resp = client.get(f"/api/tasks/{task_id}")
        if resp.status_code == 200:
            st = resp.json().get("status")
            if st in ("done", "failed"):
                return st, (time.perf_counter() - submitted_at) * 1000.0
        time.sleep(0.2)
    return "timeout", (time.perf_counter() - submitted_at) * 1000.0


def run_online(client: httpx.Client, total: int, concurrency: int, timeout_s: float, run_id: str) -> dict:
    ingest_ms: list[float] = []
    submitted: list[tuple[int, str, float]] = []
    submit_errors = 0

    def _submit_one(i: int):
        t0 = time.perf_counter()
        payload = _synthetic_posting(run_id, i)
        r = client.post("/api/postings", json=payload)
        elapsed = (time.perf_counter() - t0) * 1000.0
        r.raise_for_status()
        body = r.json()
        return body["task_id"], body["job_id"], t0, elapsed

    wall_start = time.perf_counter()
    with ThreadPoolExecutor(concurrency) as pool:
        futs = [pool.submit(_submit_one, i) for i in range(total)]
        for fut in as_completed(futs):
            try:
                task_id, job_id, t0, ms = fut.result()
                ingest_ms.append(ms)
                submitted.append((task_id, job_id, t0))
            except Exception:
                submit_errors += 1

    e2e_ms: list[float] = []
    counts = {"done": 0, "failed": 0, "timeout": 0}
    with ThreadPoolExecutor(min(concurrency, 20)) as pool:
        futs = [pool.submit(_poll_task, client, tid, t0, timeout_s) for tid, _, t0 in submitted]
        for fut in as_completed(futs):
            st, ms = fut.result()
            counts[st] = counts.get(st, 0) + 1
            if st == "done":
                e2e_ms.append(ms)

    wall_s = time.perf_counter() - wall_start
    p95_e2e = round(percentile(e2e_ms, 95), 1)
    return {
        "mode": "online",
        "total": total,
        "concurrency": concurrency,
        "submit_errors": submit_errors,
        "counts": counts,
        "wall_s": round(wall_s, 2),
        "throughput_postings_per_s": round(counts["done"] / wall_s, 2) if wall_s > 0 else 0.0,
        "ingest_ms": {"p50": round(percentile(ingest_ms, 50), 1), "p95": round(percentile(ingest_ms, 95), 1)},
        "e2e_ms": {"p50": round(percentile(e2e_ms, 50), 1), "p95": p95_e2e},
        "slo_p95_le_60s": (
            counts["done"] == total
            and counts["failed"] == 0
            and counts["timeout"] == 0
            and submit_errors == 0
            and p95_e2e <= 60_000
        ),
        "job_ids": [jid for _, jid, _ in submitted],
    }


def run_batch(client: httpx.Client, total: int, batch_size: int, concurrency: int,
              timeout_s: float, run_id: str) -> dict:
    postings = [_synthetic_posting(run_id, i) for i in range(total)]
    chunks = [postings[i:i + batch_size] for i in range(0, len(postings), batch_size)]
    ingest_ms: list[float] = []
    task_pairs: list[tuple[int, str, float]] = []
    submit_errors = 0

    def _submit_chunk(chunk: list[dict]):
        t0 = time.perf_counter()
        r = client.post("/api/batches", json={"postings": chunk})
        ms = (time.perf_counter() - t0) * 1000.0
        r.raise_for_status()
        tids = r.json()["task_ids"]
        return list(zip(tids, [p["job_id"] for p in chunk], [t0] * len(tids))), ms

    wall_start = time.perf_counter()
    with ThreadPoolExecutor(concurrency) as pool:
        futs = [pool.submit(_submit_chunk, c) for c in chunks]
        for fut in as_completed(futs):
            try:
                pairs, ms = fut.result()
                ingest_ms.append(ms)
                task_pairs.extend(pairs)
            except Exception:
                submit_errors += 1

    e2e_ms: list[float] = []
    counts = {"done": 0, "failed": 0, "timeout": 0}
    with ThreadPoolExecutor(min(concurrency * 2, 20)) as pool:
        futs = [pool.submit(_poll_task, client, tid, t0, timeout_s) for tid, _, t0 in task_pairs]
        for fut in as_completed(futs):
            st, ms = fut.result()
            counts[st] = counts.get(st, 0) + 1
            if st == "done":
                e2e_ms.append(ms)

    wall_s = time.perf_counter() - wall_start
    p95_e2e = round(percentile(e2e_ms, 95), 1)
    return {
        "mode": "batch",
        "total": total,
        "batch_size": batch_size,
        "batches": len(chunks),
        "submit_errors": submit_errors,
        "counts": counts,
        "wall_s": round(wall_s, 2),
        "throughput_postings_per_s": round(counts["done"] / wall_s, 2) if wall_s > 0 else 0.0,
        "batch_ingest_ms": {"p50": round(percentile(ingest_ms, 50), 1), "p95": round(percentile(ingest_ms, 95), 1)},
        "e2e_ms": {"p50": round(percentile(e2e_ms, 50), 1), "p95": p95_e2e},
        "slo_p95_le_60s": (
            counts["done"] == total
            and counts["failed"] == 0
            and counts["timeout"] == 0
            and submit_errors == 0
            and p95_e2e <= 60_000
        ),
        "job_ids": [jid for _, jid, _ in task_pairs],
    }


def run_read_cache(client: httpx.Client, job_ids: list[str], reads: int, concurrency: int) -> dict:
    if not job_ids:
        return {"mode": "read-cache", "error": "no completed job_ids available to query"}

    lat_ms: list[float] = []
    hits = misses = errors = 0

    def _read_one(i: int):
        jid = job_ids[i % len(job_ids)]
        t0 = time.perf_counter()
        r = client.get(f"/api/postings/{jid}/latest")
        ms = (time.perf_counter() - t0) * 1000.0
        r.raise_for_status()
        return r.json().get("cache"), ms

    wall_start = time.perf_counter()
    with ThreadPoolExecutor(concurrency) as pool:
        futs = [pool.submit(_read_one, i) for i in range(reads)]
        for fut in as_completed(futs):
            try:
                cache_state, ms = fut.result()
                lat_ms.append(ms)
                if cache_state == "hit":
                    hits += 1
                else:
                    misses += 1
            except Exception:
                errors += 1

    wall_s = time.perf_counter() - wall_start
    ok = hits + misses
    return {
        "mode": "read-cache",
        "reads": reads,
        "concurrency": concurrency,
        "hits": hits,
        "misses": misses,
        "errors": errors,
        "hit_rate": round(hits / ok, 4) if ok else 0.0,
        "qps": round(ok / wall_s, 1) if wall_s > 0 else 0.0,
        "latency_ms": {"p50": round(percentile(lat_ms, 50), 2), "p95": round(percentile(lat_ms, 95), 2)},
    }


def main():
    parser = argparse.ArgumentParser(description="Stress test ALICE API, queues, writer & Redis cache.")
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--mode", choices=["online", "batch", "read-cache", "mixed"], default="mixed")
    parser.add_argument("--total", type=int, default=50, help="total postings to submit")
    parser.add_argument("--batch-size", type=int, default=10, help="postings per batch (batch mode)")
    parser.add_argument("--reads", type=int, default=200, help="GET /latest requests (read-cache / mixed)")
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--timeout", type=float, default=120.0, help="seconds to wait per task")
    parser.add_argument("--save", default=None, help="optional path to save JSON report")
    args = parser.parse_args()

    run_id = uuid.uuid4().hex[:6]
    client = httpx.Client(base_url=args.api, timeout=30.0)
    health = client.get("/health").json()
    print(f"target={args.api} health={health} run_id={run_id}")

    report: dict = {"target": args.api, "health": health, "run_id": run_id, "results": {}}
    job_ids: list[str] = []

    if args.mode in ("online", "mixed"):
        res = run_online(client, args.total, args.concurrency, args.timeout, run_id)
        job_ids = res.pop("job_ids")
        report["results"]["online"] = res

    if args.mode == "batch":
        res = run_batch(client, args.total, args.batch_size, args.concurrency, args.timeout, run_id)
        job_ids = res.pop("job_ids")
        report["results"]["batch"] = res

    if args.mode in ("read-cache", "mixed"):
        if not job_ids:
            items = client.get("/api/postings", params={"page_size": 50}).json().get("items", [])
            job_ids = [i["job_id"] for i in items if i.get("status") == "done"]
        report["results"]["read_cache"] = run_read_cache(client, job_ids, args.reads, args.concurrency)

    print(json.dumps(report, indent=2))
    if args.save:
        Path(args.save).parent.mkdir(parents=True, exist_ok=True)
        Path(args.save).write_text(json.dumps(report, indent=2))
        print(f"saved report to {args.save}")


if __name__ == "__main__":
    main()
