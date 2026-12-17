"""Tiny CPU models (TF-IDF + logistic regression). Train on dev only, pick thresholds on dev_bench.

  gold     learns the historical fraud label from 17,280 dev rows -> fraud risk score.
           Reference baseline + review-queue ranking signal. Cannot produce evidence, so never the labeler.
  teacher  learns the LLM's policy decision (ALLOWED vs not) from the 2,000 teacher rows -> router score
           ("will the LLM flag this?"), i.e. a distilled copy of the policy labeler.

  python -m experiments.small_tfidf --teacher results/teacher__....jsonl
Writes results/small_tfidf.json and per-row scores results/scores_tfidf_<kind>.json
"""
import argparse
import json
import time

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.pipeline import make_pipeline

from lab.data import ROOT, clean_posting, splits, text_of

RESULTS = ROOT / "results"


def require_frozen():
    """Eval metrics only after the config is frozen on dev (same rule as the LLM runner)."""
    if not (ROOT / "results" / "FROZEN.json").exists():
        raise SystemExit("refusing to score the eval set: results/FROZEN.json not found")


def texts(rows):
    return [text_of(clean_posting(r)) for r in rows]


def make_model():
    return make_pipeline(
        TfidfVectorizer(ngram_range=(1, 2), min_df=2, max_features=200_000, sublinear_tf=True),
        LogisticRegression(C=4.0, class_weight="balanced", max_iter=2000),
    )


def best_threshold(y, p):
    best = (0.0, 0.5)
    for t in np.linspace(0.05, 0.95, 91):
        pred = p >= t
        tp, fp, fn = (pred & (y == 1)).sum(), (pred & (y == 0)).sum(), (~pred & (y == 1)).sum()
        f1 = 2 * tp / (2 * tp + fp + fn) if tp else 0.0
        best = max(best, (f1, float(t)))
    return best[1]


def binary_report(y, p, t):
    pred = p >= t
    tp, fp, fn = int((pred & (y == 1)).sum()), int((pred & (y == 0)).sum()), int((~pred & (y == 1)).sum())
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    return {"threshold": round(t, 3), "precision": round(prec, 4), "recall": round(rec, 4),
            "f1": round(2 * prec * rec / (prec + rec), 4) if prec + rec else 0.0, "tp": tp, "fp": fp, "fn": fn,
            "roc_auc": round(roc_auc_score(y, p), 4), "pr_auc": round(average_precision_score(y, p), 4)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--teacher", help="JSONL of LLM labels on the teacher split")
    args = ap.parse_args()
    require_frozen()
    s = splits()
    out = {}

    # --- gold-trained fraud risk ---
    train = s["gold_train"] + s["teacher"]
    y_train = np.array([int(r["fraudulent"]) for r in train])
    t0 = time.perf_counter()
    gold = make_model().fit(texts(train), y_train)
    train_s = time.perf_counter() - t0
    y_dev = np.array([int(r["fraudulent"]) for r in s["dev_bench"]])
    thr = best_threshold(y_dev, gold.predict_proba(texts(s["dev_bench"]))[:, 1])
    t0 = time.perf_counter()
    p_eval = gold.predict_proba(texts(s["eval"]))[:, 1]
    infer_ms = (time.perf_counter() - t0) / len(s["eval"]) * 1000
    y_eval = np.array([int(r["fraudulent"]) for r in s["eval"]])
    out["gold"] = {"train_rows": len(train), "train_s": round(train_s, 1), "infer_ms_per_posting": round(infer_ms, 3),
                   "eval_vs_gold": binary_report(y_eval, p_eval, thr)}
    scores = {r["job_id"]: float(p) for r, p in zip(s["eval"] + s["dev_bench"],
              np.concatenate([p_eval, gold.predict_proba(texts(s["dev_bench"]))[:, 1]]))}
    (RESULTS / "scores_tfidf_gold.json").write_text(json.dumps(scores))

    # --- teacher-trained router: predicts "LLM label != ALLOWED" ---
    if args.teacher:
        labels = {}
        for line in open(args.teacher):
            r = json.loads(line)
            if r.get("label"):
                labels[r["job_id"]] = r["label"]
        rows = [r for r in s["teacher"] if r["job_id"] in labels]
        y = np.array([int(labels[r["job_id"]] != "ALLOWED") for r in rows])
        t0 = time.perf_counter()
        router = make_model().fit(texts(rows), y)
        scores = {}
        for split in ("dev_bench", "eval"):
            p = router.predict_proba(texts(s[split]))[:, 1]
            scores.update({r["job_id"]: float(v) for r, v in zip(s[split], p)})
        out["teacher"] = {"train_rows": len(rows), "train_s": round(time.perf_counter() - t0, 1),
                          "flag_rate_in_teacher": round(float(y.mean()), 4)}
        (RESULTS / "scores_tfidf_teacher.json").write_text(json.dumps(scores))

    (RESULTS / "small_tfidf.json").write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
