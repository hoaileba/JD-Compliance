# Results

Frozen evaluation on the **fixed 400 eval postings** (`data/eval_ids.json`: 100 fraudulent / 300 legitimate), live policy-change demo (`v1` vs `v2`), and live local Docker Compose benchmark.

> **Scope:** Eval metrics, latencies, and billed costs come from single frozen runs on the isolated 400-ID set (never tuned on eval). `stress_test/run.py` benchmarks local Docker Compose concurrency and Redis cache speed—not a production SLA.

---

## 1. Setup & Methodology

| Item | Value |
|---|---|
| **Dataset** | `victor/real-or-fake-fake-jobposting-prediction` @ `a751f55136a26da3c36e26aa207a9e187ca24b45` (`17,880` rows; `866` = `4.8%` fraudulent) |
| **Model & Eval Split** | `anthropic/claude-haiku-5.5` (`temp=0`, `max_tokens=1500`); `400` fixed `job_id`s (`100` fraud / `300` legit → `25%` fraud vs `4.8%` full dataset) |
| **Prompt / Validator / `S5`** | `SYSTEM_PROMPT` (`a4ee70f9b948f2db`), `aggregate_decision` (`on_match`), `data/router_history_dev.json` (`193` contacts + `528` templates from dev only, **0 eval leakage**); verbatim offsets + `MAX_REPAIRS=1` + `NEEDS_REVIEW` fallback |
| **Selection Discipline** | Config frozen on disjoint 200-row `dev_bench` before touching eval. **Primary** (`VIOLATING`-only) measures auto-takedown precision/recall; **Screening** (`VIOLATING + NEEDS_REVIEW + S5`) measures total pre-publish fraud catch (`4` fallbacks count as `NEEDS_REVIEW`; `0` failed calls). |

---

### Names used in this file

We built the labeler one step at a time; each step adds exactly one thing to the step before it.

| Name | What it is |
|---|---|
| S0 | Keyword rules (regular expressions), no AI model |
| S1 | One call to Claude Haiku 5.5 that returns a label; its answer is not checked |
| S2 | S1 + answer checking: valid JSON, known section ids, every quote found word for word in the posting; one retry, then human review |
| S3 | S2 + checklist prompt: the model answers yes / no / unclear for every policy section before it gives a label |
| S4 | S3 + label computed by code from those answers and the rules in the policy file |
| **S5** | **S4 + repeat-fraud router: an ALLOWED posting whose contact or text template matches a known scam goes to human review. Selected.** |
| S6 | S5 with §5 reworded (policy v2-s5) so a missing company profile alone is not suspicious. A proposal, because it changes the brief's policy |
| A1–A10 | Alternatives measured and rejected: few-shot examples (A1), one call per section (A2), Sonnet / Opus (A3 / A4), GPT-5.6 Luna / Mistral Large / Llama 4 (A5–A7), tool-using agent (A8), self-hosted Qwen3.5-9B alone (A9) or as a pre-filter in front of Haiku (A10) |

Other terms: **dev data** is the 17,480 postings outside the fixed 400; **dev_bench** is 200 of them (50 fraud / 150 legit) used to choose configurations. A **false takedown** is a legitimate posting labeled VIOLATING. **Review load @4.8%** is the share of postings an analyst must look at, re-weighted from the eval's 25% fraud rate to the real 4.8%.

---

## 2. Headline Metrics on the Fixed 400 Eval Set

Accuracy is **not** led with (all-legit scores `95.2%` at `4.8%` fraud prevalence). Below are the frozen metrics for **`v1` (`S3/S4` vs `S5`)** and integrated default **`v2-s5` (`S6`)**:

### 2.1 Comparison Summary (400 Fixed Postings)

| Config | Policy | Primary P / R / F1 | Legit → `VIOLATING` (FP) | Screening R (Model) | Screening R (+ Router) | `ALLOWED` Prec. (@25%) | Review @4.8% | p50 / p95 Latency | Cost / 1k |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| **`S3 / S4` (`compact` + agg)** | `v1` | **1.00 / 0.14 / 0.25** | **0 / 300** | 0.75 (75/100) | — | 0.88 | 39% | 4.5 s / 7.4 s | `$0.65` |
| **`S5` (`S4` + Rule Router)** | `v1` | **1.00 / 0.14 / 0.25** | **0 / 300** | 0.75 (75/100) | **0.93** (93/100) | **0.96** | 40% | 4.5 s / 7.4 s | `$0.65` |
| **`S6` (`S5` + §5 `v2-s5`, proposal)** | `v2-s5` | **1.00 / 0.14 / 0.25** | **0 / 300** | 0.67 (67/100) | **0.92** (92/100) | **0.96** | **30%** | **4.3 s / 7.3 s** | **`$0.63`** |

> **S5 vs S6.** S6 rewrites the brief's §5 wording, so under the frozen selection rule (policy v1 only) **S5 is the selected configuration** and S6 is a proposal to the policy owner. The Docker Compose demo defaults to `v2-s5` to show the policy-change path; set `DEFAULT_POLICY_VERSION=v1` to run the brief's policy.

### 2.1b Per-label view (fixed 400)

VIOLATING and ALLOWED are automatic decisions; NEEDS_REVIEW sends the posting to an analyst. "Fraud → ALLOWED" is fraud that goes live unreviewed.

| Config | P / R / F1 (VIOLATING) | P / R / F1 (ALLOWED) | Legit → VIOLATING | Fraud → ALLOWED | Review @4.8% | P(ALLOWED) @4.8% |
|---|---:|---:|---:|---:|---:|---:|
| `S4` | 1.00 / 0.14 / 0.25 | 0.882 / 0.62 / 0.73 | 0 / 300 | 25 / 100 | 39% | 0.980 |
| **`S5` (selected)** | 1.00 / 0.14 / 0.25 | 0.964 / 0.62 / 0.75 | 0 / 300 | **7 / 100** | 40% | 0.994 |
| `S6` (proposal) | 1.00 / 0.14 / 0.25 | 0.964 / 0.72 / 0.82 | 0 / 300 | 8 / 100 | **30%** | 0.994 |

- **Repairs & Fallbacks:** Under `v1`: **16** repair attempts (**12** repaired cleanly, **4** fallbacks, **0** failed). Under `v2-s5`: **11** repair attempts (**7** repaired cleanly, **4** fallbacks, **0** failed).
- **Router gain & caveat:** Under `v1` (`S5`), router caught **18/18** gold frauds (`0` FP), cutting leaked frauds `25 → 7`. Under `v2-s5` (`S6`), it caught **25/25** gold frauds (`0` FP), holding Screening Recall at **0.92** while cutting projected `4.8%`-prevalence review from **40% → 30%** (`29` fewer legit postings queued per `300`). *Caveat:* `69/100` eval frauds share a reposted template/contact with dev vs `3/300` legit; brand-new unseen campaigns produce no router signal.

### 2.2 2×3 Confusion Matrices (`gold × final outcome`)

**`S3 / S4` (`v1`, model only — Screening P=0.40, R=0.75, F1=0.52):**

| `gold \ label` | `VIOLATING` | `NEEDS_REVIEW` | `ALLOWED` |
|---|---:|---:|---:|
| **fraud (100)** | 14 | 61 | 25 |
| **legit (300)** | 0 | 113 | 187 |

**`S5` (`v1` + Rule Router — Screening P=0.45, R=0.93, F1=0.61):**

| `gold \ outcome` | `VIOLATING` | `NEEDS_REVIEW` (+ Router) | `ALLOWED` (`auto`) |
|---|---:|---:|---:|
| **fraud (100)** | 14 | 79 *(61 model + 18 router)* | 7 |
| **legit (300)** | 0 | 113 *(113 model + 0 router)* | 187 |

**`S6` (`v2-s5` + Rule Router, default — Model Screening P=0.44, R=0.67, F1=0.53; + Router P=0.52, R=0.92, F1=0.67):**

| `gold \ outcome` | `VIOLATING` | `NEEDS_REVIEW` (+ Router) | `ALLOWED` (`auto`) |
|---|---:|---:|---:|
| **fraud (100)** | 14 | 78 *(53 model + 25 router)* | 8 |
| **legit (300)** | 0 | 84 *(84 model + 0 router)* | 216 |

### 2.3 Prevalence Projection (25% Eval → 4.8% Production Base Rate)

- **Primary precision:** Remains high (`0/300` legit FP; rule-of-three 95% upper FPR bound ~`1%` yields worst-case ~`0.41` precision).
- **Screening precision** drops because legitimate:fraud odds jump **`6.6×`** (`3.0:1` at `25%` → `19.8:1` at `4.8%`): model-only drops `0.40 → 0.09` (`v1`) / `0.44 → 0.11` (`v2-s5`), and `+ S5 Router` drops `0.45 → 0.11` (`S5`) / `0.52 → 0.14` (`S6`), while `ALLOWED` precision rises to **`99.4%`**.
- **Analyst hours saved (`S6`):** At `200,000` postings/day (`6M/mo`) and `2 min/review`, cutting review load `39–40% → 30%` drops daily workload from `~2,600–2,667` to `~2,000` hrs/day, saving **`600–667` analyst-hours/day (`18,000–20,000` hrs/month)**.

### 2.4 Latency & Cost Totals (Agent Execution, Concurrency 8)

| Run | Tokens In | Tokens Out | Billed Total (OpenRouter) | Cost / 1k | Wall Time (400 rows) | p50 / p95 Agent Latency |
|---|---:|---:|---:|---:|---:|---:|
| **`S3 / S4 / S5` (`v1`)** | 889,610 | 340,569 | `$0.259` | **`$0.65`** | 237.4 s (`1.69/s`) | 4.5 s / 7.4 s |
| **`S6` (`v2-s5`)** | 898,366 | 327,810 | `$0.254` | **`$0.63`** | 237.5 s (`1.68/s`) | **4.3 s / 7.3 s** |


### 2.5 Check beyond the eval set (2,000 further dev postings)

The eval has only 300 legitimate and 100 fraudulent postings, so we re-ran the frozen `S3/S4` prompt on 2,000 dev postings outside `dev_bench`, which were not used to choose the prompt or model (500 fraud / 1,500 legit):

| Set | Legit → VIOLATING | Screening recall (model only) | Legit sent to review |
|---|---:|---:|---:|
| `dev_bench` (200) | 0 / 150 | 0.84 | 0.44 |
| 2,000 further dev postings | **4 / 1,500 (0.27%)** | **0.754** | 0.41 |
| Eval (400) | 0 / 300 | 0.75 | 0.38 |

"Zero false takedowns" therefore holds on eval but is not a guarantee: the larger set puts the rate at about 0.3%.

---

## 3. Solution Ladder (`S0 → S6`) & Measured Alternatives (`dev_bench`, 200 Rows)

Every table in this section can be recomputed offline from [research/](research/README.md) (`python -m experiments.ladder --split eval`).

| Rung / Alt | Setup | Primary P / R | FP | Screen R | Rev @4.8% | p95 | `$/1k` | Outcome |
|---|---|---|---:|---:|---:|---:|---:|---|
| **`S0`** | Regex/keyword rules | 0.14 / 0.02 | **6** | 0.64 | 18% | 0.0 s | `$0.00` | Rejected (high FP, code-coupled) |
| **`S1`** | 1-call LLM, no validator | 1.00 / 0.12 | 0 | 0.78 | 38% | 7.8 s | `$0.74` | Rejected (`9/200` dev, `46/400` eval broken JSON) |
| **`S2`** | + Validator, 1× repair, fallback | 1.00 / 0.10 | 0 | 0.76 | 40% | 10.6 s | `$0.80` | Superseded by `S3` |
| **`S3`** | + Compact checklist prompt | 1.00 / 0.10 | 0 | 0.84 | 45% | 7.5 s | `$0.68` | Removed S2's one false takedown (eval job `3174`, observed after the freeze) |
| **`S4`** | + Declarative aggregator (`on_match`) | 1.00 / 0.10 | 0 | 0.84 | 45% | 7.5 s | `$0.68` | Policy JSON controls label logic |
| **`S5`** | **+ History router (`v1`)** | **1.00 / 0.10** | **0** | **1.00** | 46% | 7.5 s | `$0.68` | +16 pt dev recall for +1 pt review |
| **`S6`** | **+ Clarified §5 `v2-s5` (proposal)** | **1.00 / 0.10** | **0** | **0.94** | **34%** | **7.0 s** | **`$0.67`** | Best balance (-12 pt dev / -10 pt eval review) |
| `A1` | `S4` + 4 few-shot examples | 1.00 / 0.12 | 0 | 0.68 | 36% | 6.9 s | `$0.98` | Rejected (-16 pt recall; policy-coupled) |
| `A2` | 5-call per-section fan-out | 1.00 / 0.12 | 0 | 0.88 | 56% | 7.8 s | `$1.65` | Rejected (2.4× cost, loses cross-section context) |
| `A8` | Tool-using orchestrator | 1.00 / 0.10 | 0 | 1.00 | 54% | **20.7 s** | `$2.38` | Rejected (2.7× slower, 3.5× cost; eval: `$2.27`, p95 `17.9 s`) |
| `A3 / A4` | Sonnet 5.5 / Opus 5.5 | 1.00 / 0.10 | 0 | 0.70 / 0.66 | 26% / 23% | 5.4 / 8.7 s | `$7.26 / $18.68` | Rejected (lower recall at 11–27× cost) |
| `A5 / A6 / A7` | GPT-5.6 Luna / Mistral Large / Llama 4 | 0.47–0.59 / 0.26–0.28 | **9–16** | 0.84–0.92 | 38–54% | 4.2–9.3 s | `$0.53–$1.15` | Rejected (unacceptable false accusations) |

- **Classical TF-IDF + Logistic Regression baseline:** `P=0.85 / R=0.96 / F1=0.90`, `ROC-AUC=0.99` (`0.36 ms/posting` CPU). Unsuitable as the policy labeler (zero citations, cannot follow policy edits, relies on template memorization).


### 3.1 Self-hosted small model (Qwen3.5-9B, nice-to-have)

Qwen/Qwen3.5-9B in BF16 on vLLM (2× NVIDIA A40, data-parallel), thinking off, same prompt and validator, one call per section. Both configurations were frozen on dev and re-checked on 2,000 further dev postings before one eval run:

| Config (eval 400) | Legit → VIOLATING | Fraud → ALLOWED | Review @4.8% | Haiku calls | p95 |
|---|---:|---:|---:|---:|---:|
| `S5` Haiku + router (selected) | 0 / 300 | 7 / 100 | 40% | 100% | 7.4 s |
| `A9` Qwen alone | **41 / 300** | 14 / 100 | 44% | 0% | 32 s |
| `A10` Qwen pre-filter → Haiku `S4` + router | 0 / 300 | 7 / 100 | **33%** | **64.5%** | 32 s + Haiku |

Qwen alone cannot label (14% false takedowns). As a pre-filter it keeps S5's quality, cuts Haiku calls by a third and review load by 7 points, but its p95 fails our 20 s rule; on an idle server one posting takes p95 15 s (5.6 calls per posting, many repairs for section-id and quote errors). Thinking mode cut false takedowns 9 → 5 on dev but took ~5 minutes per posting. Rejected for now; candidate once one-call prompting or FP8 serving brings latency down.

---

## 4. Error Analysis (9 Examples from 400 Eval Set, Policy `v1`)

Under `VIOLATING`-only mapping on `v1`: `86` gold frauds were not auto-labeled `VIOLATING` (`61 → NEEDS_REVIEW`, `25 → ALLOWED`) with `0/300` legit FPs:

| # | `job_id` | `gold → label` | What Happened | Category |
|---:|---|---|---|---|
| 1 | `6522` *"Van Driver"* | `fraud → ALLOWED` | Detailed profile, 23–28k pay, ordinary duties; zero `§§1–4` cues | `gold ≠ policy` (no text evidence) |
| 2 | `6566` *"File Driver"* | `fraud → ALLOWED` | Same template as #1 from repeat fraud poster (caught by `S5` router!) | `gold ≠ policy` (repeat campaign) |
| 3 | `17755` *"Payroll Admin Asst"* | `fraud → ALLOWED` | Plausible 48–65k pay & detailed profile; no violating sentence | `gold ≠ policy` |
| 4 | `6111` *"Data Entry"* | `fraud → ALLOWED` | Missing `company_profile`, employer named in body | Ambiguous `§5` boundary |
| 5 | `6485`/`6696`/`6697`/`14003`/`17629` | `fraud → NEEDS_REVIEW` | `"send your resume to:"` email + `§5`; model marked `§2` `"unclear"` | Ambiguous `§2` scope |
| 6 | `1663` *"administrative assistance"* | `fraud → NEEDS_REVIEW` | Missing profile & employer name, no `§§1–4` quotes | Policy-defined review (`§5`) |
| 7 | `177` *"English Teacher Abroad"* | `legit → NEEDS_REVIEW` | Location mismatch triggered `§5` *"inconsistent company description"* | `§5` too broad |
| 8 | `434` *"Scrum Master"* | `legit → NEEDS_REVIEW` | Missing `company_profile` under `v1` (fixed cleanly by `S6` / `v2-s5`) | `§5` too broad |
| 9 | `11728` / `17643` | `fraud → NEEDS_REVIEW` *(fallback)* | Slight paraphrase failed verbatim match after 1 repair | Model failure (grounding) |

- **Policy-recall ceiling:** Only ~3–8% of 60 random dev frauds contain a quotable `§§1–4` violation (`14/100` recall reflects historical account-level fraud vs text-groundable violations).

---

## 5. Policy Change Demo (`v1` vs `v2` §6 — Live Docker Run)

Executed against live Docker Compose (`python -m utils.policy_demo --api http://localhost:8000`) with zero code edits (`v2-s5` re-activated afterward):

```text
published v2 (now active)

=== demo-remote-access under v1: status=done label=ALLOWED sections=[] confidence=0.6
    rationale: No section is met: no fees, no sensitive-data or off-platform application, no money handling, realistic pay, and an identifiable employer. The pre-interview remote-access install request is anomalous but is not covered by any section, so it is noted rather than labeled.

=== demo-remote-access under v2: status=done label=VIOLATING sections=['§6'] confidence=0.93
    §6 [description 158:240] 'Install our remote-access software on your personal computer before the interview.'
    rationale: The description requires installing remote-access software on a personal computer before the interview, which matches §6 directly. The company profile and pay are specific and plausible, so no other section applies.
```

---

## 6. Local Stack Load & Redis Cache Benchmark

Executed against the 7-container stack (`python -m stress_test.run --mode mixed --total 20 --concurrency 5 --reads 200`; local benchmark, NOT a production SLA) — ingest **56.5 ms p50 / 70.5 ms p95**, E2E **9.35 s p50 / 15.35 s p95** (`20/20` done, `<= 60 s`), Redis **`681.8 QPS`**, **7.13 ms p50 / 9.16 ms p95**:

```json
{
  "health": {"status": "ok", "store": "rabbitmq+redis", "rabbitmq": true, "redis": true},
  "online": {
    "total": 20, "concurrency": 5, "submit_errors": 0,
    "counts": {"done": 20, "failed": 0, "timeout": 0},
    "wall_s": 16.15, "throughput_postings_per_s": 1.24,
    "ingest_ms": {"p50": 56.5, "p95": 70.5},
    "e2e_ms": {"p50": 9349.3, "p95": 15353.6},
    "slo_p95_le_60s": true
  },
  "read_cache": {
    "reads": 200, "concurrency": 5, "hits": 200, "misses": 0, "errors": 0,
    "hit_rate": 1.0, "qps": 681.8,
    "latency_ms": {"p50": 7.13, "p95": 9.16}
  }
}
```

---

## 7. Honest Limitations

1. **Single frozen eval run:** Primary recall `0.14` on `n=100` eval frauds has a 95% CI of roughly `0.08–0.22`.
2. **Uncalibrated confidence:** Display metadata only, not calibrated fraud probability.
3. **Verbatim vs entailment:** Server verifies exact quote presence/offsets, not semantic entailment (manual audit gate still required).
4. **Local benchmark scope:** Latencies reflect local host → OpenRouter; production scale-up requires multi-replica workers, PgBouncer, and global Redis RPM/TPM rate limiting.
