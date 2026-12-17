"""Database ORM tables, Pydantic request schemas, and JSON view serializers."""
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.connector import Base


def now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- SQLAlchemy ORM tables ----------

class Posting(Base):
    __tablename__ = "postings"
    __table_args__ = (UniqueConstraint("job_id", "content_hash"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str | None] = mapped_column(Text)
    content: Mapped[dict] = mapped_column(JSON)
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Policy(Base):
    __tablename__ = "policies"

    id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[str] = mapped_column(String(32), unique=True)
    body: Mapped[dict] = mapped_column(JSON)
    body_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | published
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Batch(Base):
    __tablename__ = "batches"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class BatchTask(Base):
    __tablename__ = "batch_tasks"

    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), primary_key=True)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    posting_id: Mapped[int] = mapped_column(ForeignKey("postings.id"), index=True)
    policy_id: Mapped[int] = mapped_column(ForeignKey("policies.id"))
    config_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending|done|failed
    priority: Mapped[int] = mapped_column(Integer, default=10)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    enqueued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    posting: Mapped[Posting] = relationship()
    policy: Mapped[Policy] = relationship()
    decision: Mapped["Decision | None"] = relationship(back_populates="task", uselist=False)
    attempt_logs: Mapped[list["TaskAttempt"]] = relationship(
        back_populates="task", order_by="TaskAttempt.attempt"
    )


class TaskAttempt(Base):
    """Append-only execution log per attempt (for debugging, metrics & prompt improvement)."""

    __tablename__ = "task_attempts"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))  # succeeded | retrying | timed_out | failed
    error_code: Mapped[str | None] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(Text)
    retryable: Mapped[bool] = mapped_column(Boolean, default=True)
    queue_wait_ms: Mapped[int | None] = mapped_column(Integer)
    inference_ms: Mapped[int | None] = mapped_column(Integer)
    llm_calls: Mapped[int] = mapped_column(Integer, default=0)
    repaired: Mapped[bool] = mapped_column(Boolean, default=False)
    system_generated: Mapped[bool] = mapped_column(Boolean, default=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    task: Mapped[Task] = relationship(back_populates="attempt_logs")


class Decision(Base):
    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), unique=True)
    posting_id: Mapped[int] = mapped_column(ForeignKey("postings.id"), index=True)
    policy_version: Mapped[str] = mapped_column(String(32))
    label: Mapped[str] = mapped_column(String(16), index=True)
    policy_sections: Mapped[list] = mapped_column(JSON)
    sections_key: Mapped[str] = mapped_column(String(256), default="")
    evidence: Mapped[list] = mapped_column(JSON)
    observations: Mapped[list] = mapped_column(JSON)
    rationale: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    system_generated: Mapped[bool] = mapped_column(Boolean, default=False)
    validation_notes: Mapped[list] = mapped_column(JSON, default=list)
    model: Mapped[str] = mapped_column(String(128))
    prompt_hash: Mapped[str] = mapped_column(String(64))
    llm_calls: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer)
    section_checks: Mapped[dict] = mapped_column(JSON, default=dict)
    router_signals: Mapped[list] = mapped_column(JSON, default=list)
    route: Mapped[str] = mapped_column(String(16), default="auto")
    # Analyst resolution / disposition (human decision, separate from AI recommendation)
    resolution: Mapped[str | None] = mapped_column(String(32), index=True)  # confirmed_violating|approved|escalated
    resolution_note: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    task: Mapped[Task] = relationship(back_populates="decision")


# ---------- Pydantic request schemas ----------

class PostingIn(BaseModel):
    """Job posting input. Unknown fields (including 'fraudulent') are silently dropped."""

    model_config = ConfigDict(extra="ignore")

    job_id: str | None = None
    title: str | None = None
    company_profile: str | None = None
    description: str | None = None
    requirements: str | None = None
    benefits: str | None = None
    location: str | None = None
    department: str | None = None
    salary_range: str | None = None
    employment_type: str | None = None
    required_experience: str | None = None
    required_education: str | None = None
    industry: str | None = None
    function: str | None = None
    telecommuting: int | None = None
    has_company_logo: int | None = None
    has_questions: int | None = None


class BatchIn(BaseModel):
    postings: list[PostingIn] = Field(min_length=1)


class PolicySection(BaseModel):
    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    text: str = Field(min_length=1)
    # Label this section produces when it is met with a verbatim quote (used by the code aggregator).
    on_match: Literal["VIOLATING", "NEEDS_REVIEW"] = "VIOLATING"


class PolicyBody(BaseModel):
    title: str
    decision_rule: str = Field(min_length=1)
    sections: list[PolicySection] = Field(min_length=1)
    edge_cases: list[str] = []


class PolicyCreate(BaseModel):
    version: str = Field(min_length=1, max_length=32)
    body: PolicyBody


class PolicyUpdate(BaseModel):
    body: PolicyBody


class BulkRelabelIn(BaseModel):
    job_ids: list[str] = Field(min_length=1)
    policy_version: str | None = None


class BulkResolveIn(BaseModel):
    job_ids: list[str] = Field(min_length=1)
    resolution: str | None = None  # confirmed_violating | approved | escalated | None (clear)
    note: str | None = None


# ---------- JSON serializers (shared by HTTP routes & Redis cache) ----------

def decision_view(d: Decision | None) -> dict | None:
    if d is None:
        return None
    return {
        "label": d.label,
        "policy_sections": d.policy_sections,
        "evidence": d.evidence,
        "observations": d.observations,
        "rationale": d.rationale,
        "confidence": d.confidence,
        "policy_version": d.policy_version,
        "system_generated": d.system_generated,
        "validation_notes": d.validation_notes,
        "model": d.model,
        "prompt_hash": d.prompt_hash,
        "llm_calls": d.llm_calls,
        "input_tokens": d.input_tokens,
        "output_tokens": d.output_tokens,
        "latency_ms": d.latency_ms,
        "section_checks": d.section_checks or {},
        "router_signals": d.router_signals or [],
        "route": d.route or "auto",
        "resolution": d.resolution,
        "resolution_note": d.resolution_note,
        "resolved_at": d.resolved_at.isoformat() if d.resolved_at else None,
        "created_at": d.created_at.isoformat(),
    }


def attempt_view(a: TaskAttempt) -> dict:
    return {
        "attempt": a.attempt,
        "status": a.status,
        "error_code": a.error_code,
        "error": a.error,
        "retryable": a.retryable,
        "queue_wait_ms": a.queue_wait_ms,
        "inference_ms": a.inference_ms,
        "llm_calls": a.llm_calls,
        "repaired": a.repaired,
        "system_generated": a.system_generated,
        "input_tokens": a.input_tokens,
        "output_tokens": a.output_tokens,
        "started_at": a.started_at.isoformat() if a.started_at else None,
        "finished_at": a.finished_at.isoformat() if a.finished_at else None,
    }


def task_view(t: Task, include_attempts: bool = False) -> dict:
    out = {
        "task_id": t.id,
        "job_id": t.posting.job_id,
        "posting_id": t.posting_id,
        "policy_version": t.policy.version,
        "status": t.status,
        "priority": t.priority,
        "attempts": t.attempts,
        "error": t.error,
        "created_at": t.created_at.isoformat(),
        "finished_at": t.finished_at.isoformat() if t.finished_at else None,
        "decision": decision_view(t.decision),
    }
    if include_attempts:
        out["attempt_logs"] = [attempt_view(a) for a in t.attempt_logs]
    return out


def latest_decision_view(t: Task) -> dict:
    d = t.decision
    return {
        "job_id": t.posting.job_id,
        "task_id": t.id,
        "posting_id": t.posting_id,
        "policy_version": d.policy_version,
        "label": d.label,
        "policy_sections": d.policy_sections,
        "evidence": d.evidence,
        "observations": d.observations,
        "rationale": d.rationale,
        "confidence": d.confidence,
        "section_checks": d.section_checks or {},
        "router_signals": d.router_signals or [],
        "route": d.route or "auto",
        "system_generated": d.system_generated,
        "decided_at": d.created_at.isoformat(),
    }


def policy_view(p: Policy) -> dict:
    return {
        "version": p.version,
        "status": p.status,
        "is_active": p.is_active,
        "body": p.body,
        "body_hash": p.body_hash[:16],
        "created_at": p.created_at.isoformat(),
        "published_at": p.published_at.isoformat() if p.published_at else None,
    }
