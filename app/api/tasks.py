"""Batch submission, task inspection, and retry endpoints."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app import services
from app.api.helpers import active_policy, live_status
from app.config import settings
from app.database import Batch, BatchIn, BatchTask, Task, get_session, get_store, task_view

router = APIRouter(tags=["tasks"])


@router.post("/api/batches", status_code=202)
def submit_batch(body: BatchIn, session: Session = Depends(get_session)):
    if len(body.postings) > settings.max_batch_size:
        raise HTTPException(413, f"max {settings.max_batch_size} postings per batch")
    policy = active_policy(session)
    batch = Batch()
    session.add(batch)
    session.flush()
    all_tasks: list[Task] = []
    to_dispatch: list[Task] = []
    for p in body.postings:
        task, created = services.submit_posting(session, p.model_dump(), policy, batch.id)
        all_tasks.append(task)
        if created or (task.status == "pending" and task.enqueued_at is None):
            to_dispatch.append(task)
    batch_id = batch.id
    task_ids = [t.id for t in all_tasks]
    session.commit()
    if to_dispatch:
        services.dispatch_tasks(session, to_dispatch)
    return {"batch_id": batch_id, "task_ids": task_ids}


@router.get("/api/batches/{batch_id}")
def get_batch(batch_id: int, session: Session = Depends(get_session)):
    rows = list(
        session.scalars(
            select(Task)
            .join(BatchTask, BatchTask.task_id == Task.id)
            .options(joinedload(Task.posting))
            .where(BatchTask.batch_id == batch_id)
            .order_by(Task.id)
        )
    )
    if not rows and session.get(Batch, batch_id) is None:
        raise HTTPException(404, "batch not found")
    counts: dict[str, int] = {}
    items = []
    for t in rows:
        st = live_status(t)
        counts[st] = counts.get(st, 0) + 1
        items.append({"task_id": t.id, "job_id": t.posting.job_id, "status": st, "error": t.error})
    return {"batch_id": batch_id, "total": len(rows), "counts": counts, "tasks": items}


@router.get("/api/tasks/{task_id}")
def get_task(task_id: int, session: Session = Depends(get_session)):
    """Read hot task status from Redis first; fall back to PostgreSQL on cache miss."""
    store = get_store()
    try:
        cached = store.get_task_state(task_id)
        if cached is not None and "job_id" in cached and "attempt_logs" in cached:
            return cached
    except Exception:
        pass

    task = session.scalar(
        select(Task)
        .options(
            joinedload(Task.posting),
            joinedload(Task.policy),
            joinedload(Task.decision),
            selectinload(Task.attempt_logs),
        )
        .where(Task.id == task_id)
    )
    if task is None:
        raise HTTPException(404, "task not found")
    view = task_view(task, include_attempts=True)
    view["status"] = live_status(task)
    try:
        store.set_task_state(task_id, view)
    except Exception:
        pass
    return view


@router.post("/api/tasks/{task_id}/retry", status_code=202)
def retry_task(task_id: int, session: Session = Depends(get_session)):
    task = session.scalar(
        select(Task)
        .options(joinedload(Task.posting), joinedload(Task.policy), joinedload(Task.decision))
        .where(Task.id == task_id)
    )
    if task is None:
        raise HTTPException(404, "task not found")
    if task.status == "done":
        return {"task_id": task.id, "status": "done"}
    services.retry_failed_task(session, task)
    session.commit()
    services.dispatch_tasks(session, [task])
    return {"task_id": task.id, "status": live_status(task)}
