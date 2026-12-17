# Research harness

The experiments behind [RESULTS.md](../RESULTS.md): the step-by-step build of the labeler (S0–S6), the alternatives
we rejected (A1–A10), the 2,000-posting check and the self-hosted Qwen3.5-9B runs. The app in `../app/` ships the
selected pipeline; this folder is how it was chosen.

Every per-posting output and summary is committed in `results/`, so all tables can be recomputed **offline, with no
API calls**. Re-running the model calls is optional and costs money.

## Setup

```bash
.venv/bin/python -m utils.dataset                         # from the repo root, once: downloads data/raw/
cd research
ln -s ../../data/raw/fake_job_postings.csv data/fake_job_postings.csv
../.venv/bin/python -m pytest -q tests                    # 2 tests, offline
```

All commands below run from `research/` with the repo's virtualenv (`../.venv/bin/python -m ...`).

Same Python environment as the app (`httpx`, `pydantic`). `requirements-optional.txt` lists the extra packages for the
TF-IDF baseline and the small-model scripts.

## Recompute the reported numbers (offline)

| Command | Reproduces |
|---|---|
| `python -m experiments.ladder --split eval` | RESULTS §2 and §3 eval rows: S0–S6, A1, A2, A8 |
| `python -m experiments.ladder --split dev_bench` | RESULTS §3 dev table (how each step was chosen) |
| `python -m experiments.cascade --fast results/dev_bench__compact__anthropic_claude-haiku-5.5.jsonl --heavy results/dev_bench__compact__anthropic_claude-sonnet-5.5.jsonl` | DESIGN §2.3: escalating Haiku's review cases to Sonnet |
| `python -m experiments.prefilter --split eval` (also `teacher`, `dev_bench`) | RESULTS §3.1 and DESIGN §2.3: Qwen pre-filter (A10) and the 2,000-posting check |

## Data splits (`lab/data.py`)

| Split | Rows | Use |
|---|---|---|
| `eval` | 400 (100 fraud / 300 legit) | the brief's fixed set: one run per frozen configuration |
| `dev_bench` | 200 (50 / 150) | choosing prompts, models and steps |
| `teacher` | 2,000 (500 / 1,500) | the check beyond eval; distillation targets |
| `gold_train` | the rest of dev | router history and the TF-IDF baseline |

**Freeze rule.** `run_llm --split eval` refuses any configuration that is not listed in
`results/FROZEN.json` or `results/FROZEN_LADDER.json`. Configurations were frozen on dev, with prompt and policy
hashes, before their single eval run. Re-running an eval row that failed for an operational reason (for example a
billing error) with the same frozen configuration is allowed.

## Re-running model calls (optional, paid)

```bash
export LLM_API_KEY=...                                    # OpenRouter key
python -m experiments.run_llm --split dev_bench --model anthropic/claude-haiku-5.5 --variant compact
```

A full 200-row dev run with Haiku costs about $0.14; the measured cost of every run is in its `*.summary.json`.

Self-hosted Qwen3.5-9B (A9, A10) was served with vLLM 0.35.0 on 2× NVIDIA A40, BF16, no quantization:

```bash
vllm serve Qwen/Qwen3.5-9B --served-model-name qwen3.5-9b --data-parallel-size 2 --max-model-len 16384 \
  --reasoning-parser qwen3 --limit-mm-per-prompt '{"image":0,"video":0}'
LLM_BASE_URL=http://localhost:8000/v1 LLM_API_KEY=EMPTY LLM_TIMEOUT_S=900 \
  python -m experiments.run_llm --split dev_bench --variant fanout --model 'qwen3.5-9b#nothink'
```

`#nothink` / `#think` switch Qwen's thinking mode; `results/latency__*` hold the idle-server latency runs.

## Layout

| Path | Contents |
|---|---|
| `lab/` | data splits, prompts, validator, aggregator, router, LLM client, metrics, tool-using agent (A8) |
| `experiments/` | `run_llm` (any split / model / variant), `ladder`, `cascade`, `prefilter`, keyword rules (S0), few-shot builder, TF-IDF and small-model baselines |
| `results/` | one JSONL row per posting and a `*.summary.json` per run; `FROZEN*.json`; `ladder_*.json` |
| `policies/` | policy versions used in the experiments (`v1`, `v2-s5`, `v2`) |
| `SOLUTION_LADDER.md` | the full ladder write-up with dev and eval tables |
| `APPROACH.md` | short summary of the path, the metrics and the decision |
