"""Administrative deletion and retention. Nothing here is reachable over MCP.

Deleting removes content: the row, a task's history and the messages about it, and the copy
kept in idempotency records. The audit trail keeps the deleted IDs, never content, and an
idempotency key stays spent so that a late retry cannot create the item again.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta

from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.models import ACTIVE_STATUSES
from spool_mcp.services.support import Service
from spool_mcp.storage import Transaction


@dataclass(frozen=True)
class Deleted:
    messages: int = 0
    tasks: int = 0


class RetentionService(Service):
    def delete_message(self, message_id: str) -> Deleted:
        with self.store.transaction(write=True) as tx:
            if tx.get_message(message_id) is None:
                raise SpoolError(ErrorCode.NOT_FOUND, "No such message")
            self._delete_messages(tx, [message_id])
        self.store.compact()
        return Deleted(messages=1)

    def delete_task(self, task_id: str, *, force: bool = False) -> Deleted:
        """Delete a task and the messages about it. Subtasks are kept and unlinked."""
        with self.store.transaction(write=True) as tx:
            record = tx.get_task(task_id)
            if record is None:
                raise SpoolError(ErrorCode.NOT_FOUND, "No such task")
            if record.status in ACTIVE_STATUSES and not force:
                raise SpoolError(
                    ErrorCode.INVALID_STATE,
                    f"The task is {record.status.value}; force the deletion to remove it anyway",
                )
            messages = self._delete_task(tx, task_id)
        self.store.compact()
        return Deleted(messages=messages, tasks=1)

    def apply(self) -> Deleted:
        """Delete whatever has outlived the configured retention periods."""
        settings = self.settings
        now = self.clock()
        messages = tasks = 0
        with self.store.transaction(write=True) as tx:
            tx.prune(
                idempotency_before=now - timedelta(hours=settings.idempotency_retention_hours),
                audit_before=now - timedelta(days=settings.audit_retention_days),
            )
            if settings.task_retention_days:
                # Only finished tasks expire: queued and held work is never dropped.
                before = now - timedelta(days=settings.task_retention_days)
                for task_id in tx.expired_task_ids(before):
                    messages += self._delete_task(tx, task_id)
                    tasks += 1
            if settings.message_retention_days:
                before = now - timedelta(days=settings.message_retention_days)
                expired = tx.expired_message_ids(before)
                self._delete_messages(tx, expired)
                messages += len(expired)
        if messages or tasks:
            self.store.compact()
        return Deleted(messages=messages, tasks=tasks)

    def _delete_messages(self, tx: Transaction, message_ids: Sequence[str]) -> None:
        tx.delete_messages(message_ids)
        tx.forget_responses(message_ids)
        for message_id in message_ids:
            self.audit(tx, None, "delete_message", message_id)

    def _delete_task(self, tx: Transaction, task_id: str) -> int:
        related = tx.message_ids_about(task_id)
        self._delete_messages(tx, related)
        tx.delete_task(task_id)
        tx.forget_responses([task_id])
        self.audit(tx, None, "delete_task", task_id)
        return len(related)
