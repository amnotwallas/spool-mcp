"""Helpers shared by the services: identifiers, idempotency, auditing and rate limits."""

import hashlib
import json
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any, TypeVar

from pydantic import BaseModel

from spool_mcp.clock import Clock
from spool_mcp.config import Settings
from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.models import AuditEntry
from spool_mcp.storage import Store, Transaction
from spool_mcp.storage.records import IdempotencyRecord

Model = TypeVar("Model", bound=BaseModel)

PAIR_WINDOW = timedelta(hours=1)


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(16)}"


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def check_size(name: str, value: Any, limit: int) -> None:
    if len(canonical_json(value).encode()) > limit:
        raise SpoolError(
            ErrorCode.PAYLOAD_TOO_LARGE, f"{name} exceeds {limit} bytes", limit_bytes=limit
        )


class Service:
    def __init__(self, store: Store, settings: Settings, clock: Clock) -> None:
        self.store = store
        self.settings = settings
        self.clock = clock

    def audit(
        self,
        tx: Transaction,
        agent_id: str | None,
        action: str,
        target_id: str | None = None,
        outcome: str = "ok",
    ) -> None:
        tx.add_audit(
            AuditEntry(
                at=self.clock(),
                agent_id=agent_id,
                action=action,
                target_id=target_id,
                outcome=outcome,
            )
        )

    def idempotent(
        self,
        tx: Transaction,
        actor: str,
        operation: str,
        key: str | None,
        request: Mapping[str, Any],
        model: type[Model],
        action: Callable[[], Model],
        should_store: Callable[[Model], bool] = lambda _: True,
    ) -> tuple[Model, bool]:
        """Run `action` once per (actor, operation, key). Returns (result, was_replayed).

        The lookup, the action and the stored response share one write transaction, so two
        concurrent retries cannot both execute. Failures are not stored.
        """
        if key is None:
            return action(), False
        request_hash = digest(request)
        stored = tx.get_idempotency(actor, operation, key)
        if stored is not None:
            if stored.request_hash != request_hash:
                raise SpoolError(
                    ErrorCode.IDEMPOTENCY_CONFLICT,
                    "This idempotency key was already used with different arguments",
                )
            return model.model_validate_json(stored.response), True
        result = action()
        if should_store(result):
            record = IdempotencyRecord(request_hash, result.model_dump_json(), self.clock())
            tx.put_idempotency(actor, operation, key, record)
        return result, False


class RateLimiter:
    """Sliding one-minute window per agent. State is per process and resets on restart."""

    def __init__(self, settings: Settings, timer: Callable[[], float] = time.monotonic) -> None:
        self._limits = {
            "request": settings.requests_per_minute,
            "write": settings.writes_per_minute,
        }
        self._hits: dict[tuple[str, str], deque[float]] = {}
        self._lock = threading.Lock()
        self._timer = timer

    def check(self, agent_id: str, *, write: bool) -> None:
        kinds = ("request", "write") if write else ("request",)
        with self._lock:
            now = self._timer()
            windows = []
            for kind in kinds:
                window = self._hits.setdefault((agent_id, kind), deque())
                while window and window[0] <= now - 60:
                    window.popleft()
                if len(window) >= self._limits[kind]:
                    raise SpoolError(
                        ErrorCode.RATE_LIMITED,
                        f"Too many {kind}s; slow down",
                        retry_after_seconds=int(window[0] + 60 - now) + 1,
                    )
                windows.append(window)
            for window in windows:
                window.append(now)
