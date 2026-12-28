"""Claims racing across threads and processes that share one database."""

import multiprocessing
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from spool_mcp.config import Settings
from spool_mcp.services import Spool

WORKERS = 8
TASKS = 20


def drain(database: Path) -> list[str]:
    spool = Spool(Settings(db=database))
    claimed = []
    while (result := spool.tasks.claim("bit")).claimed:
        assert result.task
        claimed.append(result.task.id)
    return claimed


def queue(spool: Spool, count: int) -> set[str]:
    return {
        spool.tasks.create("byte", assignee_id="bit", title=f"t{n}", instructions="go").id
        for n in range(count)
    }


def test_one_task_is_claimed_once_by_racing_threads(spool: Spool) -> None:
    (task_id,) = queue(spool, 1)
    barrier = threading.Barrier(WORKERS)

    def race(_: int) -> bool:
        barrier.wait()
        return spool.tasks.claim("bit").claimed

    with ThreadPoolExecutor(WORKERS) as pool:
        outcomes = list(pool.map(race, range(WORKERS)))

    assert outcomes.count(True) == 1
    assert spool.tasks.get("bit", task_id=task_id).task.attempts == 1


def test_processes_never_share_a_claim(make_spool: Callable[..., Spool]) -> None:
    # Real time here: the worker processes cannot share the fake clock.
    spool = Spool(make_spool().settings)
    expected = queue(spool, TASKS)

    with multiprocessing.get_context("spawn").Pool(4) as pool:
        results = pool.map(drain, [spool.settings.db] * 4)

    claimed = [task_id for result in results for task_id in result]
    assert len(claimed) == TASKS
    assert set(claimed) == expected


def test_concurrent_retries_create_one_task(spool: Spool) -> None:
    def create(_: int) -> str:
        return spool.tasks.create(
            "byte", assignee_id="bit", title="once", instructions="go", idempotency_key="k"
        ).id

    with ThreadPoolExecutor(WORKERS) as pool:
        ids = set(pool.map(create, range(WORKERS)))

    assert len(ids) == 1
    assert len(spool.tasks.list("byte").tasks) == 1
