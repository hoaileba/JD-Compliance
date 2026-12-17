"""Posting ingestion, worklist search/filtering, latest decision, and bulk triage endpoints."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app import services
from app.api.helpers import active_policy, live_status
from app.config import settings
from app.database import (
    Batch,
    BulkRelabelIn,
    BulkResolveIn,
    Decision,
    Policy,
    Posting,
    PostingIn,
    Task,
    get_session,
    get_store,
    latest_decision_view,
    task_view,
)

router = APIRouter(tags=["postings"])


@router.post("/api/postings", status_code=202)
def submit_posting(body: PostingIn, session: Session = Depends(get_session)):
    task, created = services.submit_posting(session, body.model_dump(), active_policy(session))
    job_id = task.posting.job_id
    session.commit()
    if created or (task.status == "pending" and task.enqueued_at is None):
        services.dispatch_tasks(session, [task])
    return {"task_id": task.id, "job_id": job_id, "status": live_status(task)}


@router.post("/api/postings/upload", status_code=202)
async def upload_postings_file(
    request: Request,
    filename: str | None = None,
    limit: int = Query(500, ge=1, le=500),
    session: Session = Depends(get_session),
):
    """Upload postings via CSV, JSON, JSONL, DOCX, or PDF (multipart/form-data or raw body).

    Gold labels (e.g. 'fraudulent') are stripped automatically by PostingIn.
    """
    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(400, "empty request body")
    if len(raw_body) > settings.max_upload_bytes:
        raise HTTPException(413, f"upload exceeds {settings.max_upload_bytes} bytes limit")
    ct = request.headers.get("content-type", "")
    try:
        fname, file_bytes = services.extract_uploaded_file(raw_body, ct, filename)
        raw_rows = services.parse_postings_file(file_bytes, filename=fname, content_type=ct, limit=limit)
    except Exception as exc:
        raise HTTPException(400, f"could not parse file: {exc}")

    validated: list[dict] = []
    skipped = 0
    for r in raw_rows:
        try:
            cleaned = {k: (None if isinstance(v, str) and v.strip() == "" else v) for k, v in r.items()}
            validated.append(PostingIn.model_validate(cleaned).model_dump())
        except Exception:
            skipped += 1
    if not validated:
        raise HTTPException(400, "no valid postings found in file")

    policy = active_policy(session)
    batch = Batch()
    session.add(batch)
    session.flush()
    all_tasks: list[Task] = []
    to_dispatch: list[Task] = []
    for p in validated:
        task, created = services.submit_posting(session, p, policy, batch.id)
        all_tasks.append(task)
        if created or (task.status == "pending" and task.enqueued_at is None):
            to_dispatch.append(task)
    batch_id = batch.id
    task_ids = [t.id for t in all_tasks]
    session.commit()
    if to_dispatch:
        services.dispatch_tasks(session, to_dispatch)
    return {
        "batch_id": batch_id,
        "filename": fname or "upload",
        "total_imported": len(validated),
        "queued": len(to_dispatch),
        "reused": len(validated) - len(to_dispatch),
        "skipped": skipped,
        "task_ids": task_ids,
    }


@router.post("/api/postings/bulk-relabel", status_code=202)
def bulk_relabel(body: BulkRelabelIn, session: Session = Depends(get_session)):
    policy = (services.get_policy_by_version(session, body.policy_version)
              if body.policy_version else active_policy(session))
    if policy is None or policy.status != "published":
        raise HTTPException(400, "policy version must exist and be published")
    created_tasks: list[Task] = []
    reused = 0
    for jid in dict.fromkeys(body.job_ids):
        posting = services.latest_posting(session, jid)
        if posting is None:
            continue
        task, created = services.create_task(session, posting, policy)
        if created or (task.status == "pending" and task.enqueued_at is None):
            created_tasks.append(task)
        else:
            reused += 1
    version = policy.version
    session.commit()
    if created_tasks:
        services.dispatch_tasks(session, created_tasks)
    return {"policy_version": version, "queued": len(created_tasks), "reused": reused}


@router.post("/api/postings/bulk-resolve")
def bulk_resolve(body: BulkResolveIn, session: Session = Depends(get_session)):
    try:
        updated = services.resolve_postings(session, body.job_ids, body.resolution, body.note)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    session.commit()
    return {"updated": updated, "resolution": body.resolution}


@router.get("/api/postings")
def list_postings(
    state: str | None = None,  # processing | completed | stale | failed
    label: str | None = None,
    section: str | None = None,
    policy_version: str | None = None,
    status: str | None = None,
    resolution: str | None = None,  # unresolved | confirmed_violating | approved | escalated
    sort: str = "newest",  # newest | conf_desc | conf_asc | latency_desc
    q: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
    session: Session = Depends(get_session),
):
    latest = select(func.max(Task.id).label("task_id")).join(Posting).group_by(Posting.job_id)
    if policy_version:
        latest = latest.join(Policy, Task.policy_id == Policy.id).where(Policy.version == policy_version)

    active_version = services.get_active_version_cached(session)

    query = (
        select(Task)
        .join(Posting, Task.posting_id == Posting.id)
        .join(Policy, Task.policy_id == Policy.id)
        .outerjoin(Decision, Decision.task_id == Task.id)
        .where(Task.id.in_(latest.scalar_subquery()))
    )
    if state == "processing":
        query = query.where(Task.status == "pending")
    elif state == "completed":
        query = query.where(Task.status == "done")
    elif state == "failed":
        query = query.where(Task.status == "failed")
    elif state == "stale" and active_version:
        query = query.where(Task.status == "done", Policy.version != active_version)

    if label:
        query = query.where(Decision.label == label)
    if section:
        query = query.where(Decision.sections_key.like(f"%|{section}|%"))
    if status:
        query = query.where(Task.status == ("pending" if status == "running" else status))
    if resolution == "unresolved":
        query = query.where(Task.status == "done", Decision.resolution.is_(None))
    elif resolution:
        query = query.where(Decision.resolution == resolution)
    if q:
        query = query.where(or_(Posting.title.ilike(f"%{q}%"), Posting.job_id.ilike(f"%{q}%")))

    order_map = {
        "newest": (Task.id.desc(),),
        "conf_desc": (Decision.confidence.desc().nullslast(), Task.id.desc()),
        "conf_asc": (Decision.confidence.asc().nullslast(), Task.id.desc()),
        "latency_desc": (Decision.latency_ms.desc().nullslast(), Task.id.desc()),
    }
    order_by = order_map.get(sort, (Task.id.desc(),))

    base_opts = (joinedload(Task.posting), joinedload(Task.policy), joinedload(Task.decision))
    if status == "running":
        pending_rows = list(session.scalars(query.options(*base_opts).order_by(*order_by)))
        running_rows = [t for t in pending_rows if live_status(t) == "running"]
        total = len(running_rows)
        start = (page - 1) * page_size
        rows = running_rows[start:start + page_size]
    else:
        total = session.scalar(select(func.count()).select_from(query.subquery()))
        rows = list(
            session.scalars(
                query.options(*base_opts)
                .order_by(*order_by)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
    items = []
    for t in rows:
        st = "running" if status == "running" else live_status(t)
        content = t.posting.content or {}
        items.append({
            "job_id": t.posting.job_id,
            "title": t.posting.title,
            "location": content.get("location"),
            "industry": content.get("industry"),
            "task_id": t.id,
            "status": st,
            "attempts": t.attempts,
            "error": t.error,
            "policy_version": t.policy.version,
            "stale": bool(t.decision and active_version and t.policy.version != active_version),
            "label": t.decision.label if t.decision else None,
            "policy_sections": t.decision.policy_sections if t.decision else [],
            "confidence": t.decision.confidence if t.decision else None,
            "latency_ms": t.decision.latency_ms if t.decision else None,
            "system_generated": t.decision.system_generated if t.decision else False,
            "route": t.decision.route if t.decision else None,
            "router_signals": t.decision.router_signals if t.decision else [],
            "resolution": t.decision.resolution if t.decision else None,
            "resolution_note": t.decision.resolution_note if t.decision else None,
        })
    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.get("/api/postings/{job_id}/latest")
def get_latest_decision(job_id: str, session: Session = Depends(get_session)):
    """Fast marketplace lookup: Redis first, PostgreSQL fallback, flags stale policy."""
    store = get_store()
    active_version = services.get_active_version_cached(session)
    try:
        cached = store.get_latest_decision(job_id)
        if cached is not None:
            return {
                **cached,
                "active_policy": active_version,
                "stale": bool(active_version and cached["policy_version"] != active_version),
                "cache": "hit",
            }
    except Exception:
        pass

    latest_rev = services.latest_posting(session, job_id)
    if latest_rev is None:
        raise HTTPException(404, "posting not found")

    base_stmt = (
        select(Task)
        .join(Posting, Task.posting_id == Posting.id)
        .join(Policy, Task.policy_id == Policy.id)
        .join(Decision, Decision.task_id == Task.id)
        .options(joinedload(Task.posting), joinedload(Task.policy), joinedload(Task.decision))
    )
    task = None
    if active_version:
        task = session.scalar(
            base_stmt
            .where(Task.posting_id == latest_rev.id, Policy.version == active_version)
            .order_by(Task.id.desc())
            .limit(1)
        )
    if task is None:
        task = session.scalar(
            base_stmt
            .where(Posting.job_id == job_id)
            .order_by(Task.id.desc())
            .limit(1)
        )
    if task is None:
        return {"job_id": job_id, "status": "pending", "decision": None,
                "active_policy": active_version, "cache": "miss"}

    payload = latest_decision_view(task)
    try:
        store.set_latest_decision(job_id, payload)
    except Exception:
        pass
    return {
        **payload,
        "active_policy": active_version,
        "stale": bool(active_version and payload["policy_version"] != active_version),
        "cache": "miss",
    }


@router.get("/api/postings/{job_id}")
def get_posting(job_id: str, session: Session = Depends(get_session)):
    revisions = list(session.scalars(select(Posting).where(Posting.job_id == job_id).order_by(Posting.id)))
    if not revisions:
        raise HTTPException(404, "posting not found")
    ids = [p.id for p in revisions]
    history = list(
        session.scalars(
            select(Task)
            .options(
                joinedload(Task.posting),
                joinedload(Task.policy),
                joinedload(Task.decision),
                selectinload(Task.attempt_logs),
            )
            .where(Task.posting_id.in_(ids))
            .order_by(Task.id.desc())
        )
    )
    hist_views = []
    for t in history:
        v = task_view(t, include_attempts=True)
        v["status"] = live_status(t)
        hist_views.append(v)
    return {
        "job_id": job_id,
        "revisions": [{"posting_id": p.id, "content": p.content, "created_at": p.created_at.isoformat()}
                      for p in revisions],
        "history": hist_views,
    }


@router.post("/api/postings/{job_id}/relabel", status_code=202)
def relabel_posting(job_id: str, policy_version: str | None = None, session: Session = Depends(get_session)):
    posting = services.latest_posting(session, job_id)
    if posting is None:
        raise HTTPException(404, "posting not found")
    policy = services.get_policy_by_version(session, policy_version) if policy_version else active_policy(session)
    if policy is None or policy.status != "published":
        raise HTTPException(400, "policy version must exist and be published")
    task, created = services.create_task(session, posting, policy)
    version = policy.version
    session.commit()
    if created or (task.status == "pending" and task.enqueued_at is None):
        services.dispatch_tasks(session, [task])
    return {"task_id": task.id, "status": live_status(task), "policy_version": version}
