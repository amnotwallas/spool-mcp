from collections.abc import Callable

from conftest import FakeClock, refused

from spool_mcp.errors import ErrorCode
from spool_mcp.services import Spool


def send(spool: Spool, actor: str = "byte", to: str = "bit", body: str = "hello", **kw: object):
    return spool.messaging.send(actor, recipient_id=to, body=body, **kw)  # type: ignore[arg-type]


def test_thread_inbox_and_acknowledgment(spool: Spool) -> None:
    first = send(spool, correlation_id="job-1")
    reply = send(spool, "bit", "byte", "hi back", reply_to=first.id)

    assert reply.thread_id == first.thread_id
    assert reply.correlation_id == "job-1"
    assert [m.id for m in spool.messaging.inbox("bit").messages] == [first.id]

    acknowledged = spool.messaging.acknowledge("bit", message_id=first.id)
    again = spool.messaging.acknowledge("bit", message_id=first.id)
    assert acknowledged.acknowledged_at == again.acknowledged_at is not None
    assert spool.messaging.inbox("bit").messages == []

    history = spool.messaging.inbox("bit", box="all", thread_id=first.thread_id)
    assert [m.id for m in history.messages] == [first.id, reply.id]


def test_history_is_paginated(spool: Spool) -> None:
    sent = [send(spool, body=f"message {n}").id for n in range(5)]
    seen: list[str] = []
    cursor = None
    while True:
        page = spool.messaging.inbox("bit", limit=2, cursor=cursor)
        seen += [m.id for m in page.messages]
        if (cursor := page.next_cursor) is None:
            break
    assert seen == sent
    refused(ErrorCode.INVALID_ARGUMENT, lambda: spool.messaging.inbox("bit", cursor="1 OR 1"))


def test_nobody_reads_or_touches_another_agents_messages(spool: Spool) -> None:
    message = send(spool)

    assert spool.messaging.inbox("eve", box="all", unread_only=False).messages == []
    assert spool.messaging.inbox("eve", box="all", thread_id=message.thread_id).messages == []
    refused(ErrorCode.NOT_FOUND, lambda: spool.messaging.acknowledge("eve", message_id=message.id))
    # The sender cannot acknowledge on the recipient's behalf either.
    refused(ErrorCode.NOT_FOUND, lambda: spool.messaging.acknowledge("byte", message_id=message.id))


def test_permissions_are_deny_by_default_and_do_not_reveal_agents(spool: Spool) -> None:
    unknown = refused(ErrorCode.FORBIDDEN, lambda: send(spool, "eve", "bit"))
    missing = refused(ErrorCode.FORBIDDEN, lambda: send(spool, "eve", "nobody"))
    assert unknown.message == missing.message
    assert [a.id for a in spool.registry.list_agents("eve").agents] == ["eve"]


def test_cannot_join_a_thread_between_others(spool: Spool) -> None:
    message = send(spool)
    spool.registry.grant("eve", "bit")

    refused(
        ErrorCode.NOT_FOUND,
        lambda: send(spool, "eve", thread_id=message.thread_id),
    )
    refused(ErrorCode.NOT_FOUND, lambda: send(spool, "eve", reply_to=message.id))


def test_idempotency_key_sends_once(spool: Spool) -> None:
    first = send(spool, idempotency_key="k1")
    again = send(spool, idempotency_key="k1")

    assert first.id == again.id
    assert len(spool.messaging.inbox("bit").messages) == 1
    refused(
        ErrorCode.IDEMPOTENCY_CONFLICT,
        lambda: send(spool, body="different", idempotency_key="k1"),
    )


def test_identical_content_is_rejected_within_the_window(spool: Spool, clock: FakeClock) -> None:
    first = send(spool)
    duplicate = refused(ErrorCode.DUPLICATE_CONTENT, lambda: send(spool))
    assert duplicate.details["existing_id"] == first.id

    clock.advance(seconds=61)
    assert send(spool).id != first.id


def test_ping_pong_loops_are_bounded(make_spool: Callable[..., Spool], clock: FakeClock) -> None:
    spool = make_spool(max_thread_messages=4, pair_hourly_limit=3)
    message = send(spool)
    for turn in range(3):
        actor, to = ("bit", "byte") if turn % 2 == 0 else ("byte", "bit")
        message = send(spool, actor, to, f"turn {turn}", reply_to=message.id)

    refused(ErrorCode.LIMIT_EXCEEDED, lambda: send(spool, body="more", reply_to=message.id))
    send(spool, body="new thread")
    refused(ErrorCode.LIMIT_EXCEEDED, lambda: send(spool, body="over the hourly limit"))
    clock.advance(hours=1, seconds=1)
    send(spool, body="an hour later")


def test_identity_bindings_never_overlap(spool: Spool) -> None:
    bind = spool.registry.bind_identity
    bind("byte", "https://id", "user", "client-a")
    bind("byte", "https://id", "user", "client-a")
    bind("bit", "https://id", "user", "client-b")

    refused(ErrorCode.INVALID_STATE, lambda: bind("eve", "https://id", "user", "client-a"))
    refused(ErrorCode.INVALID_STATE, lambda: bind("eve", "https://id", "user", None))
    bind("eve", "https://id", "other", None)
    refused(ErrorCode.INVALID_STATE, lambda: bind("bit", "https://id", "other", "client-c"))
