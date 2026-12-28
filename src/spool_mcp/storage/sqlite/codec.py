"""Conversions between rows and domain records."""

import json
import sqlite3
from collections.abc import Iterator, Sequence
from datetime import datetime
from enum import Enum
from typing import Any

from spool_mcp.clock import from_text, to_text
from spool_mcp.models import PRIORITY_RANK, Agent, Priority
from spool_mcp.storage.records import MessageRecord, TaskRecord

_TIME_FIELDS = frozenset(
    {
        "created_at",
        "updated_at",
        "claimed_at",
        "started_at",
        "finished_at",
        "deadline",
        "lease_expires_at",
        "acknowledged_at",
        "last_seen_at",
    }
)


def encode(column: str, value: Any) -> Any:
    if value is None:
        return None
    if column == "priority":
        return PRIORITY_RANK[Priority(value)]
    if isinstance(value, datetime):
        return to_text(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


def decode_times(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    for key in _TIME_FIELDS & data.keys():
        if data[key] is not None:
            data[key] = from_text(data[key])
    return data


def agent(row: sqlite3.Row) -> Agent:
    data = decode_times(row)
    data["capabilities"] = json.loads(data["capabilities"])
    data["scopes"] = json.loads(data["scopes"])
    return Agent.model_validate(data)


def message(row: sqlite3.Row) -> MessageRecord:
    return MessageRecord.model_validate(decode_times(row))


_PRIORITIES = {rank: priority for priority, rank in PRIORITY_RANK.items()}


def task(row: sqlite3.Row) -> TaskRecord:
    data = decode_times(row)
    data["priority"] = _PRIORITIES[data["priority"]]
    data["context"] = json.loads(data["context"])
    data["expected_deliverables"] = json.loads(data["expected_deliverables"])
    if data["result"] is not None:
        data["result"] = json.loads(data["result"])
    return TaskRecord.model_validate(data)


def marks(values: Sequence[Any]) -> str:
    return ",".join("?" * len(values))


def batches(values: Sequence[str], size: int = 500) -> Iterator[Sequence[str]]:
    """Split a list so that one statement stays within SQLite's parameter limit."""
    for start in range(0, len(values), size):
        yield values[start : start + size]
