"""Dataset loading and the fixed splits used by every experiment.

  eval        the 400 fixed ids from the brief. Only touched by frozen configs.
  dev_bench   200 dev rows (50 fraud / 150 legit, same 25% prevalence as eval): choose prompt/model here.
  teacher     2,000 other dev rows (500 fraud / 1,500 legit): labeled by the LLM to train small models.
  gold_train  every remaining dev row: for models trained on the historical gold label.
All dev splits are disjoint from each other and from eval; seeds are fixed.
"""
import csv
import json
import random
import sys
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSV_PATH = ROOT / "data" / "fake_job_postings.csv"
DATASET_REVISION = "a751f55136a26da3c36e26aa207a9e187ca24b45"

TEXT_FIELDS = ["title", "company_profile", "description", "requirements", "benefits"]
META_FIELDS = ["location", "department", "salary_range", "employment_type", "required_experience",
               "required_education", "industry", "function", "telecommuting", "has_company_logo", "has_questions"]
FLAG_FIELDS = {"telecommuting", "has_company_logo", "has_questions"}

csv.field_size_limit(sys.maxsize)


def clean_posting(row: dict) -> dict:
    """Model input: known fields only, '' -> None, flags as int. The gold label is dropped here."""
    out = {}
    for field in TEXT_FIELDS + META_FIELDS:
        value = row.get(field)
        if isinstance(value, str) and value.strip() == "":
            value = None
        if field in FLAG_FIELDS and value is not None:
            value = int(value)
        out[field] = value
    return out


@lru_cache
def splits() -> dict[str, list[dict]]:
    with open(CSV_PATH, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    eval_ids = {str(i) for i in json.loads((ROOT / "data" / "eval_ids.json").read_text())}
    by_id = {r["job_id"]: r for r in rows}
    assert len(rows) == 17880 and len(by_id) == 17880
    assert sum(r["fraudulent"] == "1" for r in rows) == 866
    assert len(eval_ids) == 400 and eval_ids <= by_id.keys()

    eval_rows = [by_id[i] for i in sorted(eval_ids, key=int)]
    assert sum(r["fraudulent"] == "1" for r in eval_rows) == 100
    dev = [r for r in rows if r["job_id"] not in eval_ids]
    assert len(dev) == 17480

    rng = random.Random(2026)
    fraud = [r for r in dev if r["fraudulent"] == "1"]
    legit = [r for r in dev if r["fraudulent"] == "0"]
    rng.shuffle(fraud)
    rng.shuffle(legit)
    dev_bench = fraud[:50] + legit[:150]
    teacher = fraud[50:550] + legit[150:1650]
    used = {r["job_id"] for r in dev_bench + teacher}
    gold_train = [r for r in dev if r["job_id"] not in used]
    return {"eval": eval_rows, "dev_bench": dev_bench, "teacher": teacher, "gold_train": gold_train}


def text_of(posting: dict) -> str:
    """Flat text for small models (title + text fields + a few metadata values)."""
    parts = [f"{f}: {posting[f]}" for f in TEXT_FIELDS + META_FIELDS if posting.get(f) is not None]
    return "\n".join(parts)


def load_policy(version: str) -> dict:
    return json.loads((ROOT / "policies" / f"{version}.json").read_text())


if __name__ == "__main__":
    for name, rows in splits().items():
        print(f"{name:11} n={len(rows):6} fraud={sum(r['fraudulent'] == '1' for r in rows)}")
