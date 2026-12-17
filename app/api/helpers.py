"""Shared FastAPI route helpers."""
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import services
from app.database import Policy, Task, get_store


def active_policy(session: Session) -> Policy:
    policy = services.get_active_policy(session)
    if policy is None:
        raise HTTPException(500, "no active policy")
    return policy


def get_policy_or_404(session: Session, version: str) -> Policy:
    policy = services.get_policy_by_version(session, version)
    if policy is None:
        raise HTTPException(404, "policy version not found")
    return policy


def live_status(task: Task) -> str:
    if task.status != "pending":
        return task.status
    try:
        hot = get_store().get_task_state(task.id)
        if hot and hot.get("status") == "running":
            return "running"
    except Exception:
        pass
    return task.status
