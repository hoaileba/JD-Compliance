# Stress Test

Lightweight load & SLO verification against the running 7-service Docker Compose stack (`db` + `rabbitmq` + `redis` + `api` + `worker-online` + `worker-backfill` + `writer`).

All stress-test postings use synthetic `stress-<run_id>-<i>` IDs and never touch the fixed 400 eval IDs.

## Scenarios

1. **Mixed (online burst + Redis `/latest` read load):**
   ```bash
   python -m stress_test.run --mode mixed --total 100 --concurrency 10 --reads 300
   ```
2. **Online burst only (verify end-to-end `p95 <= 60s` SLO):**
   ```bash
   python -m stress_test.run --mode online --total 200 --concurrency 20
   ```
3. **Batch ingest & batch DB writer throughput:**
   ```bash
   python -m stress_test.run --mode batch --total 300 --batch-size 25 --concurrency 6
   ```
4. **Redis hot read cache (`GET /api/postings/{job_id}/latest`):**
   ```bash
   python -m stress_test.run --mode read-cache --reads 500 --concurrency 25
   ```

Tip: test with `LLM_PROVIDER=mock` first to benchmark pure infrastructure (FastAPI + RabbitMQ queues + Celery workers + Batch DB writer + Redis cache + PostgreSQL) before testing with a real hosted LLM (where provider TPM/RPM quotas become the bottleneck).
