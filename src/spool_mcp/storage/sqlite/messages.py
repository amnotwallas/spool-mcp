"""Messages."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from spool_mcp.clock import to_text
from spool_mcp.storage.base import Box
from spool_mcp.storage.records import MessageRecord
from spool_mcp.storage.sqlite.codec import batches, marks, message
from spool_mcp.storage.sqlite.queries import Queries


class MessageQueries(Queries):
    """Messages."""

    def add_message(self, message: MessageRecord) -> None:
        self._insert("messages", message.model_dump(exclude={"seq", "content_notice"}))

    def get_message(self, message_id: str) -> MessageRecord | None:
        row = self._one("SELECT * FROM messages WHERE id = ?", message_id)
        return None if row is None else message(row)

    def list_messages(
        self,
        agent_id: str,
        *,
        box: Box,
        unread_only: bool,
        thread_id: str | None,
        correlation_id: str | None,
        after_seq: int,
        limit: int,
    ) -> list[MessageRecord]:
        clauses = ["seq > ?"]
        params: list[Any] = [after_seq]
        if box == "inbox":
            clauses.append("recipient_id = ?")
            params.append(agent_id)
        elif box == "sent":
            clauses.append("sender_id = ?")
            params.append(agent_id)
        else:
            clauses.append("(recipient_id = ? OR sender_id = ?)")
            params += [agent_id, agent_id]
        if unread_only:
            clauses.append("acknowledged_at IS NULL")
        if thread_id is not None:
            clauses.append("thread_id = ?")
            params.append(thread_id)
        if correlation_id is not None:
            clauses.append("correlation_id = ?")
            params.append(correlation_id)
        sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY seq LIMIT ?"
        return [message(row) for row in self._all(sql, *params, limit)]

    def acknowledge_message(self, message_id: str, at: datetime) -> None:
        self._db.execute(
            "UPDATE messages SET acknowledged_at = ? WHERE id = ? AND acknowledged_at IS NULL",
            (to_text(at), message_id),
        )

    def thread_participants(self, thread_id: str) -> set[str]:
        row = self._one(
            "SELECT sender_id, recipient_id FROM messages WHERE thread_id = ? LIMIT 1", thread_id
        )
        return set() if row is None else {row["sender_id"], row["recipient_id"]}

    def count_thread(self, thread_id: str) -> int:
        return int(self._scalar("SELECT COUNT(*) FROM messages WHERE thread_id = ?", thread_id))

    def count_messages_between(self, sender: str, recipient: str, since: datetime) -> int:
        return int(
            self._scalar(
                "SELECT COUNT(*) FROM messages WHERE sender_id = ? AND recipient_id = ? "
                "AND created_at > ?",
                sender,
                recipient,
                to_text(since),
            )
        )

    def recent_message_with_hash(
        self, sender: str, content_hash: str, since: datetime
    ) -> str | None:
        result: str | None = self._scalar(
            "SELECT id FROM messages WHERE sender_id = ? AND created_at > ? "
            "AND content_hash = ? LIMIT 1",
            sender,
            to_text(since),
            content_hash,
        )
        return result

    def message_ids_for_task(self, task_id: str, agent_id: str, limit: int) -> list[str]:
        rows = self._all(
            "SELECT id FROM messages WHERE task_id = ? AND (sender_id = ? OR recipient_id = ?) "
            "ORDER BY seq LIMIT ?",
            task_id,
            agent_id,
            agent_id,
            limit,
        )
        return [row["id"] for row in rows]

    def message_ids_about(self, task_id: str) -> list[str]:
        return [r["id"] for r in self._all("SELECT id FROM messages WHERE task_id = ?", task_id)]

    def expired_message_ids(self, before: datetime) -> list[str]:
        rows = self._all("SELECT id FROM messages WHERE created_at < ?", to_text(before))
        return [row["id"] for row in rows]

    def delete_messages(self, message_ids: Sequence[str]) -> None:
        ids = [(message_id,) for message_id in message_ids]
        # Replies outlive the message they answer.
        for batch in batches(message_ids):
            self._db.execute(
                f"UPDATE messages SET reply_to = NULL WHERE reply_to IN ({marks(batch)})", batch
            )
        self._db.executemany("DELETE FROM messages WHERE id = ?", ids)
