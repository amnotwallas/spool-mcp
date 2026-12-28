from collections.abc import Callable
from pathlib import Path

from conftest import FakeClock, refused

from spool_mcp.errors import ErrorCode
from spool_mcp.models import TaskResult
from spool_mcp.services import Spool

MARKER = "synthetic-marker-7f3a"


def files(path: Path) -> bytes:
    return b"".join(p.read_bytes() for p in path.parent.glob(f"{path.name}*"))


def test_deleting_a_message_removes_its_content_everywhere(spool: Spool) -> None:
    send = {"recipient_id": "bit", "body": MARKER, "idempotency_key": "k1"}
    message = spool.messaging.send("byte", **send)
    reply = spool.messaging.send("bit", recipient_id="byte", body="ok", reply_to=message.id)
    assert MARKER.encode() in files(spool.settings.db)

    spool.retention.delete_message(message.id)

    assert MARKER.encode() not in files(spool.settings.db)
    (kept,) = spool.messaging.inbox("byte").messages
    assert (kept.id, kept.reply_to, kept.thread_id) == (reply.id, None, message.thread_id)
    # The key stays spent: a late retry must not send the message again.
    refused(ErrorCode.NOT_FOUND, lambda: spool.messaging.send("byte", **send))
    assert spool.messaging.inbox("bit", unread_only=False).messages == []
    entry = spool.registry.audit_log(1)[0]
    assert (entry.action, entry.target_id) == ("delete_message", message.id)
    refused(ErrorCode.NOT_FOUND, lambda: spool.retention.delete_message(message.id))


def test_deleting_a_task_takes_its_history_and_messages(spool: Spool) -> None:
    create = {"assignee_id": "bit", "title": "t", "instructions": MARKER, "idempotency_key": "t1"}
    task = spool.tasks.create("byte", **create)
    spool.messaging.send("byte", recipient_id="bit", body=f"about {MARKER}", task_id=task.id)
    claim = spool.tasks.claim("bit", idempotency_key="c1")
    assert claim.lease_token
    refused(ErrorCode.INVALID_STATE, lambda: spool.retention.delete_task(task.id))
    spool.tasks.update("bit", task_id=task.id, lease_token=claim.lease_token, note=MARKER)
    child = spool.tasks.create("bit", assignee_id="byte", title="child", instructions="kept")

    deleted = spool.retention.delete_task(task.id, force=True)

    assert (deleted.tasks, deleted.messages) == (1, 1)
    assert MARKER.encode() not in files(spool.settings.db)
    refused(ErrorCode.NOT_FOUND, lambda: spool.tasks.get("byte", task_id=task.id))
    assert spool.tasks.get("byte", task_id=child.id).task.parent_task_id is None
    refused(ErrorCode.NOT_FOUND, lambda: spool.tasks.create("byte", **create))
    refused(ErrorCode.NOT_FOUND, lambda: spool.tasks.claim("bit", idempotency_key="c1"))


def test_retention_drops_old_content_but_never_unfinished_work(
    make_spool: Callable[..., Spool], clock: FakeClock
) -> None:
    spool = make_spool(message_retention_days=7, task_retention_days=30)
    spool.messaging.send("byte", recipient_id="bit", body="old, unread")
    open_task = spool.tasks.create("byte", assignee_id="bit", title="open", instructions="x")
    done = spool.tasks.create("byte", assignee_id="bit", title="done", instructions="y")
    claim = spool.tasks.claim("bit", task_id=done.id)
    assert claim.lease_token
    held = {"task_id": done.id, "lease_token": claim.lease_token}
    spool.tasks.update("bit", **held)
    spool.tasks.complete("bit", result=TaskResult(summary="s"), **held)

    clock.advance(days=8)
    recent = spool.messaging.send("byte", recipient_id="bit", body="recent")
    first = spool.retention.apply()
    assert (first.messages, first.tasks) == (1, 0)
    assert [m.id for m in spool.messaging.inbox("bit").messages] == [recent.id]

    clock.advance(days=30)
    assert spool.retention.apply().tasks == 1
    assert [t.id for t in spool.tasks.list("byte").tasks] == [open_task.id]


def test_content_is_kept_unless_retention_is_configured(spool: Spool, clock: FakeClock) -> None:
    spool.messaging.send("byte", recipient_id="bit", body="keep me")
    clock.advance(days=3650)
    assert spool.retention.apply().messages == 0
    assert len(spool.messaging.inbox("bit").messages) == 1
