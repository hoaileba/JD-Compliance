# Implementation notes (built MVP)

Details of the system as built with Docker Compose. The production design and its reasoning are in
[DESIGN.md](../DESIGN.md); this file holds the implementation detail that design refers to.

## MVP vs production

| Concern | Built MVP | Production |
|---|---|---|
| Workers | 2 fixed pools (`worker-online -c 4`, `worker-backfill -c 2`) | online pool autoscaled on oldest-message age; backfill pool throttled |
| LLM quota | thread limits + `429 Retry-After` backoff | global Redis token bucket reserving quota for online; backfill through the Batch API |
| Database | single Postgres 16 | primary + PgBouncer + read replica; partitioned by `created_at` at 10× |
| Backfill | `POST /api/policies/{ver}/relabel` relabels every latest posting | live postings only, scoped to the changed sections |
| Access | open local API | load balancer with JWT and roles for publish, rollback and DLQ replay |

## Data flow

1. **Ingest (`api`):** Validates input (stripping `fraudulent`), writes `Posting + Task(pending)` to **PostgreSQL**, pushes to **RabbitMQ** (`q:label:online` prio 10, `q:label:backfill` prio 0), and returns `202`.
2. **Label (`worker-online` `-c 4` / `worker-backfill` `-c 2`):** Celery (`acks_late=True`, `prefetch=1`) runs the **S6** pipeline (`<= 35s`), pushes output to `q:write:*`, then ACKs `q:label:*` (isolating backfill from live traffic).
3. **Batch Commit & Cache (`writer`):** Coalesces `<= 50` items / `200ms` (`q:write:online` first) into **1 Postgres TX** (`Decision + TaskAttempt`), updates **Redis** hot KV (`<10ms` HTTP), routes poison jobs to `q:dlq`, then `basic_ack`s.
4. **Recovery (`q:outbox`):** Celery Beat (`2s`) runs `relay_outbox` (`FOR UPDATE SKIP LOCKED`) to re-queue tasks stalled `> 90s`.

## Storage, queues and cache

### PostgreSQL Schema (7 Tables — `app/database/schema.py`)

| Table | Purpose | Key Invariants |
|---|---|---|
| `postings` | Immutable posting revisions | `Unique(job_id, content_hash)` so stored `start/end` quote offsets stay exact |
| `policies` | Versioned policy JSON | `version` unique, `body_hash`, `status` (`draft`/`published`), `<= 1` `is_active` |
| `batches` / `batch_tasks` | Bulk upload tracking | Join `(batch_id, task_id)` preserves batch counts across idempotent task reuse |
| `tasks` | Idempotent jobs & Outbox | `idempotency_key = sha256(posting_id\|policy_id\|config_hash)`, `priority`, `attempts`, `claimed_at` |
| `decisions` | Append-only AI + Human verdict | `label`, `sections_key`, `evidence` (offsets), `observations`, `section_checks`, `route`, `resolution` |
| `task_attempts` | Per-attempt execution audit | `attempt`, `status`, `error_code`, `retryable`, `queue_wait_ms`, `inference_ms`, `repaired`, tokens |

### RabbitMQ (6 Queues) & Redis Hot Cache (`rabbitmq.py`, `cache.py`, `celery_app.py`)
- **RabbitMQ (Durable + Manual ACK):** `q:label:online`, `q:label:backfill`, `q:outbox` (Beat 2s), `q:write:online`, `q:write:backfill`, `q:dlq`.
- **Redis Hot Cache:** `task:{id}` (`3600s` status/attempt logs), `decision:latest:{job_id}` (`86400s` `<10ms` HTTP reads), `policy:active` & `policy:v:{ver}` (invalidated on change).

## Timeouts, scaling and recovery

### `60s` p95 SLO, Timeouts, Scaling & Recovery
- **Measured Local Benchmark ([RESULTS.md](../RESULTS.md) §6):** Ingest **`56.5ms` p50 / `70.5ms` p95**; E2E **`9.35s` p50 / `15.35s` p95** (`<= 60s`); Redis **`7.13ms` p50 / `9.16ms` p95** @ `681.8 QPS`.
- **3-Layer Timeouts:** `5s`/`20s` HTTP → **`35s` task deadline** (in-worker retries + 1× repair; cross-attempt Outbox retries trade latency for durability beyond `60s`) → **`90s` Outbox lease recovery**.
- **Zero-Downtime Scaling:** `docker compose up -d --scale worker-online=4 --no-recreate` scales live without restarting other containers; `stop_grace_period: 40s` (`> 35s`) drains active threads cleanly.

| Failure Mode | Built-in Protection | Recovery |
|---|---|---|
| LLM `5xx` / timeout | Exponential backoff (`2^attempt`s, max `3` attempts) → `failed` + `q:dlq` | `POST /api/dlq/replay` (or UI button) |
| `401/402/403/400` | `retryable=false` → straight to `q:dlq` (zero wasted retries) | Fix credentials, replay DLQ |
| Backfill `429` storm | Isolated in `q:label:backfill`; honors `Retry-After` | `online` continues uninterrupted |
| Worker/Writer/Broker crash | Unacked AMQP requeue + `90s` Outbox + DB fallback on Redis miss | Automatic claim or Outbox re-dispatch |

## MVP Decision Log & Known Limitations

| Area | MVP Choice | Production Upgrade |
|---|---|---|
| **Queue & writer** | RabbitMQ (`acks_late`) + Celery pools + `writer.py` (`50/200ms`) | Quorum queues + singleton Beat + global Redis RPM/TPM limiter |
| **Hot cache** | Redis KV (`decision:latest:*`, `policy:*`, `task:*`) | Replication + AOF for `<10ms` HTTP reads cleanly isolated from queues |
| **Pipeline & UI** | **S6** (`Haiku 5.5` + `S4` + `S5` + `v2-s5`); Vanilla JS UI | Incremental Redis Sets for `S5`; React/Next.js only if UI complexity grows |

**Known MVP Limitations:** (1) No auth/RBAC on local MVP endpoints; (2) `writer.py` polls `q:write:*` with `50ms` idle backoff to batch cleanly; (3) Beat (`-B`) runs embedded in `worker-backfill` (extract singleton Beat before scaling backfill replicas); (4) `dashboard_stats()` aggregates in Python & `enqueue_backfill()` submits in 1 request; (5) multi-replica workers share `./logs/worker.jsonl` unless switched to `stdout`; (6) no cross-container Redis RPM/TPM bucket yet, and `build_live_router_history()` queries resolved decisions per task (move to incremental Redis Sets with eviction on `approved`).
