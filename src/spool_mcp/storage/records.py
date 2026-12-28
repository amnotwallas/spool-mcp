"""Stored forms of the domain models, with fields that are never returned to agents."""

from datetime import datetime

from spool_mcp.models import Message, Task


class MessageRecord(Message):
    seq: int = 0
    content_hash: str = ""


class TaskRecord(Task):
    seq: int = 0
    content_hash: str = ""
    lease_token: str | None = None


class IdempotencyRecord:
    __slots__ = ("created_at", "request_hash", "response")

    def __init__(self, request_hash: str, response: str, created_at: datetime) -> None:
        self.request_hash = request_hash
        self.response = response
        self.created_at = created_at
