"""Policy lifecycle: draft -> published (immutable), rollback activation, and Redis caching."""
import hashlib
import json
import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import ROOT_DIR, settings
from app.database import Policy, PolicyBody, get_store, now

log = logging.getLogger("services.policies")


class PolicyError(Exception):
    pass


def _body_hash(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _full_body(version: str, body: PolicyBody) -> dict:
    data = body.model_dump()
    ids = [s["id"] for s in data["sections"]]
    if len(ids) != len(set(ids)):
        raise PolicyError("section ids must be unique")
    return {"version": version, **data}


def cache_active_policy(policy: Policy) -> None:
    try:
        get_store().set_active_policy(dict(policy.body))
    except Exception as exc:
        log.warning("could not cache active policy in Redis: %r", exc)


def get_active_policy(session: Session) -> Policy | None:
    return session.scalar(select(Policy).where(Policy.is_active.is_(True)))


def get_active_version_cached(session: Session) -> str | None:
    try:
        cached = get_store().get_active_policy()
        if cached and cached.get("version"):
            return cached["version"]
    except Exception:
        pass
    active = get_active_policy(session)
    if active:
        cache_active_policy(active)
        return active.version
    return None


def get_policy_body_cached(session: Session, version: str) -> dict | None:
    try:
        cached = get_store().get_policy(version)
        if cached:
            return cached
    except Exception:
        pass
    policy = get_policy_by_version(session, version)
    if policy is None:
        return None
    body = dict(policy.body)
    if policy.status == "published":
        try:
            get_store().set_policy(version, body)
        except Exception:
            pass
    return body


def get_policy_by_version(session: Session, version: str) -> Policy | None:
    return session.scalar(select(Policy).where(Policy.version == version))


def list_policies(session: Session) -> list[Policy]:
    return list(session.scalars(select(Policy).order_by(Policy.id)))


def create_draft(session: Session, version: str, body: PolicyBody) -> Policy:
    if get_policy_by_version(session, version):
        raise PolicyError(f"version {version!r} already exists")
    data = _full_body(version, body)
    policy = Policy(version=version, body=data, body_hash=_body_hash(data), status="draft")
    session.add(policy)
    session.flush()
    return policy


def update_draft(session: Session, policy: Policy, body: PolicyBody) -> Policy:
    if policy.status != "draft":
        raise PolicyError("published policies are immutable; create a new draft version instead")
    policy.body = _full_body(policy.version, body)
    policy.body_hash = _body_hash(policy.body)
    return policy


def publish_policy(session: Session, policy: Policy) -> Policy:
    if policy.status != "draft":
        raise PolicyError("only drafts can be published")
    current = get_active_policy(session)
    if current:
        current.is_active = False
    policy.status = "published"
    policy.published_at = now()
    policy.is_active = True
    session.flush()
    return policy


def activate_policy(session: Session, policy: Policy) -> Policy:
    """Rollback: reactivate an existing published immutable version without erasing history."""
    if policy.status != "published":
        raise PolicyError("only published versions can be activated")
    current = get_active_policy(session)
    if current and current.id != policy.id:
        current.is_active = False
    policy.is_active = True
    session.flush()
    return policy


def _seed_file(session: Session, filename: str) -> Policy | None:
    path = ROOT_DIR / "policies" / filename
    if not path.exists():
        return None
    raw = json.loads(path.read_text())
    version = raw.pop("version")
    existing = get_policy_by_version(session, version)
    if existing is not None:
        return existing
    try:
        with session.begin_nested():
            policy = create_draft(session, version, PolicyBody.model_validate(raw))
            publish_policy(session, policy)
        return policy
    except IntegrityError:
        return get_policy_by_version(session, version)


def seed_v1(session: Session) -> None:
    """Ensure baseline v1 exists, and seed/activate DEFAULT_POLICY_VERSION (e.g. v2-s5) on boot."""
    first_boot = not list_policies(session)
    _seed_file(session, "v1.json")
    if settings.default_policy_version != "v1":
        target_path = ROOT_DIR / "policies" / f"{settings.default_policy_version}.json"
        if target_path.exists() and get_policy_by_version(session, settings.default_policy_version) is None:
            _seed_file(session, f"{settings.default_policy_version}.json")
    elif first_boot:
        pass
    active = get_active_policy(session)
    if active:
        cache_active_policy(active)
