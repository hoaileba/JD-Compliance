"""Policy draft, document import, publishing, activation, and backfill endpoints."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app import services
from app.api.helpers import get_policy_or_404
from app.config import settings
from app.database import PolicyBody, PolicyCreate, PolicyUpdate, get_session, get_store, policy_view
from app.labeler import extract_policy_structure

router = APIRouter(tags=["policies"])


@router.get("/api/policies")
def list_policies(session: Session = Depends(get_session)):
    return [policy_view(p) for p in services.list_policies(session)]


@router.post("/api/policies", status_code=201)
def create_policy(body: PolicyCreate, session: Session = Depends(get_session)):
    try:
        policy = services.create_draft(session, body.version, body.body)
    except services.PolicyError as exc:
        raise HTTPException(409, str(exc))
    session.commit()
    return policy_view(policy)


@router.post("/api/policies/import", status_code=201)
async def import_policy_document(
    request: Request,
    version: str = Query(..., min_length=1, max_length=32),
    filename: str | None = None,
    session: Session = Depends(get_session),
):
    """Import a policy draft from .docx, .pdf, .txt, or .md (never auto-publishes)."""
    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(400, "empty request body")
    if len(raw_body) > settings.max_upload_bytes:
        raise HTTPException(413, f"upload exceeds {settings.max_upload_bytes} bytes limit")
    ct = request.headers.get("content-type", "")
    try:
        fname, file_bytes = services.extract_uploaded_file(raw_body, ct, filename)
        doc_text = services.extract_document_text(file_bytes, filename=fname, content_type=ct)
        parsed_dict, parser_used = extract_policy_structure(doc_text, default_title=fname or f"Policy {version}")
        body = PolicyBody.model_validate(parsed_dict)
    except Exception as exc:
        raise HTTPException(400, f"could not import policy document: {exc}")

    try:
        policy = services.create_draft(session, version.strip(), body)
    except services.PolicyError as exc:
        raise HTTPException(409, str(exc))
    session.commit()
    return {"policy": policy_view(policy), "parser": parser_used, "filename": fname or "upload"}


@router.get("/api/policies/{version}")
def get_policy(version: str, session: Session = Depends(get_session)):
    return policy_view(get_policy_or_404(session, version))


@router.patch("/api/policies/{version}")
def update_policy(version: str, body: PolicyUpdate, session: Session = Depends(get_session)):
    try:
        policy = services.update_draft(session, get_policy_or_404(session, version), body.body)
    except services.PolicyError as exc:
        raise HTTPException(409, str(exc))
    session.commit()
    return policy_view(policy)


@router.post("/api/policies/{version}/publish")
def publish_policy(version: str, session: Session = Depends(get_session)):
    try:
        policy = services.publish_policy(session, get_policy_or_404(session, version))
    except services.PolicyError as exc:
        raise HTTPException(409, str(exc))
    session.commit()
    services.cache_active_policy(policy)
    return policy_view(policy)


@router.post("/api/policies/{version}/activate")
def activate_policy(version: str, session: Session = Depends(get_session)):
    try:
        policy = services.activate_policy(session, get_policy_or_404(session, version))
    except services.PolicyError as exc:
        raise HTTPException(409, str(exc))
    session.commit()
    services.cache_active_policy(policy)
    try:
        get_store().delete_prefix("decision:latest:")
    except Exception:
        pass
    return policy_view(policy)


@router.post("/api/policies/{version}/relabel", status_code=202)
def backfill_policy(version: str, session: Session = Depends(get_session)):
    policy = get_policy_or_404(session, version)
    if policy.status != "published":
        raise HTTPException(400, "only published versions can be used for labeling")
    created = services.enqueue_backfill(session, policy)
    session.commit()
    services.dispatch_tasks(session, created)
    return {"policy_version": version, "queued": len(created)}
