"""Database (PostgreSQL/SQLite) engine/session factory and unified store accessor."""
from contextlib import contextmanager

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings
from app.database.cache import BaseStore, HybridStore, MemoryStore, RedisStore
from app.database.rabbitmq import ALL_QUEUES, RabbitMQBroker


# ---------- SQLAlchemy (PostgreSQL / SQLite) ----------

class Base(DeclarativeBase):
    pass


def make_engine(url: str):
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url, pool_pre_ping=True)


engine = make_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    from app.database import schema  # noqa: F401  (register tables)

    Base.metadata.create_all(engine)
    insp = inspect(engine)
    is_pg = engine.dialect.name == "postgresql"
    task_cols = {c["name"] for c in insp.get_columns("tasks")}
    if "claimed_at" not in task_cols:
        col_type = "TIMESTAMPTZ" if is_pg else "DATETIME"
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE tasks ADD COLUMN claimed_at {col_type}"))

    dec_cols = {c["name"] for c in insp.get_columns("decisions")}
    dec_adds = [
        ("section_checks", "JSON DEFAULT '{}'" if is_pg else "JSON DEFAULT '{}'"),
        ("router_signals", "JSON DEFAULT '[]'" if is_pg else "JSON DEFAULT '[]'"),
        ("route", "VARCHAR(16) DEFAULT 'auto'"),
    ]
    missing = [(name, ddl) for name, ddl in dec_adds if name not in dec_cols]
    if missing:
        with engine.begin() as conn:
            for name, ddl in missing:
                conn.execute(text(f"ALTER TABLE decisions ADD COLUMN {name} {ddl}"))


@contextmanager
def session_scope():
    """Open a DB session, commit on success, roll back on error."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session():
    """FastAPI dependency: one DB session per request."""
    with session_scope() as session:
        yield session


# ---------- Unified store factory (RabbitMQ + Redis / Memory) ----------

_store: BaseStore | None = None


def _build_default_store() -> BaseStore:
    if settings.rabbitmq_url:
        return HybridStore(settings.rabbitmq_url, settings.redis_url)
    if settings.redis_url:
        return RedisStore(settings.redis_url)
    return MemoryStore()


def get_store() -> BaseStore:
    global _store
    if _store is None:
        _store = _build_default_store()
    return _store


def reset_store(store: BaseStore | None = None) -> BaseStore:
    global _store
    _store = store or _build_default_store()
    return _store


__all__ = [
    "ALL_QUEUES",
    "Base",
    "BaseStore",
    "HybridStore",
    "MemoryStore",
    "RabbitMQBroker",
    "RedisStore",
    "SessionLocal",
    "engine",
    "get_session",
    "get_store",
    "init_db",
    "make_engine",
    "reset_store",
    "session_scope",
]
