"""Durable posting/task ingestion, queue outbox dispatch, batch DB commit, retry & DLQ replay."""
import hashlib
import logging
import time
import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import BACKFILL_PRIORITY, ONLINE_PRIORITY, Q_DLQ, label_queue_for, settings
from app.database import (
    BatchTask,
    Decision,
    Policy,
    Posting,
    Task,
    TaskAttempt,
    get_store,
    latest_decision_view,
    now,
    task_view,
)
from app.labeler import PROMPT_HASH, build_history, clean_posting, content_hash, load_history, merge_history
from app.services.policies import get_active_policy

log = logging.getLogger("services.tasks")


def config_hash() -> str:
    model = settings.llm_model if settings.llm_provider != "mock" else "mock"
    raw = (
        f"{settings.llm_provider}|{settings.llm_base_url}|{model}|"
        f"{settings.llm_temperature}|{settings.llm_json_mode}|"
        f"{settings.max_field_chars}|{PROMPT_HASH}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def upsert_posting(session: Session, raw: dict) -> Posting:
    job_id = str(raw.get("job_id") or f"sub-{uuid.uuid4().hex[:10]}")
    content = clean_posting(raw)
    digest = content_hash(content)
    posting = session.scalar(select(Posting).where(Posting.job_id == job_id, Posting.content_hash == digest))
    if posting is not None:
        return posting
    try:
        with session.begin_nested():
            posting = Posting(job_id=job_id, title=content.get("title"), content=content, content_hash=digest)
            session.add(posting)
            session.flush()
            return posting
    except IntegrityError:
        return session.scalar(select(Posting).where(Posting.job_id == job_id, Posting.content_hash == digest))


def create_task(session: Session, posting: Posting, policy: Policy,
                priority: int = ONLINE_PRIORITY) -> tuple[Task, bool]:
    cfg = config_hash()
    key = hashlib.sha256(f"{posting.id}|{policy.id}|{cfg}".encode()).hexdigest()
    task = session.scalar(select(Task).where(Task.idempotency_key == key))
    if task is not None:
        return task, False
    try:
        with session.begin_nested():
            task = Task(
                idempotency_key=key,
                posting_id=posting.id,
                policy_id=policy.id,
                config_hash=cfg,
                priority=priority,
            )
            session.add(task)
            session.flush()
            return task, True
    except IntegrityError:
        return session.scalar(select(Task).where(Task.idempotency_key == key)), False


def submit_posting(session: Session, raw: dict, policy: Policy,
                   batch_id: int | None = None) -> tuple[Task, bool]:
    posting = upsert_posting(session, raw)
    task, created = create_task(session, posting, policy, priority=ONLINE_PRIORITY)
    if batch_id is not None and session.get(BatchTask, (batch_id, task.id)) is None:
        session.add(BatchTask(batch_id=batch_id, task_id=task.id))
    return task, created


def latest_posting(session: Session, job_id: str) -> Posting | None:
    return session.scalar(select(Posting).where(Posting.job_id == job_id).order_by(Posting.id.desc()))


def enqueue_backfill(session: Session, policy: Policy) -> list[Task]:
    """Queue latest revision of every posting on the low-priority backfill queue."""
    latest_ids = select(Posting.job_id, Posting.id).order_by(Posting.job_id, Posting.id.desc())
    seen: set[str] = set()
    created_tasks: list[Task] = []
    for job_id, posting_id in session.execute(latest_ids):
        if job_id in seen:
            continue
        seen.add(job_id)
        task, created = create_task(session, session.get(Posting, posting_id), policy, priority=BACKFILL_PRIORITY)
        if created:
            created_tasks.append(task)
    return created_tasks


def dispatch_tasks(session: Session, tasks: list[Task]) -> int:
    """Best-effort push to message queue + hot task cache; outbox relay retries on failure."""
    store = get_store()
    sent = 0
    ts = now()
    enqueued_epoch = time.time()
    for task in tasks:
        if task.status != "pending":
            continue
        try:
            store.set_task_state(task.id, task_view(task))
            payload = {
                "task_id": task.id,
                "posting_id": task.posting_id,
                "job_id": task.posting.job_id,
                "policy_version": task.policy.version,
                "priority": task.priority,
                "enqueued_ts": enqueued_epoch,
            }
            q_name = label_queue_for(task.priority)
            if settings.rabbitmq_url:
                from app.celery_app import celery_app

                celery_app.send_task("alice.label_posting", args=[payload], queue=q_name)
            else:
                store.push(q_name, payload)
            task.enqueued_at = ts
            task.claimed_at = None
            sent += 1
        except Exception as exc:
            log.warning("queue dispatch failed for task %s (outbox will retry): %r", task.id, exc)
    return sent


def relay_outbox(session: Session, limit: int = 200) -> int:
    """Outbox relay + crash recovery: push un-enqueued tasks or stale worker-claimed leases."""
    ts = now()
    cutoff = ts - timedelta(seconds=settings.task_requeue_after_s)
    stmt = (
        select(Task)
        .options(joinedload(Task.posting), joinedload(Task.policy))
        .where(
            Task.status == "pending",
            or_(Task.next_run_at.is_(None), Task.next_run_at <= ts),
            or_(
                Task.enqueued_at.is_(None),
                and_(Task.claimed_at.is_not(None), Task.claimed_at <= cutoff),
            ),
        )
        .order_by(Task.priority.desc(), Task.id)
        .limit(limit)
    )
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(of=Task, skip_locked=True)
    due = list(session.scalars(stmt))
    return dispatch_tasks(session, due) if due else 0


def _parse_iso_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val)
    except ValueError:
        return None


def apply_write_batch(
    session: Session, items: list[dict]
) -> tuple[list[dict], list[tuple[str, dict]], list[dict]]:
    """Commit a batch of labeling results + TaskAttempts to PostgreSQL in ONE transaction.

    Returns (task_cache_updates, latest_decision_updates, dlq_items) for post-commit cache/DLQ updates.
    """
    task_ids = [item["task_id"] for item in items]
    rows = list(
        session.scalars(
            select(Task)
            .options(
                joinedload(Task.posting),
                joinedload(Task.policy),
                joinedload(Task.decision),
                selectinload(Task.attempt_logs),
            )
            .where(Task.id.in_(task_ids))
        )
    )
    by_id = {t.id: t for t in rows}
    active = get_active_policy(session)
    active_version = active.version if active else None

    task_updates: list[dict] = []
    decision_updates: list[tuple[str, dict]] = []
    dlq_items: list[dict] = []
    ts = now()

    for item in items:
        task = by_id.get(item["task_id"])
        if task is None or task.status == "done":
            continue
        queue_wait_ms = item.get("queue_wait_ms")
        started_dt = _parse_iso_dt(item.get("started_at"))

        if item.get("ok"):
            res = item["result"]
            if task.decision is None:
                decision = Decision(
                    task_id=task.id,
                    posting_id=task.posting_id,
                    policy_version=res["policy_version"],
                    label=res["label"],
                    policy_sections=res["policy_sections"],
                    sections_key="|" + "|".join(res["policy_sections"]) + "|",
                    evidence=res["evidence"],
                    observations=res["observations"],
                    rationale=res["rationale"],
                    confidence=res["confidence"],
                    system_generated=res["system_generated"],
                    validation_notes=res["validation_notes"],
                    model=res["model"],
                    prompt_hash=res["prompt_hash"],
                    llm_calls=res["llm_calls"],
                    input_tokens=res["input_tokens"],
                    output_tokens=res["output_tokens"],
                    latency_ms=res["latency_ms"],
                    section_checks=res.get("section_checks") or {},
                    router_signals=res.get("router_signals") or [],
                    route=res.get("route") or "auto",
                )
                session.add(decision)
                task.decision = decision
            task.attempts += 1
            task.status = "done"
            task.error = None
            task.claimed_at = None
            task.next_run_at = None
            task.finished_at = ts

            session.add(TaskAttempt(
                task_id=task.id,
                attempt=task.attempts,
                status="succeeded",
                retryable=True,
                queue_wait_ms=queue_wait_ms,
                inference_ms=res["latency_ms"],
                llm_calls=res["llm_calls"],
                repaired=res["llm_calls"] > 1,
                system_generated=res["system_generated"],
                input_tokens=res["input_tokens"],
                output_tokens=res["output_tokens"],
                started_at=started_dt,
                finished_at=ts,
            ))
            session.flush()
            session.refresh(task, ["attempt_logs"])
            task_updates.append(task_view(task, include_attempts=True))
            if active_version is None or task.decision.policy_version == active_version:
                decision_updates.append((task.posting.job_id, latest_decision_view(task)))
        else:
            task.attempts += 1
            error_code = str(item.get("error_code") or "unknown")[:32]
            retryable = bool(item.get("retryable", True))
            task.error = str(item.get("error") or "unknown error")[:1000]
            permanent = (not retryable) or (task.attempts >= settings.max_attempts)

            if permanent:
                task.status = "failed"
                task.claimed_at = None
                task.finished_at = ts
                task.next_run_at = None
                dlq_items.append({
                    "task_id": task.id,
                    "job_id": task.posting.job_id,
                    "policy_version": task.policy.version,
                    "error_code": error_code,
                    "error": task.error,
                    "attempts": task.attempts,
                    "retryable": retryable,
                    "failed_at": ts.isoformat(),
                })
                attempt_status = "failed"
            else:
                backoff_s = min(60.0, settings.retry_backoff_base_s * (2 ** (task.attempts - 1)))
                task.status = "pending"
                task.enqueued_at = None
                task.claimed_at = None
                task.next_run_at = ts + timedelta(seconds=backoff_s) if backoff_s > 0 else None
                attempt_status = "timed_out" if error_code == "timeout" else "retrying"

            session.add(TaskAttempt(
                task_id=task.id,
                attempt=task.attempts,
                status=attempt_status,
                error_code=error_code,
                error=task.error,
                retryable=retryable,
                queue_wait_ms=queue_wait_ms,
                inference_ms=item.get("inference_ms"),
                started_at=started_dt,
                finished_at=ts,
            ))
            session.flush()
            session.refresh(task, ["attempt_logs"])
            task_updates.append(task_view(task, include_attempts=True))

    return task_updates, decision_updates, dlq_items


def retry_failed_task(session: Session, task: Task) -> Task:
    """Reset a failed task back to pending so it can be re-enqueued immediately."""
    task.status = "pending"
    task.attempts = 0
    task.error = None
    task.enqueued_at = None
    task.claimed_at = None
    task.next_run_at = None
    task.finished_at = None
    session.flush()
    return task


def replay_dlq(session: Session, limit: int = 100) -> tuple[int, list[Task]]:
    """Pop up to `limit` items from q:dlq and reset their tasks for re-labeling."""
    items = get_store().pop_all(Q_DLQ, limit=limit)
    requeued: list[Task] = []
    seen: set[int] = set()
    for item in items:
        tid = item.get("task_id")
        if not tid or tid in seen:
            continue
        seen.add(tid)
        task = session.scalar(
            select(Task)
            .options(joinedload(Task.posting), joinedload(Task.policy), joinedload(Task.decision))
            .where(Task.id == tid)
        )
        if task is not None and task.status != "done":
            retry_failed_task(session, task)
            requeued.append(task)
    return len(items), requeued


def build_live_router_history(session: Session, exclude_posting_id: int | None = None) -> dict[str, set[str]]:
    """Combine precomputed dev router history with live analyst-resolved decisions."""
    base = load_history()
    stmt = (
        select(Posting.id, Posting.content, Decision.resolution)
        .join(Decision, Decision.posting_id == Posting.id)
        .where(Decision.resolution.in_(("confirmed_violating", "approved")))
    )
    if exclude_posting_id is not None:
        stmt = stmt.where(Posting.id != exclude_posting_id)
    live_rows = [
        {**(content or {}), "fraudulent": 1 if res == "confirmed_violating" else 0}
        for _pid, content, res in session.execute(stmt)
    ]
    return merge_history(base, build_history(live_rows)) if live_rows else base
