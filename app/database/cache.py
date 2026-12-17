"""Hot-state stores and queue/cache adapters: BaseStore, RedisStore, MemoryStore, HybridStore."""
import json
import threading
import time
from collections import deque
from collections.abc import Callable

from app.config import settings
from app.database.rabbitmq import ALL_QUEUES, RabbitMQBroker, drain_claim_batch


class BaseStore:
    """Shared interface for HybridStore (RabbitMQ + Redis), RedisStore, and MemoryStore."""

    kind = "base"

    def push(self, queue: str, payload: dict) -> None:
        raise NotImplementedError

    def pop(self, queues: list[str], timeout_s: float = 1.0) -> tuple[str, dict] | None:
        raise NotImplementedError

    def claim(
        self, queues: list[str], timeout_s: float = 1.0
    ) -> tuple[str, dict, Callable[[], None], Callable[[bool], None]] | None:
        hit = self.pop(queues, timeout_s=timeout_s)
        if hit is None:
            return None
        return hit[0], hit[1], (lambda: None), (lambda _requeue=True: None)

    def claim_batch(
        self, queues: list[str], max_items: int, max_wait_s: float
    ) -> tuple[list[dict], Callable[[], None], Callable[[bool], None]]:
        return drain_claim_batch(self.claim, queues, max_items, max_wait_s)

    def pop_batch(self, queues: list[str], max_items: int, max_wait_s: float) -> list[dict]:
        """Block for first item (respecting priority order), then drain up to max_items."""
        items, ack_all, _ = self.claim_batch(queues, max_items=max_items, max_wait_s=max_wait_s)
        ack_all()
        return items

    def health_checks(self) -> dict[str, bool]:
        return {"redis": self.ping()}

    def queue_depths(self) -> dict[str, int]:
        raise NotImplementedError

    def peek_queue(self, queue: str, limit: int = 50) -> list[dict]:
        raise NotImplementedError

    def pop_all(self, queue: str, limit: int = 100) -> list[dict]:
        items: list[dict] = []
        for _ in range(limit):
            hit = self.pop([queue], timeout_s=0)
            if hit is None:
                break
            items.append(hit[1])
        return items

    def get_json(self, key: str) -> dict | None:
        raise NotImplementedError

    def set_json(self, key: str, value: dict, ttl_s: int | None = None) -> None:
        raise NotImplementedError

    def delete(self, *keys: str) -> None:
        raise NotImplementedError

    def delete_prefix(self, prefix: str) -> int:
        raise NotImplementedError

    def ping(self) -> bool:
        return True

    def clear(self) -> None:
        raise NotImplementedError

    # Domain helpers (hot cache)
    def set_task_state(self, task_id: int, data: dict, ttl_s: int | None = None) -> None:
        self.set_json(f"task:{task_id}", data, ttl_s=ttl_s or settings.redis_task_ttl_s)

    def get_task_state(self, task_id: int) -> dict | None:
        return self.get_json(f"task:{task_id}")

    def mark_task_running(self, task_id: int, attempt: int) -> None:
        cur = self.get_task_state(task_id) or {"task_id": task_id}
        if cur.get("status") == "done":
            return
        cur["status"] = "running"
        cur["attempts"] = attempt
        self.set_task_state(task_id, cur)

    def set_latest_decision(self, job_id: str, data: dict) -> None:
        self.set_json(f"decision:latest:{job_id}", data, ttl_s=settings.redis_decision_ttl_s)

    def get_latest_decision(self, job_id: str) -> dict | None:
        return self.get_json(f"decision:latest:{job_id}")

    def set_active_policy(self, policy_body: dict) -> None:
        self.set_json("policy:active", policy_body)
        if "version" in policy_body:
            self.set_json(f"policy:v:{policy_body['version']}", policy_body)

    def get_active_policy(self) -> dict | None:
        return self.get_json("policy:active")

    def set_policy(self, version: str, policy_body: dict) -> None:
        self.set_json(f"policy:v:{version}", policy_body)

    def get_policy(self, version: str) -> dict | None:
        return self.get_json(f"policy:v:{version}")


class RedisStore(BaseStore):
    kind = "redis"

    def __init__(self, url: str):
        import redis  # lazy import: only needed when REDIS_URL is configured

        self.client = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=5)

    def push(self, queue: str, payload: dict) -> None:
        self.client.rpush(queue, json.dumps(payload))

    def pop(self, queues: list[str], timeout_s: float = 1.0) -> tuple[str, dict] | None:
        if timeout_s <= 0:
            for q in queues:
                raw = self.client.lpop(q)
                if raw is not None:
                    return q, json.loads(raw)
            return None
        res = self.client.blpop(queues, timeout=timeout_s)
        return (res[0], json.loads(res[1])) if res is not None else None

    def queue_depths(self) -> dict[str, int]:
        pipe = self.client.pipeline()
        for q in ALL_QUEUES:
            pipe.llen(q)
        return dict(zip(ALL_QUEUES, pipe.execute()))

    def peek_queue(self, queue: str, limit: int = 50) -> list[dict]:
        raw_items = self.client.lrange(queue, 0, max(0, limit - 1))
        return [json.loads(r) for r in raw_items]

    def get_json(self, key: str) -> dict | None:
        raw = self.client.get(key)
        return json.loads(raw) if raw is not None else None

    def set_json(self, key: str, value: dict, ttl_s: int | None = None) -> None:
        raw = json.dumps(value)
        if ttl_s:
            self.client.set(key, raw, ex=ttl_s)
        else:
            self.client.set(key, raw)

    def delete(self, *keys: str) -> None:
        if keys:
            self.client.delete(*keys)

    def delete_prefix(self, prefix: str) -> int:
        keys = list(self.client.scan_iter(match=f"{prefix}*", count=500))
        if keys:
            return int(self.client.delete(*keys))
        return 0

    def ping(self) -> bool:
        return bool(self.client.ping())

    def clear(self) -> None:
        self.client.flushdb()


class MemoryStore(BaseStore):
    kind = "memory"

    def __init__(self):
        self._lock = threading.Condition()
        self._queues: dict[str, deque[str]] = {}
        self._kv: dict[str, tuple[str, float | None]] = {}

    def push(self, queue: str, payload: dict) -> None:
        with self._lock:
            self._queues.setdefault(queue, deque()).append(json.dumps(payload))
            self._lock.notify_all()

    def _try_pop_locked(self, queues: list[str]) -> tuple[str, dict] | None:
        for q in queues:
            dq = self._queues.get(q)
            if dq:
                return q, json.loads(dq.popleft())
        return None

    def pop(self, queues: list[str], timeout_s: float = 1.0) -> tuple[str, dict] | None:
        hit = self.claim(queues, timeout_s=timeout_s)
        if hit is None:
            return None
        hit[2]()
        return hit[0], hit[1]

    def claim(
        self, queues: list[str], timeout_s: float = 1.0
    ) -> tuple[str, dict, Callable[[], None], Callable[[bool], None]] | None:
        with self._lock:
            hit = self._try_pop_locked(queues)
            if hit is None and timeout_s > 0:
                deadline = time.monotonic() + timeout_s
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._lock.wait(timeout=remaining)
                    hit = self._try_pop_locked(queues)
                    if hit is not None:
                        break
            if hit is None:
                return None

        queue, payload = hit
        raw = json.dumps(payload)
        state = {"done": False}

        def ack() -> None:
            state["done"] = True

        def nack(requeue: bool = True) -> None:
            if state["done"]:
                return
            state["done"] = True
            if requeue:
                with self._lock:
                    self._queues.setdefault(queue, deque()).appendleft(raw)
                    self._lock.notify_all()

        return queue, payload, ack, nack

    def queue_depths(self) -> dict[str, int]:
        with self._lock:
            return {q: len(self._queues.get(q, ())) for q in ALL_QUEUES}

    def health_checks(self) -> dict[str, bool]:
        return {"memory": True}

    def peek_queue(self, queue: str, limit: int = 50) -> list[dict]:
        with self._lock:
            dq = self._queues.get(queue, ())
            return [json.loads(r) for r in list(dq)[:limit]]

    def get_json(self, key: str) -> dict | None:
        with self._lock:
            entry = self._kv.get(key)
            if entry is None:
                return None
            raw, exp = entry
            if exp is not None and time.monotonic() > exp:
                del self._kv[key]
                return None
            return json.loads(raw)

    def set_json(self, key: str, value: dict, ttl_s: int | None = None) -> None:
        exp = time.monotonic() + ttl_s if ttl_s else None
        with self._lock:
            self._kv[key] = (json.dumps(value), exp)

    def delete(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self._kv.pop(k, None)

    def delete_prefix(self, prefix: str) -> int:
        with self._lock:
            victims = [k for k in self._kv if k.startswith(prefix)]
            for k in victims:
                del self._kv[k]
            return len(victims)

    def clear(self) -> None:
        with self._lock:
            self._queues.clear()
            self._kv.clear()


class HybridStore(BaseStore):
    """RabbitMQ for durable priority queues/DLQ + Redis (or Memory) for hot cache."""

    def __init__(self, rabbitmq_url: str, redis_url: str = ""):
        self.broker = RabbitMQBroker(rabbitmq_url)
        self.cache: BaseStore = RedisStore(redis_url) if redis_url else MemoryStore()
        self.kind = "rabbitmq+redis" if redis_url else "rabbitmq"

    def push(self, queue: str, payload: dict) -> None:
        self.broker.push(queue, payload)

    def pop(self, queues: list[str], timeout_s: float = 1.0) -> tuple[str, dict] | None:
        return self.broker.pop(queues, timeout_s=timeout_s)

    def claim(
        self, queues: list[str], timeout_s: float = 1.0
    ) -> tuple[str, dict, Callable[[], None], Callable[[bool], None]] | None:
        return self.broker.claim(queues, timeout_s=timeout_s)

    def claim_batch(
        self, queues: list[str], max_items: int, max_wait_s: float
    ) -> tuple[list[dict], Callable[[], None], Callable[[bool], None]]:
        return self.broker.claim_batch(queues, max_items=max_items, max_wait_s=max_wait_s)

    def pop_batch(self, queues: list[str], max_items: int, max_wait_s: float) -> list[dict]:
        return self.broker.pop_batch(queues, max_items=max_items, max_wait_s=max_wait_s)

    def queue_depths(self) -> dict[str, int]:
        return self.broker.queue_depths()

    def peek_queue(self, queue: str, limit: int = 50) -> list[dict]:
        return self.broker.peek_queue(queue, limit=limit)

    def pop_all(self, queue: str, limit: int = 100) -> list[dict]:
        return self.broker.pop_all(queue, limit=limit)

    def get_json(self, key: str) -> dict | None:
        return self.cache.get_json(key)

    def set_json(self, key: str, value: dict, ttl_s: int | None = None) -> None:
        self.cache.set_json(key, value, ttl_s=ttl_s)

    def delete(self, *keys: str) -> None:
        self.cache.delete(*keys)

    def delete_prefix(self, prefix: str) -> int:
        return self.cache.delete_prefix(prefix)

    def health_checks(self) -> dict[str, bool]:
        checks = {"rabbitmq": self.broker.ping()}
        if self.cache.kind == "redis":
            checks["redis"] = self.cache.ping()
        else:
            checks["memory"] = True
        return checks

    def ping(self) -> bool:
        return all(self.health_checks().values())

    def clear(self) -> None:
        self.broker.clear()
        self.cache.clear()
