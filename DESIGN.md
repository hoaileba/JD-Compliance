# ALICE — Agentic Policy Labeling System Design

> **Scope:** Covers both the **built MVP** (7 Docker Compose services) and the **production architecture** (scaled out to 10×) using the same portable stack (`FastAPI + PostgreSQL + RabbitMQ + Redis + Celery` + managed LLM APIs—zero cloud vendor lock-in). Token, latency, and API cost figures are calibrated to the frozen eval and local benchmark in [RESULTS.md](RESULTS.md); multi-node sizing/infra remain planning estimates.

---

## 1. Architecture Overview & Data Flow

ALICE classifies job postings against an **editable versioned policy** (`VIOLATING`, `ALLOWED`, or `NEEDS_REVIEW`) backed by **verbatim quotes with character offsets**, rather than guessing historical `fraudulent` labels. A **bounded single-pass agent** (`+ <= 1` deterministic repair) beats autonomous multi-agent loops because the policy fits in context, postings are independent, and tools add latency/cost variance without gain.

### 1.1 Built MVP (7 Docker Compose Services)

Run via `docker compose up --build` ([docker-compose.yml](docker-compose.yml); [architecture.drawio](architecture.drawio)):

[![ALICE MVP architecture (click to enlarge)](docs/images/system-design.drawio.svg)](docs/images/system-design.drawio.svg)

1. **Ingest (`api`):** Validates input (stripping `fraudulent`), writes `Posting + Task(pending)` to **PostgreSQL**, pushes to **RabbitMQ** (`q:label:online` prio 10, `q:label:backfill` prio 0), and returns `202`.
2. **Label (`worker-online` `-c 4` / `worker-backfill` `-c 2`):** Celery (`acks_late=True`, `prefetch=1`) runs the **S6** pipeline (`<= 35s`), pushes output to `q:write:*`, then ACKs `q:label:*` (isolating backfill from live traffic).
3. **Batch Commit & Cache (`writer`):** Coalesces `<= 50` items / `200ms` (`q:write:online` first) into **1 Postgres TX** (`Decision + TaskAttempt`), updates **Redis** hot KV (`<10ms` HTTP), routes poison jobs to `q:dlq`, then `basic_ack`s.
4. **Recovery (`q:outbox`):** Celery Beat (`2s`) runs `relay_outbox` (`FOR UPDATE SKIP LOCKED`) to re-queue tasks stalled `> 90s`.

### 1.2 Production Architecture (same code, scaled out)

![Production architecture](docs/images/production-architecture.svg)

Live traffic and backfill never share a queue or a worker pool, so a policy relabel cannot slow new postings.
Not drawn, to keep the data path readable:
- **Rate control:** a Redis token bucket reserves LLM quota for the online pool; backfill uses what is left and runs through the Batch API.
- **Failures:** retries with backoff, then a dead-letter queue the analyst UI can replay; an outbox relay re-sends tasks a crashed worker held for more than 90 s.
- **Router history:** the MVP reads dev fraud hashes from a JSON file plus analyst-confirmed decisions from Postgres; production keeps them as Redis sets.
- **Scale-out at 10×:** PgBouncer, Postgres partitioned by `created_at`, a read replica for analyst search (see §4).

| Concern | Built MVP (`docker-compose.yml`) | Production (scales to 10×) |
|---|---|---|
| **Queues & workers** | RabbitMQ 6 durable queues; `worker-online` (`-c 4`), `worker-backfill` (`-c 2 -B`) | Quorum queues; auto-scaled online + throttled backfill; **singleton** Beat (`×1`) |
| **Model serving** | `anthropic/claude-haiku-5.5` via OpenRouter / Anthropic API (no GPU cluster) | Same managed API + **Prompt Caching** (rubric prefix) + **Batch API** for backfill |
| **Rate control** | Celery `-c 4` / `-c 2` thread pools + `429 Retry-After` backoff | Global Redis RPM/TPM token bucket reserving headroom for `online` |
| **Database & cache** | Single Postgres 16 + `writer.py` (50/200ms); Redis hot KV (`<10ms` HTTP) | Primary + PgBouncer + Read Replica (analyst search); Redis AOF replication |
| **Backfill** | `POST /api/policies/{ver}/relabel` queues all latest postings | Cursor-paged **selective backfill** (live-only, section-scoped) via Batch API (`-50%`) |
| **Security & audit** | Secret-redacted `./logs/*.jsonl`; open local API | Nginx + JWT/RBAC; Zero-Data-Retention (ZDR) API terms + encrypted uploads |

---

## 2. Agent Design, Grounding & Safeguards

```mermaid
flowchart TD
  IN["Raw Posting + Pinned Policy"] --> NORM["1. clean_posting: strip 'fraudulent', keep nulls"]
  NORM --> MSG["2. build_messages / render_posting: System Prompt + Policy + Posting (<= 4,000 chars/field) in <<<POSTING>>>"]
  MSG --> CALL{"3. Call Managed LLM (<= 35s)"}
  CALL -->|"Timeout / 429 / 5xx / 401"| ERR["Raise ProviderError -> Writer Retry / q:dlq"]
  CALL -->|"HTTP 200"| VAL["4. Validator: JSON + Pydantic + Known Section + Verbatim Substring + Offsets"]
  VAL -->|"Valid"| AGG["5. S4 Aggregator (on_match) + S5 History Router"]
  AGG --> OK["Persist Decision (evidence, section_checks, route, tokens)"]
  VAL -->|"Invalid / Hallucinated quote"| REP{"Repairs < 1?"}
  REP -->|"Yes"| CALL
  REP -->|"No"| FB["Fallback: NEEDS_REVIEW (system_generated=true)"]
```

### 2.1 Model & Pipeline Choices
- **Hosting (Managed API vs Self-Hosting):** Uses managed HTTPS (`claude-haiku-5.5` via OpenRouter / Anthropic API) to avoid GPU ops, idle capacity during `5×` bursts, and cold starts—and because the Zero-FP winner is proprietary (revisit self-hosting only under hard data residency if an open-weight model clears `0` FP on eval).
- **Model Selection (`Haiku 5.5`):** API alternatives on 200-row `dev_bench` (`A5` `GPT-5.6 Luna`, `A6` `Mistral Large`, `A7` `Llama 4`, [RESULTS.md](RESULTS.md) §3) caused **`9–16` false accusations** on `150` legit jobs. Only Claude models hit `0` FP; `Haiku 5.5` beat `Sonnet`/`Opus` on recall (`0.84` vs `0.70`/`0.66`) at `11–27×` lower cost.
- **No Model Cascade:** Larger models (`A3`/`A4`) cut dev recall (`-14..18 pp`). Even running Sonnet only on the `30%` `NEEDS_REVIEW` slice (`~$2.18/1k` vs `$1M+/mo` human labor) dropped review `45% → 26%` by flipping **`7/50` dev frauds to `ALLOWED`**. **`v2-s5` + `$0` `S5` router** cut review `45% → 34%` dev (`40% → 30%` eval) while holding **`0.92–0.94` recall**.

### 2.2 Core Safeguards (`S6` Pipeline)
- **Checklist + Rules (`S3+S4`):** LLM outputs per-section `"yes"`/`"no"`/`"unclear"`; `aggregate_decision()` maps `on_match` in `policies/*.json` + verified quotes to the label (no code edits for rule changes). Clarified `§5` (`v2-s5`) avoids flagging missing `company_profile` when an employer is named consistently.
- **Repeat-Fraud Router (`S5`):** Matches dataset `#EMAIL/#URL/#PHONE` tokens and template hashes against dev/analyst-confirmed fraud history, setting `route="review"` on `ALLOWED` hits **without altering labels** *(prod: raw contact canonicalization, allowlists, Redis Sets with eviction on `approved`)*.
- **Injection & Grounding:** Drops `fraudulent`; wraps untrusted text in `<<<POSTING>>>` with zero tools/URLs (blocks tool abuse/SSRF; residual label-manipulation risk is mitigated by delimiter escaping, offline adversarial tests, and `S5`). Server matches quotes verbatim in **untruncated** text (`observations` holds missing fields).
- **Confidence & Faults:** Uncalibrated `confidence` is display-only. Ambiguity → `NEEDS_REVIEW`; provider faults raise `ProviderError` (`MAX_ATTEMPTS=3` or `q:dlq`, never silent `ALLOWED`).

---

## 3. Data Model & Policy Lifecycle

### 3.1 PostgreSQL Schema (7 Tables — `app/database/schema.py`)

| Table | Purpose | Key Invariants |
|---|---|---|
| `postings` | Immutable posting revisions | `Unique(job_id, content_hash)` so stored `start/end` quote offsets stay exact |
| `policies` | Versioned policy JSON | `version` unique, `body_hash`, `status` (`draft`/`published`), `<= 1` `is_active` |
| `batches` / `batch_tasks` | Bulk upload tracking | Join `(batch_id, task_id)` preserves batch counts across idempotent task reuse |
| `tasks` | Idempotent jobs & Outbox | `idempotency_key = sha256(posting_id\|policy_id\|config_hash)`, `priority`, `attempts`, `claimed_at` |
| `decisions` | Append-only AI + Human verdict | `label`, `sections_key`, `evidence` (offsets), `observations`, `section_checks`, `route`, `resolution` |
| `task_attempts` | Per-attempt execution audit | `attempt`, `status`, `error_code`, `retryable`, `queue_wait_ms`, `inference_ms`, `repaired`, tokens |

### 3.2 RabbitMQ (6 Queues) & Redis Hot Cache (`rabbitmq.py`, `cache.py`, `celery_app.py`)
- **RabbitMQ (Durable + Manual ACK):** `q:label:online`, `q:label:backfill`, `q:outbox` (Beat 2s), `q:write:online`, `q:write:backfill`, `q:dlq`.
- **Redis Hot Cache:** `task:{id}` (`3600s` status/attempt logs), `decision:latest:{job_id}` (`86400s` `<10ms` HTTP reads), `policy:active` & `policy:v:{ver}` (invalidated on change).

### 3.3 Policy Changes, Pinning & Selective Backfill
1. **Publish vs. Rollback (`activate`):** `POST /publish` freezes draft, enables `is_active`, and updates Redis `policy:active` (cached `/latest` responses stay warm with `stale: true`). `POST /activate` (rollback) also deletes `decision:latest:*` so `v1` decisions serve immediately while keeping `v2` history; queued tasks retain their pinned `policy_id`.
2. **Selective Backfill *(Prod scale-up; MVP `/relabel` queues all latest)*:** Sync `is_live`/`expires_at` to skip `60–75%` expired jobs (`3–4×` smaller) and scope by changed section (`v1 → v2-s5` re-labels only active `§5` `NEEDS_REVIEW`; new bans like `§6` keyword-filter `ALLOWED` items first on Batch API).

---

## 4. Scaling, Reliability & Latency Budget

### 4.1 Capacity Sizing (`L = λ × W` at `70%` utilization)
Calibrated to **`S6` (`v2-s5`) fixed-400 eval** ([RESULTS.md](RESULTS.md) §2.4): **`4.71s`** mean wall time (`p50=4.3s`, `p95=7.3s`, incl. `1.03` calls/posting), **`2,246 in / 820 out`** avg tokens:

| Workload | Rate (/s) | Conc. Calls | Slots @ 70% | Tokens/min (`2,246 in / 820 out`) |
|---|---:|---:|---:|---:|
| Average online (`200k/day`) | `2.31` | `~11` | `~16` | `0.31M in / 0.11M out` |
| Peak online (`5× avg`) | `11.57` | `~55` | `~78` | `1.56M in / 0.57M out` |
| 30d full backfill in 24h (`6M` worst-case*) | `69.44` | `~327` | `~467` | `9.36M in / 3.41M out` |
| **Peak + 24h full backfill** | **`81.02`** | **`~382`** | **`~545`** | **`10.92M in / 3.98M out`** |
| 10× peak online | `115.74` | `~545` | `~779` | `15.60M in / 5.69M out` |
| 10× peak + 10× full backfill | `810.19` | `~3,816` | `~5,451` | `109.2M in / 39.8M out` |

*\*Selective live-only filtering (§3.3) cuts backfill volume `3–4×` (`~1.5M–2M`); section-scoped updates up to `10×`.*

- **Bottleneck #1 — Operational (Breaks First): Human Review Queue:** At `200k/day` and `30%` `NEEDS_REVIEW`, humans face `60,000` reviews/day = **`~2,000` hrs/day (`~250` daily 8h shifts ≈ `~350–375` FTEs for 7-day coverage at `~160–173` hrs/mo)** vs `~$126/day` API spend. Production pairs **Fixed Daily Review Budget + 3-Tier Triage** (*Tier 1 `<15m`*: `S5` hits `25/25` precision + high-risk cues; *Tier 2*: `§5` anomalies up to cap; *Tier 3 overflow*: soft-allow + post-hoc sampling) with **upstream employer-form validation** (requiring company name + verified domain).
- **Bottleneck #2 — Technical: LLM Quotas:** Provider RPM/TPM limits break before Postgres/Python. Reserve `online` quota via Redis token bucket, offload backfill to separate-quota Batch API, and add PgBouncer/`created_at` partitioning/read replicas at 10×.

### 4.2 `60s` p95 SLO, Timeouts, Scaling & Recovery
- **Measured Local Benchmark ([RESULTS.md](RESULTS.md) §6):** Ingest **`56.5ms` p50 / `70.5ms` p95**; E2E **`9.35s` p50 / `15.35s` p95** (`<= 60s`); Redis **`7.13ms` p50 / `9.16ms` p95** @ `681.8 QPS`.
- **3-Layer Timeouts:** `5s`/`20s` HTTP → **`35s` task deadline** (in-worker retries + 1× repair; cross-attempt Outbox retries trade latency for durability beyond `60s`) → **`90s` Outbox lease recovery**.
- **Zero-Downtime Scaling:** `docker compose up -d --scale worker-online=4 --no-recreate` scales live without restarting other containers; `stop_grace_period: 40s` (`> 35s`) drains active threads cleanly.

| Failure Mode | Built-in Protection | Recovery |
|---|---|---|
| LLM `5xx` / timeout | Exponential backoff (`2^attempt`s, max `3` attempts) → `failed` + `q:dlq` | `POST /api/dlq/replay` (or UI button) |
| `401/402/403/400` | `retryable=false` → straight to `q:dlq` (zero wasted retries) | Fix credentials, replay DLQ |
| Backfill `429` storm | Isolated in `q:label:backfill`; honors `Retry-After` | `online` continues uninterrupted |
| Worker/Writer/Broker crash | Unacked AMQP requeue + `90s` Outbox + DB fallback on Redis miss | Automatic claim or Outbox re-dispatch |

---

## 5. Cost Model (Measured OpenRouter Spend & Scale Projections)

Formula: `cost/1k = 1000 × (in × in_rate + out × out_rate) / 1e6` (from [RESULTS.md](RESULTS.md) §2.4 eval & §3 `dev_bench`):

| Strategy | `/1k` | 6M new/mo | 6M + 4 backfills/mo | Notes |
|---|---:|---:|---:|---|
| **`S6` + Selective Live (`~2M`) + Batch API (`-50%`)** *(target)* | **`$0.63` / `$0.315`** | **`$3,780`** | **`$6,300`** *(6M + 4×2M)* | Cuts backfill `6×` (`$15,120 → $2,520`) by skipping expired jobs + Batch API |
| **`S6` (`Haiku 5.5 + v2-s5 + S5`, 30M worst-case)** | **`$0.63`** *(eval)* | **`$3,780`** | **`$18,900`** *(30M)* | Measured default (`2,246 in / 820 out`; `0/300` FP, `92%` screen recall) |
| **`S5` (`Haiku 5.5 + v1 + S5`)** | `$0.65` *(eval)* | `$3,900` | `$19,500` *(30M)* | `v1` baseline (`93%` screen recall, `40%` review) |
| **`A8` Tool-using Orchestrator** | `$2.27` *(eval)* | `$13,620` | `$68,100` *(30M)* | Rejected (`3.6×` cost, `2.5×` p95 latency vs `S6` eval) |
| **`A3` `Sonnet 5.5` only** | `$7.26` *(dev)* | `$43,560` | `$217,800` *(30M)* | Rejected (`11×` cost, `-14 pp` dev recall `0.70`—disqualifies cascade) |

- **Prompt Caching (~`11–15%` Extra Savings):** At Haiku's `1:5` pricing (`$0.10/M` in vs `$0.50/M` out on `S6`), input is only `35%` of spend (`65%` output). `SYSTEM_PROMPT + v2-s5` (`3,206` chars ≈ `750–850` tokens) sits just under provider `1,024–2,048` token minimums—adding `~300` tokens of static rubric unlocks prefix caching (`$0.63 → ~$0.53–$0.55/1k`).
- **Infra & Human Review:** Infra placeholder ~`$1,000/mo` (~`$0.167/1k` at `6M`). At `6M/mo` (`2 min/review`), cutting `NEEDS_REVIEW` from `v1` (`39–40%` = `78k–80k` hrs/mo) to `v2-s5` (`30%` = `60k` hrs/mo = **`~350–375` FTEs**) saves **`18,000–20,000` analyst-hours/mo (`~600–667` hrs/day)**; enforced via §4.1 budget controls.

---

## 6. Evaluation, Drift Alerts & Safe Rollout

- **Offline Eval & Analyst UI:** Frozen 400 eval ([RESULTS.md](RESULTS.md)); UI provides 7-pill triage, inline quotes, `task_attempts`, policy diff/`.docx/.pdf` import, rollback, and DLQ replay (`GET /api/dlq` API).
- **Drift Detection & 3 Rollout Gates** *(Prod blueprint; MVP persists `resolution`, `system_generated`, `policy_sections`)*:

  | Metric | Baseline | Warn | Page / Action |
  |---|---:|---|---|
  | `system_generated` fallback | `1.0%` | `> 2%` (1h) | `> 5%` → inspect provider/schema, rollback |
  | Daily `NEEDS_REVIEW` rate | `30%` | `±5 pp` vs 7d | `> 40%` → engage Tier 3 overflow (`+5 pp = +10k hrs/mo`) |
  | Per-section rate (`§1..§6`) | 7d base | `> 2×` or `PSI > 0.2` | Audit new scam campaign or policy ambiguity |
  | Override (`VIOL → approved`) | `0%` | `> 1%` daily | `> 2%` → pause auto-takedown, route to review |
  | Delayed reports (`ALLOWED`) | Cohort | `> 1.5×` base | Mine campaign, update `S5` / policy draft |

  **Rollout Gates:** *Offline* (`0%` FP on dev + regression) → *Shadow* (`24h` / `1k–5k` live, `50–100` audited disagreements) → *Canary* (`5% → 25% → 100%` / `24–48h` with auto-rollback). Feedback (`decisions.resolution`) drives version-gated policy/prompt drafts—never unsupervised online weights.

---

## 7. MVP Decision Log & Known Limitations

| Area | MVP Choice | Production Upgrade |
|---|---|---|
| **Queue & writer** | RabbitMQ (`acks_late`) + Celery pools + `writer.py` (`50/200ms`) | Quorum queues + singleton Beat + global Redis RPM/TPM limiter |
| **Hot cache** | Redis KV (`decision:latest:*`, `policy:*`, `task:*`) | Replication + AOF for `<10ms` HTTP reads cleanly isolated from queues |
| **Pipeline & UI** | **S6** (`Haiku 5.5` + `S4` + `S5` + `v2-s5`); Vanilla JS UI | Incremental Redis Sets for `S5`; React/Next.js only if UI complexity grows |

**Known MVP Limitations:** (1) No auth/RBAC on local MVP endpoints; (2) `writer.py` polls `q:write:*` with `50ms` idle backoff to batch cleanly; (3) Beat (`-B`) runs embedded in `worker-backfill` (extract singleton Beat before scaling backfill replicas); (4) `dashboard_stats()` aggregates in Python & `enqueue_backfill()` submits in 1 request; (5) multi-replica workers share `./logs/worker.jsonl` unless switched to `stdout`; (6) no cross-container Redis RPM/TPM bucket yet, and `build_live_router_history()` queries resolved decisions per task (move to incremental Redis Sets with eviction on `approved`).
