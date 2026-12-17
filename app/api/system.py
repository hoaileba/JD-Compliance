"""System, health, dashboard stats, and Dead-Letter Queue endpoints."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import services
from app.config import Q_DLQ, settings
from app.database import get_session, get_store, session_scope

router = APIRouter(tags=["system"])


@router.get("/health")
def health():
    with session_scope() as session:
        session.execute(text("SELECT 1"))
    store = get_store()
    checks = store.health_checks()
    return {"status": "ok" if all(checks.values()) else "degraded", "store": store.kind, **checks}


@router.get("/api/stats")
def stats(session: Session = Depends(get_session)):
    store = get_store()
    try:
        queues = store.queue_depths()
    except Exception:
        queues = {}
    dash = services.dashboard_stats(session)
    return {
        "tasks": services.task_status_counts(session),
        "dashboard": dash,
        "queues": queues,
        "store": store.kind,
        "active_policy": services.get_active_version_cached(session),
        "provider": settings.llm_provider,
        "model": settings.llm_model if settings.llm_provider != "mock" else "mock",
    }


@router.get("/api/dlq")
def list_dlq(limit: int = Query(50, ge=1, le=200)):
    """Inspect failed/poison tasks currently waiting in the Dead-Letter Queue (q:dlq)."""
    store = get_store()
    depths = store.queue_depths()
    return {"depth": depths.get(Q_DLQ, 0), "items": store.peek_queue(Q_DLQ, limit=limit)}


@router.post("/api/dlq/replay", status_code=202)
def replay_dlq(limit: int = Query(100, ge=1, le=500), session: Session = Depends(get_session)):
    """Re-enqueue tasks from q:dlq back into the labeling pipeline."""
    popped, tasks = services.replay_dlq(session, limit=limit)
    session.commit()
    if tasks:
        services.dispatch_tasks(session, tasks)
    return {"popped": popped, "requeued": len(tasks)}
