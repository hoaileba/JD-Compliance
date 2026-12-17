"""Admin triage resolutions & aggregated dashboard KPIs."""
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.database import Decision, Posting, Task, TaskAttempt, get_store, now, task_view
from app.services.policies import get_active_version_cached

VALID_RESOLUTIONS = {None, "confirmed_violating", "approved", "escalated"}


def resolve_postings(session: Session, job_ids: list[str], resolution: str | None, note: str | None = None) -> int:
    """Record analyst resolution on the latest completed decision of each job_id."""
    if resolution not in VALID_RESOLUTIONS:
        raise ValueError(f"invalid resolution {resolution!r}")
    updated = 0
    ts = now() if resolution is not None else None
    clean_note = (note or "").strip() or None
    for jid in dict.fromkeys(job_ids):
        task = session.scalar(
            select(Task)
            .join(Posting, Task.posting_id == Posting.id)
            .join(Decision, Decision.task_id == Task.id)
            .options(joinedload(Task.decision), joinedload(Task.posting), joinedload(Task.policy))
            .where(Posting.job_id == jid)
            .order_by(Task.id.desc())
            .limit(1)
        )
        if task is None or task.decision is None:
            continue
        task.decision.resolution = resolution
        task.decision.resolution_note = clean_note if resolution is not None else None
        task.decision.resolved_at = ts
        updated += 1
        try:
            get_store().set_task_state(task.id, task_view(task))
        except Exception:
            pass
    return updated


def task_status_counts(session: Session) -> dict[str, int]:
    return dict(session.execute(select(Task.status, func.count()).group_by(Task.status)).all())


def dashboard_stats(session: Session) -> dict:
    """Aggregate KPI counts across the latest task per posting (for Admin Worklist)."""
    latest_sq = (
        select(func.max(Task.id).label("task_id"))
        .join(Posting, Task.posting_id == Posting.id)
        .group_by(Posting.job_id)
        .scalar_subquery()
    )
    rows = list(
        session.scalars(
            select(Task)
            .options(joinedload(Task.policy), joinedload(Task.decision))
            .where(Task.id.in_(latest_sq))
        )
    )
    active_version = get_active_version_cached(session)
    store = get_store()

    by_status = {"pending": 0, "running": 0, "done": 0, "failed": 0}
    by_label = {"VIOLATING": 0, "NEEDS_REVIEW": 0, "ALLOWED": 0}
    by_resolution = {"unresolved": 0, "confirmed_violating": 0, "approved": 0, "escalated": 0}
    policy_coverage: dict[str, int] = {}
    stale = 0
    repaired_count = fallback_count = 0
    latencies: list[int] = []
    tokens_in = tokens_out = 0

    for t in rows:
        st = t.status
        if st == "pending":
            try:
                hot = store.get_task_state(t.id)
                if hot and hot.get("status") == "running":
                    st = "running"
            except Exception:
                pass
        by_status[st] = by_status.get(st, 0) + 1
        pv = t.policy.version
        if t.decision is not None:
            policy_coverage[pv] = policy_coverage.get(pv, 0) + 1
            lbl = t.decision.label
            if lbl in by_label:
                by_label[lbl] += 1
            if active_version and pv != active_version:
                stale += 1
            res = t.decision.resolution or "unresolved"
            by_resolution[res] = by_resolution.get(res, 0) + 1
            if t.decision.llm_calls > 1:
                repaired_count += 1
            if t.decision.system_generated:
                fallback_count += 1
            latencies.append(t.decision.latency_ms)
            tokens_in += t.decision.input_tokens
            tokens_out += t.decision.output_tokens

    avg_q_wait = session.scalar(
        select(func.avg(TaskAttempt.queue_wait_ms)).where(TaskAttempt.queue_wait_ms.is_not(None))
    )

    return {
        "postings_total": len(rows),
        "by_status": by_status,
        "processing": by_status["pending"] + by_status["running"],
        "by_label": by_label,
        "stale": stale,
        "by_resolution": by_resolution,
        "policy_coverage": policy_coverage,
        "repaired_count": repaired_count,
        "fallback_count": fallback_count,
        "avg_queue_wait_ms": round(float(avg_q_wait)) if avg_q_wait is not None else 0,
        "avg_latency_ms": round(sum(latencies) / len(latencies)) if latencies else 0,
        "total_tokens": tokens_in + tokens_out,
    }
