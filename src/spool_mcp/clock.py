"""UTC time handling. Every stored timestamp is UTC with a fixed, sortable format."""

from collections.abc import Callable
from datetime import UTC, datetime

Clock = Callable[[], datetime]

_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_text(value: datetime) -> str:
    return value.astimezone(UTC).strftime(_FORMAT)


def from_text(value: str) -> datetime:
    return datetime.strptime(value, _FORMAT).replace(tzinfo=UTC)
