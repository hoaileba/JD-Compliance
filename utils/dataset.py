"""Download the EMSCAD dataset (pinned revision) and assert the fixed eval / dev split.

Run once:  python -m utils.dataset
"""
import csv
import json
import sys
import urllib.request

from app.config import ROOT_DIR

DATASET = "victor/real-or-fake-fake-jobposting-prediction"
REVISION = "a751f55136a26da3c36e26aa207a9e187ca24b45"
URL = f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}/fake_job_postings.csv"
CSV_PATH = ROOT_DIR / "data" / "raw" / "fake_job_postings.csv"
EVAL_IDS_PATH = ROOT_DIR / "data" / "eval_ids.json"

csv.field_size_limit(sys.maxsize)


def download() -> None:
    if CSV_PATH.exists():
        return
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    print(f"downloading {URL}")
    urllib.request.urlretrieve(URL, CSV_PATH)


def load_rows() -> list[dict]:
    download()
    with open(CSV_PATH, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def split() -> tuple[list[dict], list[dict]]:
    """Return (eval_rows, dev_rows). Mapping uses the real job_id column, never row positions."""
    rows = load_rows()
    eval_ids = {str(i) for i in json.loads(EVAL_IDS_PATH.read_text())}
    by_id = {r["job_id"]: r for r in rows}

    assert len(rows) == 17880, f"expected 17,880 rows, got {len(rows)}"
    assert len(by_id) == len(rows), "job_id is not unique"
    assert sum(r["fraudulent"] == "1" for r in rows) == 866, "expected 866 fraudulent rows"
    assert len(eval_ids) == 400, "eval ids must be 400 unique ids"
    missing = eval_ids - by_id.keys()
    assert not missing, f"eval ids not in dataset: {sorted(missing)[:10]}"

    eval_rows = [by_id[i] for i in sorted(eval_ids, key=int)]
    dev_rows = [r for r in rows if r["job_id"] not in eval_ids]
    assert sum(r["fraudulent"] == "1" for r in eval_rows) == 100, "eval set must have 100 fraudulent"
    assert len(dev_rows) == 17480
    return eval_rows, dev_rows


if __name__ == "__main__":
    eval_rows, dev_rows = split()
    print(f"OK  revision={REVISION}")
    print(f"    eval={len(eval_rows)} (fraud={sum(r['fraudulent'] == '1' for r in eval_rows)})"
          f"  dev={len(dev_rows)} (fraud={sum(r['fraudulent'] == '1' for r in dev_rows)})")
