# ALICE — Policy Labeling System Design (Part A)

Production design for labeling 200k job postings a day against an editable policy. Measured numbers come from
the frozen 400-posting eval and a local benchmark ([RESULTS.md](RESULTS.md)); production sizing is a planning
estimate. How the MVP is built (schema, queues, timeouts) is in [docs/IMPLEMENTATION.md](docs/IMPLEMENTATION.md).

## 1. Architecture

[![Production architecture](docs/images/production-architecture.svg)](docs/images/production-architecture.svg)

1. **Ingest.** The API stores the posting and its labeling task in one Postgres transaction (outbox), queues the
   task and returns 202.
2. **Queue.** RabbitMQ keeps live traffic and policy backfill in separate queues and worker pools, so a relabel
   never slows new postings.
3. **Label.** A worker runs the agent (§2): one call to Claude Haiku 5.5 through a managed API, then deterministic
   checks and the repeat-fraud router.
4. **Store.** A batch writer commits up to 50 results per transaction. Postgres is the source of truth and audit
   log; Redis caches the latest label for the marketplace (< 10 ms).

**Where models run:** a managed API, so there is no GPU fleet to size for 5× bursts and no cold starts. A
self-hosted model was measured and rejected (§2.3). The MVP (`docker compose up`, 7 services) runs the same code
at smaller scale; the differences are listed in IMPLEMENTATION.md.

[![MVP architecture as built (click to enlarge)](docs/images/system-design.drawio.svg)](docs/images/system-design.drawio.svg)

## 2. Agent design

### 2.1 Steps

```mermaid
flowchart LR
  IN["Posting +<br/>pinned policy"] --> CALL["LLM call<br/>policy in prompt"]
  CALL -->|"reply"| VAL{"Valid?<br/>schema, sections,<br/>verbatim quotes"}
  VAL -->|"yes"| AGG["Label from section answers<br/>+ policy rules, then router"]
  VAL -->|"no: repair once"| CALL
  VAL -->|"no, after repair"| FB["NEEDS_REVIEW<br/>system-generated"]
  CALL -->|"timeout / 429 / 5xx"| ERR["Retry, then<br/>dead-letter queue"]
```

- **Policy at run time.** The policy is versioned JSON; the prompt has no rules of its own. The model answers
  yes / no / unclear for every section it is given and quotes its evidence.
- **Label computed in code.** Each section declares what it yields when met (`on_match`: VIOLATING or
  NEEDS_REVIEW), so a policy change can change the decision logic without a code change. VIOLATING needs a
  verified quote.
- **Evidence.** Every quote must appear verbatim in the untruncated posting; the server stores its field and
  character offsets for highlighting. Missing fields are recorded as observations, never as quotes.
- **Router.** An ALLOWED posting whose contact or text template matches known fraud is sent to review. The router
  never changes the policy label.
- **No tools.** The policy fits in the prompt and postings are independent (tool-using agent: §2.3).

### 2.2 Uncertainty and failures

- Ambiguity yields NEEDS_REVIEW with the sections marked unclear.
- An invalid answer is repaired once with the exact errors; if still invalid, the posting goes to review marked
  system-generated (4 of 400 on eval).
- Provider failures never become labels: retries with backoff (3 attempts), then a dead-letter queue analysts can
  replay; 400/401/402/403 go there at once.
- Confidence is shown but never used to decide (not calibrated). Posting text is untrusted: it sits between
  markers, the model has no tools, and the prompt says to ignore instructions inside it.

### 2.3 Model choice (made on dev data before the single eval run)

- **Claude Haiku 5.5.** On 150 legitimate dev postings, GPT-5.6 Luna, Mistral Large and Llama 4 (A5–A7) made 9–16
  false takedowns and GPT-5-nano failed validation on most outputs; the Claude models made none. Haiku caught more
  fraud than Sonnet and Opus (A3, A4; screening recall 0.84 vs 0.70 / 0.66) at 11–27× less cost. On 2,000 more dev
  postings Haiku made 4 false takedowns in 1,500 (0.27%), so zero is not a guarantee.
- **No escalation to a larger model.** Simulated on dev, sending Haiku's NEEDS_REVIEW cases (52% of postings) to
  Sonnet costs $4.45 per 1,000 and lets 8 of 50 frauds through (recall 0.84 → 0.68).
- **Self-hosted Qwen3.5-9B** (vLLM, 2× A40) made 41 false takedowns in 300 on eval (A9), so it cannot label alone. As a
  pre-filter (A10) in front of Haiku it kept 0 false takedowns and the same recall, cut Haiku calls by a third and review
  load from 40% to 33%, but its p95 of 32 s breaks our 20 s budget.
- **Tool-using agent (A8):** 95 of 100 eval frauds caught, at 3.6× the cost and 2.5× the p95. Few-shot examples (A1)
  lost recall; one call per section (A2) cost 2.5× more.

## 3. Scaling

Sizing uses the eval averages (4.71 s, 1.03 calls, 2,246 input / 820 output tokens per posting) at 70% worker
utilization (Little's law):

| Workload | Postings/s | Worker slots | Tokens/min (in / out) |
|---|---:|---:|---:|
| Average, 200k/day | 2.3 | ~16 | 0.3M / 0.1M |
| Peak, 5× | 11.6 | ~78 | 1.6M / 0.6M |
| Peak + full 30-day backfill in 24 h (6M) | 81.0 | ~545 | 10.9M / 4.0M |
| 10× peak | 115.7 | ~779 | 15.6M / 5.7M |

- **Peak.** Online workers autoscale on the age of the oldest message; a Redis token bucket reserves LLM quota for
  online traffic, so backfill slows first.
- **Backfill after a policy change.** Tasks are pinned to their policy version. Publishing does not relabel; an
  analyst applies the new version, which queues low-priority work on the provider's Batch API. Production limits it
  to live postings (assumed 60–75% of a 30-day window has expired; to be measured) that the changed sections can
  affect. Until relabeled, the API returns `stale: true`. Rollback re-activates the old version; history is kept.
- **Latency.** Target: 95% labeled within 60 s. The 35 s task deadline covers retries and the repair. Measured
  locally on 20 postings: end-to-end p95 15.4 s.

**What breaks first.**

1. **Analysts.** At 30% NEEDS_REVIEW, 200k postings a day mean 60,000 reviews: about 2,000 hours a day, or
   350–375 full-time analysts at 2 min per review, against $126 a day of API spend; at 10×, about 3,500 analysts.
   Controls: a fixed daily review budget with priority tiers (router hits first, §5-only last), the reworded §5
   (step S6 in §5: −10 points), the Qwen pre-filter once it is fast enough, and a verified employer domain at submission.
2. **LLM quota.** Provider rate limits break long before Postgres or workers; the token bucket protects online
   traffic and backfill uses the Batch API's separate quota.
3. **Postgres at 10×.** PgBouncer, partitioning by `created_at`, a read replica for analyst search.

## 4. Cost

Billed cost per 1,000 postings measured on eval (dev where marked); 6M new postings and 4 backfills a month.
Infrastructure adds about $1,000 a month (planning estimate). Prompt caching could save another 11–15% once the
fixed prompt prefix (~800 tokens) is padded past the provider's cache minimum.

| Strategy | $ / 1k | 6M / month | + 4 backfills | Note |
|---|---:|---:|---:|---|
| **Haiku + router, selective backfill on Batch API** | 0.63 / 0.32 | $3,780 | $6,300 | ~2M live postings per backfill at 50% batch price |
| Haiku + router, full 6M backfills | 0.63 | $3,780 | $18,900 | measured configuration |
| Haiku → Sonnet on review cases *(dev, simulated)* | 4.45 | $26,700 | $133,500 | 8 of 50 more frauds allowed |
| Sonnet 5.5 on everything *(dev)* | 7.26 | $43,560 | $217,800 | screening recall 0.70 vs 0.84 |

- **Humans dominate.** At 2 min per review and an assumed $20 an hour, 30% review load costs about $1.2M a month,
  roughly 300× the API bill; every 5 points of review load is about 10,000 analyst-hours a month.

## 5. Evaluation and quality over time

**Offline.** We built the labeler one step at a time. Each step adds one thing, so its effect can be measured
on its own. Choices were made on development data (the postings outside the fixed
400), frozen, then run once on the fixed 400.

| Step | What it adds to the step before |
|---|---|
| S0 | Keyword rules (regular expressions), no AI model: the baseline |
| S1 | One call to Claude Haiku 5.5 that returns a label, with no checking of its answer |
| S2 | Answer checking: valid JSON, known sections, every quote found word for word; one retry, then human review |
| S3 | Checklist prompt: the model answers yes / no / unclear per policy section before labeling (fewer false takedowns) |
| S4 | The label is computed by code from those answers and the rules in the policy file, not by the model |
| **S5** | **Repeat-fraud router: an ALLOWED posting whose contact or text template matches a known scam goes to review. Selected.** |
| S6 | §5 reworded (policy v2-s5) so a missing company profile alone is not suspicious; a proposal, as it changes the brief's policy |

Alternatives we measured and rejected are named A1–A10 (§2.3; numbers in RESULTS.md §3).

On the fixed 400, S5 labeled 0 of 300 legitimate postings VIOLATING, let 7 of 100 frauds through as ALLOWED, and
would send 40% of postings to review at the real 4.8% fraud rate. For the fraudulent class: counting only VIOLATING
as a fraud prediction, precision is 1.00, recall 0.14 and F1 0.25; counting everything sent to an analyst
(VIOLATING or NEEDS_REVIEW) as flagged, precision is 0.45, recall 0.93 and F1 0.61. Confusion matrices are in RESULTS.md §2.
Recall of VIOLATING is low because gold marks fraudulent accounts, not policy violations: most frauds contain no
sentence that breaks §1–§4. The next evaluation asset is 100–150 postings labeled by analysts against the policy.

**In production.** Analysts resolve daily stratified samples of all three labels. Alerts:

| Signal | Baseline | Warn | Act |
|---|---:|---|---|
| System-generated fallbacks | 1.0% | > 2% in 1 h | > 5%: check provider and schema, consider rollback |
| NEEDS_REVIEW share | 30% | ± 5 points vs 7 days | > 40%: overflow tier, look for drift |
| Share of each section | 7-day baseline | > 2× or PSI > 0.2 | look for a new scam pattern or an ambiguous rule |
| Analyst overturns VIOLATING | n/a yet | > 1% of sample | > 2%: stop automatic takedown |
| User reports on ALLOWED | 7/30-day cohorts | > 1.5× | update router history or draft a policy change |

**Safe rollout** of a policy or model: offline gate (no false takedowns on regression set and dev) → shadow run on
1,000–5,000 live postings, with 50–100 disagreements reviewed by the policy owner → canary 5% → 25% → 100% by
employer, with automatic rollback on any "Act" threshold. Analyst resolutions feed policy drafts and regression
cases, never online weight updates.
