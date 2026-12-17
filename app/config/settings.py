"""Single source of truth for all runtime configuration, queue names, priorities and field lists."""
import os
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent

# --- Queue names & priorities (online always popped before backfill) ---
Q_LABEL_ONLINE = "q:label:online"
Q_LABEL_BACKFILL = "q:label:backfill"
Q_WRITE_ONLINE = "q:write:online"
Q_WRITE_BACKFILL = "q:write:backfill"
Q_DLQ = "q:dlq"

LABEL_QUEUES = [Q_LABEL_ONLINE, Q_LABEL_BACKFILL]
WRITE_QUEUES = [Q_WRITE_ONLINE, Q_WRITE_BACKFILL]

ONLINE_PRIORITY = 10
BACKFILL_PRIORITY = 0


def label_queue_for(priority: int) -> str:
    return Q_LABEL_ONLINE if priority >= ONLINE_PRIORITY else Q_LABEL_BACKFILL


def write_queue_for(priority: int) -> str:
    return Q_WRITE_ONLINE if priority >= ONLINE_PRIORITY else Q_WRITE_BACKFILL


# --- Posting fields (gold label is strictly excluded) ---
TEXT_FIELDS = ["title", "company_profile", "description", "requirements", "benefits"]
META_FIELDS = [
    "location", "department", "salary_range", "employment_type", "required_experience",
    "required_education", "industry", "function", "telecommuting", "has_company_logo", "has_questions",
]
ALL_FIELDS = TEXT_FIELDS + META_FIELDS
FLAG_FIELDS = {"telecommuting", "has_company_logo", "has_questions"}
FORBIDDEN_FIELDS = {"fraudulent"}


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _load_dotenv(path: Path) -> None:
    """Populate os.environ from .env without overriding explicit env vars or test fixtures."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


_load_dotenv(ROOT_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    database_url: str = _env("DATABASE_URL", f"sqlite:///{ROOT_DIR / 'alice.db'}")
    # Empty RABBITMQ_URL / REDIS_URL -> in-memory queue/cache (for fast tests). Set in docker-compose.yml.
    rabbitmq_url: str = _env("RABBITMQ_URL", "")
    redis_url: str = _env("REDIS_URL", "")

    # LLM provider: "openai" = any OpenAI-compatible /chat/completions endpoint; "mock" = offline stub.
    llm_provider: str = _env("LLM_PROVIDER", "mock")
    llm_base_url: str = _env("LLM_BASE_URL", "https://api.openai.com/v1")
    llm_api_key: str = _env("LLM_API_KEY", "")
    llm_model: str = _env("LLM_MODEL", "gpt-4o-mini")
    llm_temperature: float = float(_env("LLM_TEMPERATURE", "0"))
    llm_max_tokens: int = int(_env("LLM_MAX_TOKENS", "1500"))
    llm_json_mode: bool = _env("LLM_JSON_MODE", "true").lower() == "true"
    default_policy_version: str = _env("DEFAULT_POLICY_VERSION", "v1")
    router_history_path: str = _env("ROUTER_HISTORY_PATH", str(ROOT_DIR / "data" / "router_history_dev.json"))

    # 3-layer timeout (prevents a slow call from clogging workers):
    #   1. Per-HTTP connect/read timeouts (5s / 20s)
    #   2. Hard per-task deadline across retries + repair (35s, fits 60s SLO budget)
    #   3. Outbox stale lease requeue (90s > task_deadline_s, recovers crashed workers)
    llm_connect_timeout_s: float = float(_env("LLM_CONNECT_TIMEOUT_S", "5"))
    llm_read_timeout_s: float = float(_env("LLM_READ_TIMEOUT_S", _env("LLM_TIMEOUT_S", "20")))
    task_deadline_s: float = float(_env("TASK_DEADLINE_S", "35"))
    task_requeue_after_s: int = int(_env("TASK_REQUEUE_AFTER_S", "90"))

    # USD per 1M tokens, used for cost reporting.
    price_input_per_m: float = float(_env("LLM_PRICE_INPUT_PER_M", "0"))
    price_output_per_m: float = float(_env("LLM_PRICE_OUTPUT_PER_M", "0"))

    # Labeler worker + outbox relay
    worker_threads: int = int(_env("WORKER_THREADS", "4"))
    worker_poll_s: float = float(_env("WORKER_POLL_S", "1"))
    outbox_poll_s: float = float(_env("OUTBOX_POLL_S", "2"))
    retry_backoff_base_s: float = float(_env("RETRY_BACKOFF_BASE_S", "2"))
    max_attempts: int = int(_env("MAX_ATTEMPTS", "3"))

    # Batch DB writer
    writer_batch_size: int = int(_env("WRITER_BATCH_SIZE", "50"))
    writer_flush_ms: int = int(_env("WRITER_FLUSH_MS", "200"))

    # Redis cache TTLs (seconds)
    redis_task_ttl_s: int = int(_env("REDIS_TASK_TTL_S", "3600"))
    redis_decision_ttl_s: int = int(_env("REDIS_DECISION_TTL_S", "86400"))

    # Structured local JSONL logs (mounted volume in Docker -> ready for a read-only monitor service)
    log_dir: str = _env("LOG_DIR", str(ROOT_DIR / "logs"))
    save_llm_traces: bool = _env("SAVE_LLM_TRACES", "true").lower() == "true"

    # Bounds & API
    max_field_chars: int = int(_env("MAX_FIELD_CHARS", "4000"))
    max_batch_size: int = int(_env("MAX_BATCH_SIZE", "500"))
    max_upload_bytes: int = int(_env("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))
    cors_origins: str = _env("CORS_ORIGINS", "*")


settings = Settings()
