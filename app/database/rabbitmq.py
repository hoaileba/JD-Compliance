"""RabbitMQ AMQP broker (thread-local pika connections, durable queues, manual ACK/NACK)."""
import json
import logging
import threading
import time
from collections.abc import Callable

from app.config import (
    Q_DLQ,
    Q_LABEL_BACKFILL,
    Q_LABEL_ONLINE,
    Q_WRITE_BACKFILL,
    Q_WRITE_ONLINE,
)

ALL_QUEUES = [Q_LABEL_ONLINE, Q_LABEL_BACKFILL, Q_WRITE_ONLINE, Q_WRITE_BACKFILL, Q_DLQ]
logger = logging.getLogger("rabbitmq")


def drain_claim_batch(
    claim_fn: Callable[[list[str], float], tuple[str, dict, Callable[[], None], Callable[[bool], None]] | None],
    queues: list[str],
    max_items: int,
    max_wait_s: float,
) -> tuple[list[dict], Callable[[], None], Callable[[bool], None]]:
    """Claim the first item (respecting priority order), then drain up to max_items within max_wait_s."""
    first = claim_fn(queues, max_wait_s)
    if first is None:
        return [], (lambda: None), (lambda _requeue=True: None)
    items = [first[1]]
    acks = [first[2]]
    nacks = [first[3]]
    deadline = time.monotonic() + max_wait_s
    while len(items) < max_items:
        nxt = claim_fn(queues, 0)
        if nxt is not None:
            items.append(nxt[1])
            acks.append(nxt[2])
            nacks.append(nxt[3])
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        nxt = claim_fn(queues, min(remaining, 0.05))
        if nxt is None:
            break
        items.append(nxt[1])
        acks.append(nxt[2])
        nacks.append(nxt[3])

    def ack_all() -> None:
        for fn in acks:
            fn()

    def nack_all(requeue: bool = True) -> None:
        for fn in reversed(nacks):
            fn(requeue)

    return items, ack_all, nack_all


class RabbitMQBroker:
    """Thread-safe AMQP queue broker via thread-local pika BlockingConnection instances."""

    def __init__(self, url: str):
        import pika  # lazy import: only needed when RABBITMQ_URL is configured

        self._pika = pika
        self.params = pika.URLParameters(url)
        self.params.heartbeat = 120
        self.params.socket_timeout = 5
        self.params.blocked_connection_timeout = 30
        self._local = threading.local()

    def _reset_local(self) -> None:
        ch = getattr(self._local, "ch", None)
        conn = getattr(self._local, "conn", None)
        self._local.ch = None
        self._local.conn = None
        try:
            if ch is not None and ch.is_open:
                ch.close()
        except Exception:
            pass
        try:
            if conn is not None and conn.is_open:
                conn.close()
        except Exception:
            pass

    def _ensure_channel(self):
        conn = getattr(self._local, "conn", None)
        ch = getattr(self._local, "ch", None)
        if conn is not None and ch is not None and conn.is_open and ch.is_open:
            return conn, ch
        self._reset_local()
        conn = self._pika.BlockingConnection(self.params)
        ch = conn.channel()
        ch.confirm_delivery()
        for q in ALL_QUEUES:
            ch.queue_declare(queue=q, durable=True)
        self._local.conn = conn
        self._local.ch = ch
        return conn, ch

    def push(self, queue: str, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        props = self._pika.BasicProperties(delivery_mode=2, content_type="application/json")
        for attempt in range(2):
            try:
                _, ch = self._ensure_channel()
                ch.basic_publish(exchange="", routing_key=queue, body=body, properties=props)
                return
            except self._pika.exceptions.AMQPError:
                self._reset_local()
                if attempt == 1:
                    raise

    def _try_get(
        self, queues: list[str]
    ) -> tuple[str, dict, Callable[[], None], Callable[[bool], None]] | None:
        _, ch = self._ensure_channel()
        for q in queues:
            method, _props, body = ch.basic_get(queue=q, auto_ack=False)
            if method is None:
                continue
            payload = json.loads(body.decode("utf-8"))
            tag = method.delivery_tag
            state = {"done": False}

            def ack_fn(bound_ch=ch, bound_tag=tag, bound_state=state) -> None:
                if bound_state["done"]:
                    return
                bound_state["done"] = True
                try:
                    if bound_ch.is_open:
                        bound_ch.basic_ack(delivery_tag=bound_tag)
                    else:
                        logger.warning("AMQP channel closed before ACK for tag=%s", bound_tag)
                except self._pika.exceptions.AMQPError as exc:
                    logger.warning("AMQP basic_ack failed for tag=%s: %r", bound_tag, exc)
                    self._reset_local()

            def nack_fn(requeue: bool = True, bound_ch=ch, bound_tag=tag, bound_state=state) -> None:
                if bound_state["done"]:
                    return
                bound_state["done"] = True
                try:
                    if bound_ch.is_open:
                        bound_ch.basic_nack(delivery_tag=bound_tag, requeue=requeue)
                    else:
                        logger.warning("AMQP channel closed before NACK for tag=%s", bound_tag)
                except self._pika.exceptions.AMQPError as exc:
                    logger.warning("AMQP basic_nack failed for tag=%s: %r", bound_tag, exc)
                    self._reset_local()

            return q, payload, ack_fn, nack_fn
        return None

    def claim(
        self, queues: list[str], timeout_s: float = 1.0
    ) -> tuple[str, dict, Callable[[], None], Callable[[bool], None]] | None:
        for attempt in range(2):
            try:
                hit = self._try_get(queues)
                break
            except self._pika.exceptions.AMQPError:
                self._reset_local()
                if attempt == 1:
                    raise
        else:
            hit = None

        if hit is not None or timeout_s <= 0:
            return hit

        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                conn, _ = self._ensure_channel()
                conn.process_data_events(time_limit=0)
                time.sleep(min(0.05, remaining))
                hit = self._try_get(queues)
                if hit is not None:
                    return hit
            except self._pika.exceptions.AMQPError:
                self._reset_local()
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    def claim_batch(
        self, queues: list[str], max_items: int, max_wait_s: float
    ) -> tuple[list[dict], Callable[[], None], Callable[[bool], None]]:
        return drain_claim_batch(self.claim, queues, max_items, max_wait_s)

    def pop(self, queues: list[str], timeout_s: float = 1.0) -> tuple[str, dict] | None:
        hit = self.claim(queues, timeout_s=timeout_s)
        if hit is None:
            return None
        hit[2]()
        return hit[0], hit[1]

    def pop_batch(self, queues: list[str], max_items: int, max_wait_s: float) -> list[dict]:
        items, ack_all, _ = self.claim_batch(queues, max_items=max_items, max_wait_s=max_wait_s)
        ack_all()
        return items

    def queue_depths(self) -> dict[str, int]:
        for attempt in range(2):
            try:
                _, ch = self._ensure_channel()
                return {q: int(ch.queue_declare(queue=q, durable=True).method.message_count) for q in ALL_QUEUES}
            except self._pika.exceptions.AMQPError:
                self._reset_local()
                if attempt == 1:
                    raise
        return {}

    def peek_queue(self, queue: str, limit: int = 50) -> list[dict]:
        conn, _ = self._ensure_channel()
        peek_ch = conn.channel()
        items: list[dict] = []
        last_tag = None
        try:
            peek_ch.queue_declare(queue=queue, durable=True)
            for _ in range(limit):
                method, _props, body = peek_ch.basic_get(queue=queue, auto_ack=False)
                if method is None:
                    break
                last_tag = method.delivery_tag
                items.append(json.loads(body.decode("utf-8")))
        finally:
            try:
                if last_tag is not None and peek_ch.is_open:
                    peek_ch.basic_nack(delivery_tag=last_tag, multiple=True, requeue=True)
            except Exception:
                pass
            try:
                if peek_ch.is_open:
                    peek_ch.close()
            except Exception:
                pass
        return items

    def pop_all(self, queue: str, limit: int = 100) -> list[dict]:
        _, ch = self._ensure_channel()
        ch.queue_declare(queue=queue, durable=True)
        items: list[dict] = []
        for _ in range(limit):
            method, _props, body = ch.basic_get(queue=queue, auto_ack=False)
            if method is None:
                break
            items.append(json.loads(body.decode("utf-8")))
            ch.basic_ack(delivery_tag=method.delivery_tag)
        return items

    def ping(self) -> bool:
        try:
            _, ch = self._ensure_channel()
            ch.queue_declare(queue=Q_DLQ, durable=True)
            return True
        except Exception:
            self._reset_local()
            return False

    def clear(self) -> None:
        _, ch = self._ensure_channel()
        for q in ALL_QUEUES:
            ch.queue_purge(queue=q)
