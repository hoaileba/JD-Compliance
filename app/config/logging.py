"""Simple structured JSONL logging (stdout + rotating local files for monitoring & debugging).

Never logs secrets or raw posting PII. Production log shippers (Fluent Bit / CloudWatch) read stdout;
a local monitor service can mount ./logs read-only and tail *.jsonl directly.
"""
import json
import logging
import re
import threading
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.config.settings import settings

_SECRET_RE = re.compile(r"(Bearer\s+[A-Za-z0-9._-]+|sk-[A-Za-z0-9_-]{8,})")
_trace_logger: logging.Logger | None = None
_trace_lock = threading.Lock()


def redact(text: str) -> str:
    cleaned = _SECRET_RE.sub("[REDACTED]", text)
    if settings.llm_api_key and len(settings.llm_api_key) >= 6:
        cleaned = cleaned.replace(settings.llm_api_key, "[REDACTED]")
    return cleaned


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))[:1000]
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(service: str) -> None:
    """Configure root logger: JSON lines to stdout + rotating ./logs/<service>.jsonl."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    fmt = JsonFormatter(service)

    stream_h = logging.StreamHandler()
    stream_h.setFormatter(fmt)
    root.addHandler(stream_h)

    if settings.log_dir:
        try:
            log_path = Path(settings.log_dir)
            log_path.mkdir(parents=True, exist_ok=True)
            file_h = RotatingFileHandler(
                log_path / f"{service}.jsonl",
                maxBytes=10 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
            file_h.setFormatter(fmt)
            root.addHandler(file_h)
        except OSError:
            pass  # read-only filesystem: stdout still works


def log_llm_trace(record: dict) -> None:
    """Append compact LLM trace (no raw posting PII, no secrets) to ./logs/llm_traces.jsonl."""
    global _trace_logger
    if not settings.save_llm_traces or not settings.log_dir:
        return
    try:
        if _trace_logger is None:
            with _trace_lock:
                if _trace_logger is None:
                    log_path = Path(settings.log_dir)
                    log_path.mkdir(parents=True, exist_ok=True)
                    logger = logging.getLogger("llm_trace")
                    logger.setLevel(logging.INFO)
                    logger.propagate = False
                    handler = RotatingFileHandler(
                        log_path / "llm_traces.jsonl",
                        maxBytes=10 * 1024 * 1024,
                        backupCount=5,
                        encoding="utf-8",
                    )
                    handler.setFormatter(logging.Formatter("%(message)s"))
                    logger.addHandler(handler)
                    _trace_logger = logger
        entry = {"ts": datetime.now(timezone.utc).isoformat(), **record}
        _trace_logger.info(redact(json.dumps(entry, ensure_ascii=False)))
    except OSError:
        pass
