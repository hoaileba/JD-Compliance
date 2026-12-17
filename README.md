# ALICE — Agentic Policy Labeling

Labels job postings against a **versioned, editable policy** with an LLM, cites **verbatim evidence** validated server-side with character offsets, and preserves full audit history in PostgreSQL.

- [DESIGN.md](DESIGN.md): system architecture (Part A), scaling/cost analysis, and MVP trade-offs
- [RESULTS.md](RESULTS.md): fixed 400-posting evaluation, S0–S6 / A1–A10 comparisons (incl. a self-hosted Qwen3.5-9B), and local load benchmark
- [docs/IMPLEMENTATION.md](docs/IMPLEMENTATION.md): how the MVP is built (schema, queues, cache, timeouts, decision log)
- [research/](research/README.md): the experiment harness and every per-posting result; recomputes all RESULTS tables offline
- [architecture.drawio](architecture.drawio) ([SVG render](docs/images/system-design.drawio.svg)): full MVP & 10× scale-up diagrams

## Quick start (Docker Compose)

```bash
cp .env.example .env          # set LLM_PROVIDER=openai + LLM_API_KEY (OpenRouter, Haiku 5.5 as evaluated), or keep mock
docker compose up --build     # Postgres + RabbitMQ + Redis + API/UI + Celery Online/Backfill + Batch Writer + Flower
# Open http://localhost:8000 (Admin UI), http://localhost:5555 (Flower), http://localhost:15672 (RabbitMQ, alice/alice)
```

With `LLM_PROVIDER=mock`, the stack runs offline for UI testing (`NEEDS_REVIEW` stub). For live inference, point any OpenAI-compatible `/chat/completions` endpoint in `.env`:

| Provider | `LLM_BASE_URL` | `LLM_MODEL` (example) |
|---|---|---|
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| Groq | `https://api.groq.com/openai/v1` | `llama-3.1-8b-instant` |
| OpenRouter | `https://openrouter.ai/api/v1` | `anthropic/claude-haiku-5.5` |
| Ollama (local, no key) | `http://host.docker.internal:11434/v1` | `qwen2.5:7b-instruct` |

## Running tests locally (no Docker, no network)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

Tests use throwaway SQLite and the in-memory `MemoryStore` mirror of `HybridStore` (RabbitMQ + Redis).

## Data, demo and evaluation

With `.venv` active (`.venv/bin/python -m ...`), scripts auto-load `.env` and target the dataset or running API:

```bash
python -m utils.dataset                             # fetch pinned HF revision, assert 17,880 / 866 / 400 split
python -m utils.seed_dev --n 30                     # submit 30 DEV postings to populate the UI
python -m utils.policy_demo                         # v1 ALLOWED -> publish v2 -> v2 VIOLATING (§6)
python -m app.labeler.evaluate --split dev --sample 40      # dev tuning runs
python -m app.labeler.evaluate --split eval --concurrency 4 # frozen fixed-400 eval
python -m stress_test.run --mode mixed --total 100          # local E2E SLO & Redis cache benchmark
```

## Architecture summary

![ALICE System Architecture](docs/images/system-design.drawio.svg)

- **Priority & queue isolation:** RabbitMQ runs 6 durable queues (`q:label:online` > `q:label:backfill`, `q:outbox`, `q:write:online` > `q:write:backfill`, `q:dlq`). Separate Celery pools (`worker-online -c 4`, `worker-backfill -c 2` + Beat `2s`) use `task_acks_late=True` and `prefetch=1`; `writer.py` coalesces `50` items / `200ms` into 1 Postgres TX before updating Redis and calling `basic_ack`.
- **3-layer timeouts & traceability:** `5s` connect / `20s` read HTTP timeouts, `35s` hard per-task deadline (retries + repair), and `90s` Outbox lease recovery. Non-retryable `401/402/403/400` errors route straight to `q:dlq`; every attempt and token count logs to `task_attempts` and `./logs/*.jsonl` (secret-redacted).
- **Hot reads vs worklist queries:** `/api/tasks/{id}` and `/api/postings/{job_id}/latest` read Redis first (`<10ms` HTTP, flagging `stale: true` on version mismatch); worklist search queries PostgreSQL.
- **S6 labeling pipeline (`app.labeler.label()`):** `SYSTEM_PROMPT` (`PROMPT_HASH=a4ee70f9b948f2db`) + full policy JSON (`policies/v2-s5.json` default in Docker Compose) → bounded `LLM_MAX_TOKENS=1500` call → exact-substring validator (`MAX_REPAIRS=1`) → `S4` declarative `on_match` aggregator → `S5` deterministic router (`route="review"` without mutating policy labels).

### Code map

| Path | Responsibility |
|---|---|
| `app/config/` | Settings (`settings.py`), env loader, rotating JSONL logger (`logging.py`) |
| `app/database/` | ORM schema (`schema.py`), SQLAlchemy (`connector.py`), `RabbitMQBroker` (`rabbitmq.py`), `RedisStore`/`HybridStore` (`cache.py`) |
| `app/labeler/` | Prompts (`prompt.py`), LLM adapters (`model.py`), S3/S4 validator & `label()` (`core.py`), S5 router (`router.py`), CLI eval (`evaluate.py`) |
| `app/services/` & `app/api/` | Business services & 24 FastAPI routes (`system.py`, `postings.py`, `tasks.py`, `policies.py`) |
| `app/celery_app.py`, `worker.py`, `writer.py` | Celery worker/Beat app, task handler, and Batch DB Writer |
| `app/static/`, `utils/`, `stress_test/` | Vanilla JS Analyst UI, dataset/demo scripts, and local SLO benchmark |

## API

| Method | Route | Purpose |
|---|---|---|
| POST | `/api/postings` | Submit one posting → `202 {task_id, job_id, status}` |
| POST | `/api/batches` | Submit `{postings: [...]}` → `202 {batch_id, task_ids}` |
| POST | `/api/postings/upload` | Upload `.csv`, `.json`, `.jsonl`, `.docx`, `.pdf` (`?limit=`) → `202` |
| POST | `/api/postings/bulk-relabel` | Re-label selected `job_ids` under a chosen published policy |
| POST | `/api/postings/bulk-resolve` | Record analyst resolution (`confirmed_violating` / `approved` / `escalated` / `null`) |
| POST | `/api/tasks/{id}/retry` | Retry a failed task immediately |
| GET / POST | `/api/dlq` & `/api/dlq/replay` | Inspect failed/poison tasks in `q:dlq` and replay back to `q:label:*` |
| GET | `/api/batches/{id}` | Per-batch status counts (accurate under idempotent reuse) |
| GET | `/api/tasks/{id}` | Hot status from Redis (Postgres fallback) + attempt logs & decision |
| GET | `/api/postings` | Filtered worklist (`label`, `section`, `policy_version`, `status`, `state`, `resolution`, `q`, `sort`, `page`, `page_size`) |
| GET | `/api/postings/{job_id}/latest` | Marketplace lookup (Redis-first, Postgres fallback, `stale` flag) |
| GET / POST | `/api/postings/{job_id}` & `/relabel` | Full revision/decision history & single-job re-label (`?policy_version=`) |
| GET / POST / PATCH | `/api/policies` & `/{version}` & `/import` | List policies, create/edit draft JSON, or import `.pdf/.docx/.txt/.md` |
| POST | `/api/policies/{version}/publish` | Freeze draft + activate + update Redis `policy:active` |
| POST | `/api/policies/{version}/activate` | Rollback to a published version + invalidate `decision:latest:*` |
| POST | `/api/policies/{version}/relabel` | Queue backfill for all latest postings on `q:label:backfill` |
| GET | `/api/stats` & `/health` | Dashboard KPIs/queue depths/active policy & DB/RabbitMQ/Redis health check |

Interactive Swagger UI: `http://localhost:8000/docs`.

## Policy change without code change

Policies are JSON (`policies/v1.json`, `policies/v2-s5.json` default in Docker Compose): `version`, `title`, `decision_rule`, `sections[{id,title,text,on_match}]`, `edge_cases[]`. Edit/publish a draft in the UI (`Policies`) or import a document; `policies/v2.json` adds `§6` (pre-interview remote-access installs), demonstrated live by `utils.policy_demo`. Roll back anytime with 1-click *Activate*.

## Known limitations

No auth/RBAC in the local MVP, confidence scores are uncalibrated, and production scaling items (singleton Beat, selective Batch API backfill, global Redis RPM/TPM limiter) are documented in [DESIGN.md](DESIGN.md) §7.
