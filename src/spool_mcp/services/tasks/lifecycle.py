"""State transitions and recovery, used by every other task operation."""

import secrets
from typing import Any

from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.models import ACTIVE_STATUSES, HELD_STATUSES, TaskEvent, TaskStatus
from spool_mcp.services.support import Service
from spool_mcp.services.tasks.records import RELEASED, TERMINAL, not_found
from spool_mcp.storage import Transaction
from spool_mcp.storage.records import TaskRecord


class Lifecycle(Service):
    """State transitions and recovery."""

    def sweep(self) -> None:
        """Requeue expired leases and fail overdue tasks.

        Runs before every task operation instead of in a background loop: an expired lease
        only matters once somebody looks at the task.
        """
        with self.store.transaction() as tx:
            if not tx.has_overdue_tasks(self.clock()):
                return
        with self.store.transaction(write=True) as tx:
            now = self.clock()
            for record in tx.overdue_tasks(now):
                if record.deadline is not None and record.deadline <= now:
                    self._terminate(tx, record, None, "deadline_exceeded", "The deadline passed")
                elif record.attempts < record.max_attempts:
                    self._requeue(tx, record, None, "lease_expired", "The worker's lease expired")
                else:
                    self._terminate(tx, record, None, "lease_expired", "The worker's lease expired")
                self.audit(tx, None, "recover_task", record.id)

    def _held(self, tx: Transaction, actor: str, task_id: str, lease_token: str) -> TaskRecord:
        record = tx.get_task(task_id)
        if record is None or record.assignee_id != actor:
            raise not_found()
        if record.status in TERMINAL:
            raise SpoolError(
                ErrorCode.INVALID_STATE,
                f"Task is already {record.status.value}",
                status=record.status.value,
            )
        current = record.lease_token
        if (
            current is None
            or not secrets.compare_digest(current.encode(), lease_token.encode())
            or record.lease_expires_at is None
            or record.lease_expires_at <= self.clock()
        ):
            raise SpoolError(
                ErrorCode.STALE_LEASE, "This lease is no longer held; stop working on the task"
            )
        return record

    def _transition(
        self,
        tx: Transaction,
        task_id: str,
        expected: tuple[TaskStatus, ...],
        changes: dict[str, Any],
    ) -> TaskRecord:
        changes = {**changes, "updated_at": self.clock()}
        if not tx.update_task(task_id, changes, expected=expected):
            raise SpoolError(ErrorCode.INVALID_STATE, "Task changed state; read it again")
        record = tx.get_task(task_id)
        assert record is not None
        return record

    def _requeue(
        self,
        tx: Transaction,
        record: TaskRecord,
        actor: str | None,
        event: str,
        reason: str,
    ) -> TaskRecord:
        updated = self._transition(
            tx,
            record.id,
            HELD_STATUSES,
            {
                "status": TaskStatus.QUEUED,
                "failure_reason": reason,
                "progress_percent": None,
                "progress_note": None,
                "claimed_at": None,
                "started_at": None,
                **RELEASED,
            },
        )
        self._event(tx, updated, actor, event, note=reason)
        return updated

    def _terminate(
        self,
        tx: Transaction,
        record: TaskRecord,
        actor: str | None,
        code: str,
        reason: str,
    ) -> TaskRecord:
        updated = self._transition(
            tx,
            record.id,
            ACTIVE_STATUSES,
            {
                "status": TaskStatus.FAILED,
                "failure_code": code,
                "failure_reason": reason,
                "finished_at": self.clock(),
                **RELEASED,
            },
        )
        self._event(tx, updated, actor, "failed", note=reason)
        return updated

    def _event(
        self,
        tx: Transaction,
        record: TaskRecord,
        actor: str | None,
        event: str,
        progress_percent: int | None = None,
        note: str | None = None,
    ) -> None:
        tx.add_task_event(
            record.id,
            TaskEvent(
                at=self.clock(),
                agent_id=actor,
                event=event,
                status=record.status,
                progress_percent=progress_percent,
                note=note,
            ),
        )
