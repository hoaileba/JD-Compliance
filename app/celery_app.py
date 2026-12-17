"""Celery application (RabbitMQ broker, late ACK, online/backfill isolation + Beat outbox relay)."""
import logging
import threading

from celery import Celery
from celery.signals import worker_ready
from kombu import Queue

from app import services
from app.config import Q_LABEL_BACKFILL, Q_LABEL_ONLINE, settings, setup_logging
from app.database import init_db, session_scope
from app.labeler import get_provider
from app.worker import run_label_message

log = logging.getLogger("celery_worker")

Q_OUTBOX = "q:outbox"

celery_app = Celery("alice", broker=settings.rabbitmq_url or "memory://")
celery_app.conf.update(
    task_queues=(
        Queue(Q_LABEL_ONLINE, durable=True),
        Queue(Q_LABEL_BACKFILL, durable=True),
        Queue(Q_OUTBOX, durable=True),
    ),
    task_default_queue=Q_LABEL_ONLINE,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    worker_hijack_root_logger=False,
    worker_redirect_stdouts=False,
    task_send_sent_event=True,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "relay-outbox": {
            "task": "alice.relay_outbox",
            "schedule": float(settings.outbox_poll_s),
            "options": {"queue": Q_OUTBOX, "expires": 5},
        }
    },
)

_provider_lock = threading.Lock()
_provider = None


def _get_worker_provider():
    global _provider
    if _provider is None:
        with _provider_lock:
            if _provider is None:
                _provider = get_provider()
    return _provider


@worker_ready.connect
def _on_worker_ready(**_kwargs) -> None:
    setup_logging("worker")
    init_db()
    with session_scope() as session:
        services.seed_v1(session)
        relayed = services.relay_outbox(session)
    provider = _get_worker_provider()
    log.info("celery labeler worker ready: provider=%s deadline=%.1fs relayed=%d",
             getattr(provider, "name", "?"), settings.task_deadline_s, relayed)


@celery_app.task(name="alice.label_posting")
def label_posting_task(msg: dict) -> bool:
    """Label one job posting against its pinned policy and hand off result to Batch DB Writer."""
    return run_label_message(msg, _get_worker_provider())


@celery_app.task(name="alice.relay_outbox")
def relay_outbox_task() -> int:
    """Re-dispatch pending/stale-claimed tasks from PostgreSQL outbox."""
    with session_scope() as session:
        relayed = services.relay_outbox(session)
    if relayed:
        log.info("outbox relay pushed %d task(s)", relayed)
    return relayed
