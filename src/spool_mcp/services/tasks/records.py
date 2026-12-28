"""Limits and views shared by the task operations."""

from typing import Any

from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.models import Task, TaskStatus, TaskSummary
from spool_mcp.storage.records import TaskRecord

MAX_CONTEXT_BYTES = 32_768
MAX_RESULT_BYTES = 65_536
MAX_EVENTS_RETURNED = 100
MAX_MESSAGE_IDS_RETURNED = 100

TERMINAL = (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)
RELEASED: dict[str, Any] = {"lease_token": None, "lease_expires_at": None}


def public_task(record: TaskRecord) -> Task:
    return Task.model_validate(record.model_dump(include=set(Task.model_fields)))


def summary(record: TaskRecord) -> TaskSummary:
    return TaskSummary.model_validate(record.model_dump(include=set(TaskSummary.model_fields)))


def not_found() -> SpoolError:
    return SpoolError(ErrorCode.NOT_FOUND, "Task was not found")
