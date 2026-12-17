"""Submit a sample of DEVELOPMENT postings (never eval ids) to the API to populate the UI.

  python -m utils.seed_dev --n 30 [--api http://localhost:8000]
"""
import argparse
import random

import httpx

from app.labeler import clean_posting
from utils.dataset import split


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=30)
    parser.add_argument("--seed", type=int, default=11)
    parser.add_argument("--api", default="http://localhost:8000")
    args = parser.parse_args()

    _, dev = split()
    rng = random.Random(args.seed)
    fraud = [r for r in dev if r["fraudulent"] == "1"]
    legit = [r for r in dev if r["fraudulent"] == "0"]
    rows = rng.sample(fraud, args.n // 3) + rng.sample(legit, args.n - args.n // 3)

    postings = [{"job_id": r["job_id"], **clean_posting(r)} for r in rows]
    r = httpx.post(f"{args.api}/api/batches", json={"postings": postings}, timeout=60)
    r.raise_for_status()
    print(f"batch {r.json()['batch_id']} with {len(postings)} postings queued")


if __name__ == "__main__":
    main()
