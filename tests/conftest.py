from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spool_mcp.config import Settings
from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.services import Spool


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_spool(tmp_path: Path, clock: FakeClock) -> Callable[..., Spool]:
    """A Spool with agents byte and bit connected both ways, and eve connected to nobody."""

    def build(**settings: Any) -> Spool:
        spool = Spool(Settings(db=tmp_path / "spool.db", **settings), clock=clock)
        for agent in ("byte", "bit", "eve"):
            spool.registry.add_agent(agent, agent.title())
        spool.registry.grant("byte", "bit")
        spool.registry.grant("bit", "byte")
        return spool

    return build


@pytest.fixture
def spool(make_spool: Callable[..., Spool]) -> Spool:
    return make_spool()


def refused(code: ErrorCode, operation: Callable[[], object]) -> SpoolError:
    with pytest.raises(SpoolError) as caught:
        operation()
    assert caught.value.code is code, caught.value.message
    return caught.value
