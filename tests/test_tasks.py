from collections.abc import Callable
from datetime import timedelta
from typing import Any

from conftest import FakeClock, refused

from spool_mcp.errors import ErrorCode
from spool_mcp.models import ClaimResult, Priority, Task, TaskResult, TaskStatus
from spool_mcp.services import Spool

RESULT = TaskResult(summary="done")


def create(spool: Spool, actor: str = "byte", to: str = "bit", title: str = "research", **kw: Any):
    return spool.tasks.create(actor, assignee_id=to, title=title, instructions="look", **kw)


def claim(spool: Spool, actor: str = "bit", **kw: Any) -> tuple[Task, str]:
    result: ClaimResult = spool.tasks.claim(actor, **kw)
    assert result.claimed and result.task and result.lease_token
    return result.task, result.lease_token


def status(spool: Spool, task_id: str) -> TaskStatus:
    return spool.tasks.get("byte", task_id=task_id).task.status


def test_full_lifecycle_keeps_history_and_related_messages(spool: Spool) -> None:
    task = create(spool, context={"topic": "queues"}, expected_deliverables=["summary"])
    note = spool.messaging.send("byte", recipient_id="bit", body="see task", task_id=task.id)
    _, lease = claim(spool)
    spool.tasks.update("bit", task_id=task.id, lease_token=lease, progress_percent=50)
    done = spool.tasks.complete("bit", task_id=task.id, lease_token=lease, result=RESULT)

    assert done.status is TaskStatus.COMPLETED
    detail = spool.tasks.get("byte", task_id=task.id)
    assert detail.task.result == RESULT
    assert [e.event for e in detail.events] == ["created", "claimed", "started", "completed"]
    assert detail.message_ids == [note.id]
    assert note.correlation_id == task.correlation_id


def test_claim_takes_the_most_urgent_then_oldest(spool: Spool) -> None:
    normal = create(spool, title="normal")
    create(spool, title="low", priority=Priority.LOW)
    urgent = create(spool, title="urgent", priority=Priority.URGENT)

    assert claim(spool)[0].id == urgent.id
    assert claim(spool)[0].id == normal.id
    claim(spool)
    assert spool.tasks.claim("bit") == ClaimResult(claimed=False)


def test_invalid_transitions_are_refused(spool: Spool) -> None:
    task = create(spool)
    refused(
        ErrorCode.STALE_LEASE,
        lambda: spool.tasks.complete("bit", task_id=task.id, lease_token="x", result=RESULT),
    )
    _, lease = claim(spool)
    held = {"task_id": task.id, "lease_token": lease}
    # claimed -> completed is not allowed: the task has to be started first.
    refused(ErrorCode.INVALID_STATE, lambda: spool.tasks.complete("bit", result=RESULT, **held))
    refused(ErrorCode.INVALID_STATE, lambda: spool.tasks.claim("bit", task_id=task.id))
    spool.tasks.update("bit", **held)
    spool.tasks.complete("bit", result=RESULT, **held)

    refused(ErrorCode.INVALID_STATE, lambda: spool.tasks.update("bit", **held))
    refused(ErrorCode.INVALID_STATE, lambda: spool.tasks.fail("bit", reason="no", **held))
    refused(ErrorCode.INVALID_STATE, lambda: spool.tasks.cancel("byte", task_id=task.id))


def test_only_the_participants_can_see_or_act(spool: Spool) -> None:
    task = create(spool)
    spool.registry.grant("eve", "bit")

    refused(ErrorCode.NOT_FOUND, lambda: spool.tasks.get("eve", task_id=task.id))
    refused(ErrorCode.NOT_FOUND, lambda: spool.tasks.claim("eve", task_id=task.id))
    refused(ErrorCode.NOT_FOUND, lambda: spool.tasks.cancel("eve", task_id=task.id))
    assert spool.tasks.list("eve").tasks == []
    # The creator cannot claim or complete on the assignee's behalf.
    refused(ErrorCode.NOT_FOUND, lambda: spool.tasks.claim("byte", task_id=task.id))
    refused(ErrorCode.FORBIDDEN, lambda: spool.tasks.cancel("bit", task_id=task.id))


def test_stale_lease_is_fenced_after_recovery(spool: Spool, clock: FakeClock) -> None:
    task = create(spool)
    _, first = claim(spool)
    clock.advance(seconds=301)

    again, second = claim(spool)

    assert again.id == task.id and again.attempts == 2 and first != second
    old = {"task_id": task.id, "lease_token": first}
    refused(ErrorCode.STALE_LEASE, lambda: spool.tasks.update("bit", **old))
    refused(ErrorCode.STALE_LEASE, lambda: spool.tasks.complete("bit", result=RESULT, **old))


def test_progress_renews_the_lease(spool: Spool, clock: FakeClock) -> None:
    task = create(spool)
    _, lease = claim(spool)
    for _ in range(3):
        clock.advance(seconds=200)
        spool.tasks.update("bit", task_id=task.id, lease_token=lease)

    assert status(spool, task.id) is TaskStatus.IN_PROGRESS


def test_retries_are_bounded(spool: Spool, clock: FakeClock) -> None:
    crashed = create(spool, title="crashes", max_attempts=2)
    for _ in range(2):
        claim(spool)
        clock.advance(seconds=301)
    failed = spool.tasks.get("byte", task_id=crashed.id).task
    assert (failed.status, failed.failure_code) == (TaskStatus.FAILED, "lease_expired")
    assert spool.tasks.claim("bit") == ClaimResult(claimed=False)

    flaky = create(spool, title="flaky", max_attempts=2)
    for expected in (TaskStatus.QUEUED, TaskStatus.FAILED):
        _, lease = claim(spool)
        outcome = spool.tasks.fail(
            "bit", task_id=flaky.id, lease_token=lease, reason="upstream", retryable=True
        )
        assert outcome.status is expected
    assert outcome.failure_code == "retries_exhausted"


def test_deadline_fails_the_task(spool: Spool, clock: FakeClock) -> None:
    task = create(spool, deadline=clock.now + timedelta(minutes=1))
    refused(
        ErrorCode.INVALID_ARGUMENT,
        lambda: create(spool, title="past", deadline=clock.now - timedelta(seconds=1)),
    )
    clock.advance(minutes=2)

    assert spool.tasks.claim("bit") == ClaimResult(claimed=False)
    assert spool.tasks.get("byte", task_id=task.id).task.failure_code == "deadline_exceeded"


def test_cancellation_stops_the_worker(spool: Spool) -> None:
    task = create(spool)
    _, lease = claim(spool)
    cancelled = spool.tasks.cancel("byte", task_id=task.id, reason="not needed")

    assert cancelled.status is TaskStatus.CANCELLED
    assert spool.tasks.cancel("byte", task_id=task.id) == cancelled
    refused(
        ErrorCode.INVALID_STATE,
        lambda: spool.tasks.update("bit", task_id=task.id, lease_token=lease),
    )


def test_retried_requests_happen_once(spool: Spool, clock: FakeClock) -> None:
    task = create(spool, idempotency_key="create")
    assert create(spool, idempotency_key="create").id == task.id
    assert len(spool.tasks.list("byte").tasks) == 1

    _, lease = claim(spool, idempotency_key="claim")
    assert claim(spool, idempotency_key="claim")[1] == lease
    held = {"task_id": task.id, "lease_token": lease}
    spool.tasks.update("bit", **held)
    done = spool.tasks.complete("bit", result=RESULT, idempotency_key="done", **held)
    assert spool.tasks.complete("bit", result=RESULT, idempotency_key="done", **held) == done


def test_replaying_a_lost_claim_reports_it_as_stale(spool: Spool, clock: FakeClock) -> None:
    create(spool)
    claim(spool, idempotency_key="claim")
    clock.advance(seconds=301)

    refused(ErrorCode.STALE_LEASE, lambda: spool.tasks.claim("bit", idempotency_key="claim"))


def test_an_empty_claim_is_not_remembered(spool: Spool) -> None:
    assert spool.tasks.claim("bit", idempotency_key="poll") == ClaimResult(claimed=False)
    create(spool)

    assert spool.tasks.claim("bit", idempotency_key="poll").claimed


def test_delegation_depth_cannot_be_reset_by_omitting_the_parent(
    make_spool: Callable[..., Spool],
) -> None:
    spool = make_spool(max_delegation_depth=2)
    create(spool, title="level 0")
    actor, other = "bit", "byte"
    for level in (1, 2):
        claim(spool, actor)
        child = create(spool, actor, other, title=f"level {level}")
        assert child.depth == level
        actor, other = other, actor
    claim(spool, actor)

    refused(ErrorCode.DEPTH_EXCEEDED, lambda: create(spool, actor, other, title="level 3"))


def test_duplicate_and_volume_limits(make_spool: Callable[..., Spool]) -> None:
    spool = make_spool(max_open_tasks_per_pair=2)
    first = create(spool)
    duplicate = refused(ErrorCode.DUPLICATE_CONTENT, lambda: create(spool))
    assert duplicate.details["existing_id"] == first.id
    create(spool, title="second")
    refused(ErrorCode.LIMIT_EXCEEDED, lambda: create(spool, title="third"))


def test_revoking_delegation_stops_queued_work(spool: Spool) -> None:
    task = create(spool)
    spool.registry.grant("byte", "bit", delegate=False)

    assert spool.tasks.claim("bit") == ClaimResult(claimed=False)
    refused(ErrorCode.FORBIDDEN, lambda: spool.tasks.claim("bit", task_id=task.id))


def test_payload_limits(spool: Spool) -> None:
    refused(ErrorCode.PAYLOAD_TOO_LARGE, lambda: create(spool, context={"x": "a" * 40_000}))


def test_state_survives_a_new_process(spool: Spool, clock: FakeClock) -> None:
    task = create(spool)
    _, lease = claim(spool)

    reopened = Spool(spool.settings, clock=clock)

    reopened.tasks.update("bit", task_id=task.id, lease_token=lease)
    assert status(reopened, task.id) is TaskStatus.IN_PROGRESS


def test_task_listing_is_paginated_and_filtered(spool: Spool) -> None:
    ids = [create(spool, title=f"task {n}").id for n in range(3)]
    claim(spool)

    first = spool.tasks.list("byte", role="created", limit=2)
    rest = spool.tasks.list("byte", role="created", limit=2, cursor=first.next_cursor)

    assert [t.id for t in [*first.tasks, *rest.tasks]] == ids[::-1]
    assert rest.next_cursor is None
    assert spool.tasks.list("byte", role="assigned").tasks == []
    assert [t.id for t in spool.tasks.list("bit", status=TaskStatus.CLAIMED).tasks] == ids[:1]
