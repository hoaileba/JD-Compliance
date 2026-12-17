"""Batch DB writer. Run with `python -m app.writer`."""
import logging
import signal
import threading

from app import services
from app.config import Q_DLQ, WRITE_QUEUES, settings, setup_logging
from app.database import get_store, init_db, session_scope

log = logging.getLogger("writer")


def flush_once(max_items: int | None = None, max_wait_s: float = 0.0) -> int:
    """Claim up to max_items results, commit to PostgreSQL in 1 tx, then update cache, DLQ, and ACK."""
    store = get_store()
    items, ack_all, nack_all = store.claim_batch(
        WRITE_QUEUES, max_items=max_items or settings.writer_batch_size, max_wait_s=max_wait_s
    )
    if not items:
        return 0

    try:
        with session_scope() as session:
            task_updates, decision_updates, dlq_items = services.apply_write_batch(session, items)
    except Exception:
        nack_all(True)
        raise

    for tv in task_updates:
        try:
            store.set_task_state(tv["task_id"], tv)
        except Exception as exc:
            log.warning("could not cache task %s in Redis: %r", tv["task_id"], exc)
    for job_id, dv in decision_updates:
        try:
            store.set_latest_decision(job_id, dv)
        except Exception as exc:
            log.warning("could not cache latest decision for %s in Redis: %r", job_id, exc)
    for dlq in dlq_items:
        try:
            store.push(Q_DLQ, dlq)
            log.error("task %s (job=%s) moved to DLQ (%s): %s",
                      dlq["task_id"], dlq["job_id"], dlq["error_code"], dlq["error"][:200])
        except Exception as exc:
            log.warning("could not push task %s to DLQ: %r", dlq["task_id"], exc)

    ack_all()
    log.info("flushed %d item(s) to PostgreSQL + Redis (%d latest cached, %d dlq)",
             len(items), len(decision_updates), len(dlq_items))
    return len(items)


def main() -> None:
    setup_logging("writer")
    init_db()
    with session_scope() as session:
        services.seed_v1(session)
    store = get_store()
    log.info("batch writer started: store=%s batch_size=%d flush_ms=%d",
             store.kind, settings.writer_batch_size, settings.writer_flush_ms)

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda s, _: stop.set())

    flush_wait = settings.writer_flush_ms / 1000.0
    while not stop.is_set():
        try:
            flush_once(max_wait_s=flush_wait)
        except Exception as exc:
            log.exception("writer loop error: %r", exc)
            stop.wait(1.0)

    try:
        while flush_once(max_wait_s=0) > 0:
            pass
    except Exception as exc:
        log.warning("final drain error: %r", exc)
    log.info("batch writer stopped")


if __name__ == "__main__":
    main()
