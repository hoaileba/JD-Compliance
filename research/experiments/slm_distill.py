"""Distill the API labeler into a local SLM (Qwen2.5-0.5B-Instruct + LoRA) and evaluate it.

The SLM sees the SAME prompt as the API model (generic system prompt + full policy + posting), is trained on
the teacher LLM's *validated* JSON outputs (dev split only), and its answers go through the SAME validator.
So it stays policy-grounded in format; whether it generalises to a NEW policy section is tested on the v2 demo.

  docker run --rm --gpus all -v $PWD:/lab -w /lab labeler-lab-gpu \
      python -m experiments.slm_distill train --teacher results/teacher__....jsonl
  ... python -m experiments.slm_distill eval  --split eval     (only after FROZEN_SLM.json is written)
  ... python -m experiments.slm_distill demo
"""
import argparse
import json
import time

import torch
from peft import LoraConfig, PeftModel, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer

from lab.data import ROOT, clean_posting, load_policy, splits
from lab.metrics import compute
from lab.prompts import SYSTEMS, user_message
from lab.validate import validate

BASE = ROOT / "models" / "qwen2.5-0.5b-instruct"
ADAPTER = ROOT / "models" / "slm-lora"
RESULTS = ROOT / "results"
FIELD_CHARS = 1500  # shorter fields than the API model: bounds GPU memory and latency
MAX_NEW = 400


def short(posting: dict) -> dict:
    return {k: (v[:FIELD_CHARS] if isinstance(v, str) else v) for k, v in posting.items()}


def prompt_ids(tok, policy, posting):
    msgs = [{"role": "system", "content": SYSTEMS["compact"]},
            {"role": "user", "content": user_message(policy, short(posting))}]
    return tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=True)


def target_json(r: dict) -> str:
    """Compact teacher answer used as the training target."""
    return json.dumps({
        "section_checks": r.get("section_checks", {}), "label": r["label"], "policy_sections": r["policy_sections"],
        "evidence": [{"section": e["section"], "field": e["field"], "quote": e["quote"]} for e in r["evidence"]],
        "observations": r.get("observations", [])[:2], "rationale": r["rationale"], "confidence": r["confidence"],
    }, ensure_ascii=False)


def train(args):
    s = splits()
    by_id = {r["job_id"]: r for r in s["teacher"]}
    teacher = [json.loads(l) for l in open(args.teacher)]
    teacher = [t for t in teacher if t.get("label") and not t.get("system_generated") and t["job_id"] in by_id]
    policy = load_policy("v1")
    tok = AutoTokenizer.from_pretrained(BASE)
    examples = []
    for t in teacher:
        p = prompt_ids(tok, policy, clean_posting(by_id[t["job_id"]]))
        a = tok(target_json(t) + tok.eos_token, add_special_tokens=False)["input_ids"]
        if len(p) + len(a) <= 2048:
            examples.append((p, a))
    print(f"{len(examples)} training examples (from {len(teacher)} teacher rows)", flush=True)

    model = AutoModelForCausalLM.from_pretrained(BASE, torch_dtype=torch.bfloat16).cuda()
    model.gradient_checkpointing_enable()
    model.enable_input_require_grads()
    model = get_peft_model(model, LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05, task_type="CAUSAL_LM",
                                             target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                                                             "gate_proj", "up_proj", "down_proj"]))
    opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=2e-4)
    steps_total = args.epochs * len(examples) // args.accum
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda i: min(1.0, (i + 1) / 30) * max(0.0, 1 - i / max(1, steps_total)))
    g = torch.Generator().manual_seed(0)
    t0 = time.perf_counter()
    step = 0
    for epoch in range(args.epochs):
        order = torch.randperm(len(examples), generator=g).tolist()
        model.train()
        for i, j in enumerate(order):
            p, a = examples[j]
            ids = torch.tensor([p + a]).cuda()
            labels = torch.tensor([[-100] * len(p) + a]).cuda()  # loss on the answer only
            loss = model(input_ids=ids, labels=labels).loss / args.accum
            loss.backward()
            if (i + 1) % args.accum == 0:
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                opt.step()
                sched.step()
                opt.zero_grad()
                step += 1
                if step % 25 == 0:
                    print(f"epoch {epoch} step {step}/{steps_total} loss {loss.item() * args.accum:.4f}"
                          f" {time.perf_counter() - t0:.0f}s", flush=True)
    model.save_pretrained(ADAPTER)
    info = {"examples": len(examples), "epochs": args.epochs, "train_s": round(time.perf_counter() - t0, 1),
            "teacher_file": args.teacher, "base": "Qwen/Qwen2.5-0.5B-Instruct", "lora_r": 16}
    (RESULTS / "slm_train.json").write_text(json.dumps(info, indent=2))
    print(info)


def load():
    tok = AutoTokenizer.from_pretrained(BASE)
    tok.padding_side = "left"
    model = AutoModelForCausalLM.from_pretrained(BASE, torch_dtype=torch.bfloat16).cuda()
    model = PeftModel.from_pretrained(model, ADAPTER).merge_and_unload().eval()
    return tok, model


@torch.no_grad()
def generate(tok, model, policy, postings, bs):
    """Returns [(text, latency_ms_per_item)] using batched greedy decoding."""
    out = []
    for i in range(0, len(postings), bs):
        chunk = postings[i:i + bs]
        ids = [prompt_ids(tok, policy, p) for p in chunk]
        width = max(map(len, ids))
        input_ids = torch.tensor([[tok.pad_token_id] * (width - len(x)) + x for x in ids]).cuda()
        mask = (input_ids != tok.pad_token_id).long()
        torch.cuda.synchronize()
        t0 = time.perf_counter()
        gen = model.generate(input_ids=input_ids, attention_mask=mask, max_new_tokens=MAX_NEW, do_sample=False,
                             pad_token_id=tok.pad_token_id)
        torch.cuda.synchronize()
        ms = (time.perf_counter() - t0) * 1000
        for row in gen[:, width:]:
            out.append((tok.decode(row, skip_special_tokens=True), ms / len(chunk), int((row != tok.pad_token_id).sum())))
    return out


def label_rows(tok, model, rows, policy, bs):
    postings = [clean_posting(r) for r in rows]
    results = []
    for r, posting, (text, ms, ntok) in zip(rows, postings, generate(tok, model, policy, postings, bs)):
        out, spans, errors = validate(text, policy, posting)
        base = {"job_id": r["job_id"], "gold": int(r["fraudulent"]), "latency_ms": round(ms), "output_tokens": ntok,
                "cost_usd": 0.0, "llm_calls": 1, "raw": text}
        if out is None or errors:
            results.append({**base, "label": "NEEDS_REVIEW", "system_generated": True, "errors": errors,
                            "policy_sections": [], "evidence": [], "confidence": 0.0})
        else:
            results.append({**base, "label": out.label, "system_generated": False, "policy_sections": out.policy_sections,
                            "evidence": spans, "confidence": out.confidence, "rationale": out.rationale})
    return results


def evaluate(args):
    if args.split == "eval" and not (RESULTS / "FROZEN_SLM.json").exists():
        raise SystemExit("refusing eval: write results/FROZEN_SLM.json first (config frozen on dev_bench)")
    tok, model = load()
    rows = splits()[args.split]
    policy = load_policy("v1")
    t0 = time.perf_counter()
    results = label_rows(tok, model, rows, policy, args.bs)
    wall = time.perf_counter() - t0
    # single-item latency (what one posting waits when not batched)
    single = generate(tok, model, policy, [clean_posting(r) for r in rows[:20]], 1)
    with open(RESULTS / f"{args.split}__slm.jsonl", "w") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")
    summary = compute(results)
    summary["config"] = {"model": "qwen2.5-0.5b+lora (distilled)", "split": args.split, "batch_size": args.bs,
                         "throughput_per_s": round(len(rows) / wall, 2), "gpu": torch.cuda.get_device_name(0),
                         "single_item_latency_ms_p50": sorted(x[1] for x in single)[len(single) // 2]}
    (RESULTS / f"{args.split}__slm.summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


def demo(args):
    """Policy-change test: the SLM never saw §6 in training."""
    tok, model = load()
    posting = clean_posting(json.loads((ROOT / "data" / "demo_posting.json").read_text()))
    out = {}
    for v in ("v1", "v2"):
        policy = load_policy(v)
        text, ms, _ = generate(tok, model, policy, [posting], 1)[0]
        o, spans, errors = validate(text, policy, posting)
        out[v] = {"label": o.label if o and not errors else "INVALID", "sections": o.policy_sections if o else [],
                  "evidence": [s["quote"] for s in spans], "errors": errors, "latency_ms": round(ms)}
    (RESULTS / "slm_policy_demo.json").write_text(json.dumps(out, indent=2, ensure_ascii=False))
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["train", "eval", "demo"])
    ap.add_argument("--teacher")
    ap.add_argument("--split", default="dev_bench")
    ap.add_argument("--epochs", type=int, default=2)
    ap.add_argument("--accum", type=int, default=8)
    ap.add_argument("--bs", type=int, default=16)
    args = ap.parse_args()
    {"train": train, "eval": evaluate, "demo": demo}[args.cmd](args)
