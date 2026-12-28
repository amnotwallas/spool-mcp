"""Direct messages, threads, the inbox and acknowledgment."""

from datetime import timedelta

from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.models import Message, MessagePage
from spool_mcp.services.support import PAIR_WINDOW, Service, digest, new_id
from spool_mcp.storage import Transaction
from spool_mcp.storage.base import Box
from spool_mcp.storage.records import MessageRecord


def parse_cursor(cursor: str | None) -> int | None:
    if cursor is None:
        return None
    if not (cursor.isascii() and cursor.isdigit() and len(cursor) <= 18):
        raise SpoolError(ErrorCode.INVALID_ARGUMENT, "Invalid cursor")
    return int(cursor)


def _public(record: MessageRecord) -> Message:
    return Message.model_validate(record.model_dump(exclude={"seq", "content_hash"}))


class MessagingService(Service):
    def send(
        self,
        actor: str,
        *,
        recipient_id: str,
        body: str,
        thread_id: str | None = None,
        reply_to: str | None = None,
        correlation_id: str | None = None,
        task_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Message:
        request = {
            "recipient_id": recipient_id,
            "body": body,
            "thread_id": thread_id,
            "reply_to": reply_to,
            "correlation_id": correlation_id,
            "task_id": task_id,
        }
        with self.store.transaction(write=True) as tx:
            message, _ = self.idempotent(
                tx,
                actor,
                "send_message",
                idempotency_key,
                request,
                Message,
                lambda: self._send(
                    tx, actor, recipient_id, body, thread_id, reply_to, correlation_id, task_id
                ),
            )
        return message

    def _send(
        self,
        tx: Transaction,
        actor: str,
        recipient_id: str,
        body: str,
        thread_id: str | None,
        reply_to: str | None,
        correlation_id: str | None,
        task_id: str | None,
    ) -> Message:
        recipient = tx.get_agent(recipient_id)
        permission = tx.get_permission(actor, recipient_id)
        if not (recipient and recipient.enabled and permission and permission.can_message):
            # One answer for unknown and forbidden recipients, so agents cannot be enumerated.
            raise SpoolError(ErrorCode.FORBIDDEN, "You may not send messages to this agent")

        content_hash = digest([recipient_id, body, thread_id, reply_to, task_id])
        message_id = new_id("msg")

        if reply_to is not None:
            parent = tx.get_message(reply_to)
            if parent is None or actor not in (parent.sender_id, parent.recipient_id):
                raise SpoolError(ErrorCode.NOT_FOUND, "Message to reply to was not found")
            other = parent.recipient_id if parent.sender_id == actor else parent.sender_id
            if other != recipient_id:
                raise SpoolError(
                    ErrorCode.INVALID_ARGUMENT, "A reply must go to the other side of the message"
                )
            if thread_id is not None and thread_id != parent.thread_id:
                raise SpoolError(ErrorCode.INVALID_ARGUMENT, "thread_id does not match reply_to")
            thread_id = parent.thread_id
            correlation_id = correlation_id or parent.correlation_id
        elif thread_id is not None:
            if tx.thread_participants(thread_id) != {actor, recipient_id}:
                raise SpoolError(ErrorCode.NOT_FOUND, "Thread was not found")
        else:
            thread_id = new_id("thr")

        if task_id is not None:
            task = tx.get_task(task_id)
            if task is None or {task.creator_id, task.assignee_id} != {actor, recipient_id}:
                raise SpoolError(ErrorCode.NOT_FOUND, "Task was not found")
            correlation_id = correlation_id or task.correlation_id

        now = self.clock()
        settings = self.settings
        window = timedelta(seconds=settings.duplicate_window_seconds)
        duplicate = tx.recent_message_with_hash(actor, content_hash, now - window)
        if duplicate is not None:
            raise SpoolError(
                ErrorCode.DUPLICATE_CONTENT,
                "An identical message was just sent",
                existing_id=duplicate,
            )
        if tx.count_thread(thread_id) >= settings.max_thread_messages:
            raise SpoolError(ErrorCode.LIMIT_EXCEEDED, "This thread has reached its length limit")
        since = now - PAIR_WINDOW
        sent = tx.count_messages_between(actor, recipient_id, since)
        if sent >= settings.pair_hourly_limit:
            raise SpoolError(
                ErrorCode.LIMIT_EXCEEDED, "Hourly message limit for this recipient reached"
            )

        record = MessageRecord(
            id=message_id,
            sender_id=actor,
            recipient_id=recipient_id,
            body=body,
            thread_id=thread_id,
            reply_to=reply_to,
            correlation_id=correlation_id,
            task_id=task_id,
            created_at=now,
            acknowledged_at=None,
            content_hash=content_hash,
        )
        tx.add_message(record)
        self.audit(tx, actor, "send_message", message_id)
        return _public(record)

    def inbox(
        self,
        actor: str,
        *,
        box: Box = "inbox",
        unread_only: bool | None = None,
        thread_id: str | None = None,
        correlation_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> MessagePage:
        after = parse_cursor(cursor) or 0
        with self.store.transaction() as tx:
            records = tx.list_messages(
                actor,
                box=box,
                unread_only=box == "inbox" if unread_only is None else unread_only,
                thread_id=thread_id,
                correlation_id=correlation_id,
                after_seq=after,
                limit=limit + 1,
            )
        page = records[:limit]
        next_cursor = str(page[-1].seq) if len(records) > limit else None
        return MessagePage(messages=[_public(r) for r in page], next_cursor=next_cursor)

    def acknowledge(self, actor: str, *, message_id: str) -> Message:
        with self.store.transaction(write=True) as tx:
            record = tx.get_message(message_id)
            if record is None or record.recipient_id != actor:
                raise SpoolError(ErrorCode.NOT_FOUND, "Message was not found")
            if record.acknowledged_at is None:
                tx.acknowledge_message(message_id, self.clock())
                self.audit(tx, actor, "acknowledge_message", message_id)
                record = tx.get_message(message_id)
                assert record is not None
        return _public(record)
