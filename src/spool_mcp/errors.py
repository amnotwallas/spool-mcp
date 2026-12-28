"""Predictable error codes shared by the services and the MCP tools."""

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    INVALID_ARGUMENT = "invalid_argument"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    INVALID_STATE = "invalid_state"
    STALE_LEASE = "stale_lease"
    DUPLICATE_CONTENT = "duplicate_content"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    RATE_LIMITED = "rate_limited"
    LIMIT_EXCEEDED = "limit_exceeded"
    DEPTH_EXCEEDED = "depth_exceeded"
    INTERNAL = "internal"


RETRYABLE = frozenset({ErrorCode.RATE_LIMITED, ErrorCode.INTERNAL})


class SpoolError(Exception):
    """An expected failure. Messages must never contain secrets or message bodies."""

    def __init__(self, code: ErrorCode, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
            "retryable": self.code in RETRYABLE,
        }
        if self.details:
            error["details"] = self.details
        return {"error": error}
