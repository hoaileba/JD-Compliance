"""Fine-tune a small encoder (all-MiniLM-L6-v2, 22M params) as a binary scorer, on GPU.

  --target gold      learn historical fraud (17,280 dev rows)
  --target teacher   learn "LLM label != ALLOWED" from the teacher split (distilled router)

Run inside the GPU image:
  docker run --rm --gpus all -v $PWD:/lab -w /lab labeler-lab-gpu python -m experiments.small_encoder --target gold
Writes results/small_encoder_<target>.json and results/scores_encoder_<target>.json
"""
import argparse
import json
import time

import numpy as np
import torch
from sklearn.metrics import average_precision_score, roc_auc_score
from transformers import AutoModelForSequenceClassification, AutoTokenizer

from lab.data import ROOT, clean_posting, splits, text_of

MODEL_DIR = ROOT / "models" / "minilm-l6"
RESULTS = ROOT / "results"


def require_frozen():
    """Eval metrics only after the config is frozen on dev (same rule as the LLM runner)."""
    if not (ROOT / "results" / "FROZEN.json").exists():
        raise SystemExit("refusing to score the eval set: results/FROZEN.json not found")
MAX_LEN = 256


def encode(tok, rows):
    return tok([text_of(clean_posting(r)) for r in rows], truncation=True, max_length=MAX_LEN,
               padding=True, return_tensors="pt")


@torch.no_grad()
def predict(model, tok, rows, bs=128):
    model.eval()
    out = []
    for i in range(0, len(rows), bs):
        batch = {k: v.cuda() for k, v in encode(tok, rows[i:i + bs]).items()}
        out.append(torch.softmax(model(**batch).logits.float(), -1)[:, 1].cpu())
    return torch.cat(out).numpy()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", choices=["gold", "teacher"], required=True)
    ap.add_argument("--teacher")
    ap.add_argument("--epochs", type=int, default=3)
    args = ap.parse_args()
    torch.manual_seed(0)
    require_frozen()
    s = splits()

    if args.target == "gold":
        train = s["gold_train"] + s["teacher"]
        y = [int(r["fraudulent"]) for r in train]
    else:
        labels = {}
        for line in open(args.teacher):
            r = json.loads(line)
            if r.get("label"):
                labels[r["job_id"]] = r["label"]
        train = [r for r in s["teacher"] if r["job_id"] in labels]
        y = [int(labels[r["job_id"]] != "ALLOWED") for r in train]

    tok = AutoTokenizer.from_pretrained(MODEL_DIR)
    model = AutoModelForSequenceClassification.from_pretrained(MODEL_DIR, num_labels=2).cuda()
    pos = sum(y) / len(y)
    loss_fn = torch.nn.CrossEntropyLoss(weight=torch.tensor([1 / (1 - pos), 1 / pos]).cuda() / 2)
    opt = torch.optim.AdamW(model.parameters(), lr=5e-5, weight_decay=0.01)

    t0 = time.perf_counter()
    idx = np.arange(len(train))
    for epoch in range(args.epochs):
        np.random.default_rng(epoch).shuffle(idx)
        model.train()
        for i in range(0, len(idx), 32):
            b = idx[i:i + 32]
            batch = {k: v.cuda() for k, v in encode(tok, [train[j] for j in b]).items()}
            with torch.autocast("cuda", dtype=torch.bfloat16):
                logits = model(**batch).logits
            loss = loss_fn(logits.float(), torch.tensor([y[j] for j in b]).cuda())
            loss.backward()
            opt.step()
            opt.zero_grad()
        print(f"epoch {epoch} done, loss {loss.item():.4f}", flush=True)
    train_s = time.perf_counter() - t0

    scores, report = {}, {"target": args.target, "train_rows": len(train), "train_s": round(train_s, 1)}
    for split in ("dev_bench", "eval"):
        t0 = time.perf_counter()
        p = predict(model, tok, s[split])
        if split == "eval":
            report["infer_ms_per_posting_gpu_batched"] = round((time.perf_counter() - t0) / len(p) * 1000, 3)
        scores.update({r["job_id"]: float(v) for r, v in zip(s[split], p)})
    if args.target == "gold":
        y_eval = np.array([int(r["fraudulent"]) for r in s["eval"]])
        p_eval = np.array([scores[r["job_id"]] for r in s["eval"]])
        y_dev = np.array([int(r["fraudulent"]) for r in s["dev_bench"]])
        p_dev = np.array([scores[r["job_id"]] for r in s["dev_bench"]])
        from experiments.small_tfidf import best_threshold, binary_report
        report["eval_vs_gold"] = binary_report(y_eval, p_eval, best_threshold(y_dev, p_dev))
    (RESULTS / f"scores_encoder_{args.target}.json").write_text(json.dumps(scores))
    (RESULTS / f"small_encoder_{args.target}.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
