"""Core labeling task handler (called by Celery workers and offline unit tests)."""
import logging
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app import services
from app.config import LABEL_QUEUES, log_llm_trace, settings, write_queue_for
from app.database import Task, get_store, now, session_scope
from app.labeler import ProviderError, label

log = logging.getLogger("worker")


def run_label_message(msg: dict, provider) -> bool:
    """Validate lease, run policy-grounded LLM labeling, trace attempt, and push to Batch Writer."""
    store = get_store()
    task_id = msg["task_id"]
    priority = msg.get("priority", 10)
    policy_version = msg.get("policy_version")
    enqueued_ts = msg.get("enqueued_ts")
    queue_wait_ms = max(0, int((time.time() - enqueued_ts) * 1000)) if enqueued_ts else None

    with session_scope() as session:
        task = session.scalar(
            select(Task)
            .options(joinedload(Task.posting), joinedload(Task.policy))
            .where(Task.id == task_id)
        )
        if task is None or task.status != "pending":
            return True
        if task.claimed_at is not None:
            claimed_at = task.claimed_at if task.claimed_at.tzinfo else task.claimed_at.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - claimed_at).total_seconds() < settings.task_requeue_after_s:
                return True
        task.claimed_at = now()
        job_id = task.posting.job_id
        posting_id = task.posting_id
        posting = dict(task.posting.content)
        policy_version = policy_version or task.policy.version
        policy = services.get_policy_body_cached(session, policy_version) or dict(task.policy.body)
        router_history = services.build_live_router_history(session, exclude_posting_id=posting_id)
        attempt = task.attempts + 1

    try:
        store.mark_task_running(task_id, attempt)
    except Exception as exc:
        log.warning("could not mark task %s running in cache: %r", task_id, exc)

    write_q = write_queue_for(priority)
    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.perf_counter()
    deadline = time.monotonic() + settings.task_deadline_s

    try:
        result = label(posting, policy, provider, deadline=deadline, router_history=router_history)
    except ProviderError as exc:
        infer_ms = int((time.perf_counter() - t0) * 1000)
        log.warning("task %s provider error (%s, retryable=%s, attempt=%d): %r",
                    task_id, exc.code, exc.retryable, attempt, exc)
        log_llm_trace({
            "task_id": task_id, "job_id": job_id, "posting_id": posting_id, "attempt": attempt,
            "policy_version": policy_version, "status": "error", "error_code": exc.code,
            "retryable": exc.retryable, "error": str(exc)[:300],
            "queue_wait_ms": queue_wait_ms, "inference_ms": infer_ms,
        })
        store.push(write_q, {
            "task_id": task_id, "priority": priority, "attempt": attempt, "ok": False,
            "error_code": exc.code, "retryable": exc.retryable, "error": repr(exc),
            "queue_wait_ms": queue_wait_ms, "inference_ms": infer_ms, "started_at": started_at,
        })
        return True
    except Exception as exc:
        infer_ms = int((time.perf_counter() - t0) * 1000)
        log.exception("task %s unexpected error (attempt=%d): %r", task_id, attempt, exc)
        log_llm_trace({
            "task_id": task_id, "job_id": job_id, "posting_id": posting_id, "attempt": attempt,
            "policy_version": policy_version, "status": "error", "error_code": "unexpected_error",
            "retryable": True, "error": repr(exc)[:300],
            "queue_wait_ms": queue_wait_ms, "inference_ms": infer_ms,
        })
        store.push(write_q, {
            "task_id": task_id, "priority": priority, "attempt": attempt, "ok": False,
            "error_code": "unexpected_error", "retryable": True, "error": repr(exc),
            "queue_wait_ms": queue_wait_ms, "inference_ms": infer_ms, "started_at": started_at,
        })
        return True

    res_dict = result.to_dict()
    log_llm_trace({
        "task_id": task_id, "job_id": job_id, "posting_id": posting_id, "attempt": attempt,
        "policy_version": policy_version, "status": "ok", "model": result.model,
        "label": result.label, "sections": result.policy_sections,
        "llm_calls": result.llm_calls, "repaired": result.llm_calls > 1,
        "system_generated": result.system_generated, "validation_notes": result.validation_notes,
        "queue_wait_ms": queue_wait_ms, "inference_ms": result.latency_ms,
        "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
    })
    store.push(write_q, {
        "task_id": task_id, "priority": priority, "attempt": attempt, "ok": True,
        "queue_wait_ms": queue_wait_ms, "started_at": started_at, "result": res_dict,
    })
    log.info("task %s labeled -> %s %s (queue=%sms, infer=%sms)",
             task_id, result.label, result.policy_sections, queue_wait_ms, result.latency_ms)
    return True


def process_one(provider, timeout_s: float = 0.0) -> bool:
    """Pull one message from store (online > backfill) and process it with manual ACK/NACK."""
    store = get_store()
    claimed = store.claim(LABEL_QUEUES, timeout_s=timeout_s)
    if claimed is None:
        return False
    _, msg, ack, nack = claimed
    try:
        run_label_message(msg, provider)
    except Exception:
        nack(True)
        raise
    ack()
    return True
