"""Claiming, progressing, finishing and cancelling a task."""

import secrets
from datetime import timedelta
from typing import Any

from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.models import (
    ACTIVE_STATUSES,
    HELD_STATUSES,
    ClaimResult,
    Task,
    TaskResult,
    TaskStatus,
)
from spool_mcp.services.support import check_size
from spool_mcp.services.tasks.lifecycle import Lifecycle
from spool_mcp.services.tasks.records import (
    MAX_RESULT_BYTES,
    RELEASED,
    TERMINAL,
    not_found,
    public_task,
)
from spool_mcp.storage import Transaction


class Working(Lifecycle):
    """Claiming, progressing, finishing and cancelling."""

    def claim(
        self,
        actor: str,
        *,
        task_id: str | None = None,
        lease_seconds: int | None = None,
        idempotency_key: str | None = None,
    ) -> ClaimResult:
        lease = self._lease(lease_seconds)
        request = {"task_id": task_id, "lease_seconds": lease_seconds}
        self.sweep()
        with self.store.transaction(write=True) as tx:
            result, replayed = self.idempotent(
                tx,
                actor,
                "claim_task",
                idempotency_key,
                request,
                ClaimResult,
                lambda: self._claim(tx, actor, task_id, lease),
                should_store=lambda claim: claim.claimed,
            )
            if replayed and result.task is not None:
                current = tx.get_task(result.task.id)
                if current is None or current.lease_token != result.lease_token:
                    raise SpoolError(
                        ErrorCode.STALE_LEASE, "The claim made with this key is no longer held"
                    )
        return result

    def _claim(
        self, tx: Transaction, actor: str, task_id: str | None, lease: timedelta
    ) -> ClaimResult:
        now = self.clock()
        if task_id is None:
            record = tx.next_claimable(actor, now)
            if record is None:
                return ClaimResult(claimed=False)
        else:
            record = tx.get_task(task_id)
            if record is None or record.assignee_id != actor:
                raise not_found()
            if record.status is not TaskStatus.QUEUED:
                raise SpoolError(
                    ErrorCode.INVALID_STATE,
                    "Only a queued task can be claimed",
                    status=record.status.value,
                )
            creator = tx.get_agent(record.creator_id)
            permission = tx.get_permission(record.creator_id, actor)
            if not (creator and creator.enabled and permission and permission.can_delegate):
                raise SpoolError(
                    ErrorCode.FORBIDDEN, "The creator may no longer delegate tasks to you"
                )
        token = secrets.token_urlsafe(24)
        claimed = self._transition(
            tx,
            record.id,
            (TaskStatus.QUEUED,),
            {
                "status": TaskStatus.CLAIMED,
                "attempts": record.attempts + 1,
                "lease_token": token,
                "lease_expires_at": now + lease,
                "claimed_at": now,
            },
        )
        self._event(tx, claimed, actor, "claimed")
        self.audit(tx, actor, "claim_task", record.id)
        return ClaimResult(claimed=True, task=public_task(claimed), lease_token=token)

    def update(
        self,
        actor: str,
        *,
        task_id: str,
        lease_token: str,
        progress_percent: int | None = None,
        note: str | None = None,
        lease_seconds: int | None = None,
        idempotency_key: str | None = None,
    ) -> Task:
        lease = self._lease(lease_seconds)
        request = {
            "task_id": task_id,
            "lease_token": lease_token,
            "progress_percent": progress_percent,
            "note": note,
            "lease_seconds": lease_seconds,
        }

        def action(tx: Transaction) -> Task:
            record = self._held(tx, actor, task_id, lease_token)
            now = self.clock()
            starting = record.status is TaskStatus.CLAIMED
            changes: dict[str, Any] = {
                "status": TaskStatus.IN_PROGRESS,
                "lease_expires_at": now + lease,
            }
            if starting:
                changes["started_at"] = now
            if progress_percent is not None:
                changes["progress_percent"] = progress_percent
            if note is not None:
                changes["progress_note"] = note
            updated = self._transition(tx, task_id, HELD_STATUSES, changes)
            # A bare heartbeat only extends the lease and leaves no history.
            if starting or progress_percent is not None or note is not None:
                event = "started" if starting else "progress"
                self._event(tx, updated, actor, event, progress_percent, note)
                self.audit(tx, actor, "update_task", task_id)
            return public_task(updated)

        return self._worker_write(actor, "update_task", idempotency_key, request, action)

    def complete(
        self,
        actor: str,
        *,
        task_id: str,
        lease_token: str,
        result: TaskResult,
        idempotency_key: str | None = None,
    ) -> Task:
        payload = result.model_dump(mode="json")
        check_size("result", payload, MAX_RESULT_BYTES)
        request = {"task_id": task_id, "lease_token": lease_token, "result": payload}

        def action(tx: Transaction) -> Task:
            record = self._held(tx, actor, task_id, lease_token)
            if record.status is not TaskStatus.IN_PROGRESS:
                raise SpoolError(
                    ErrorCode.INVALID_STATE,
                    "Call update_task to start the task before completing it",
                    status=record.status.value,
                )
            updated = self._transition(
                tx,
                task_id,
                (TaskStatus.IN_PROGRESS,),
                {
                    "status": TaskStatus.COMPLETED,
                    "result": payload,
                    "progress_percent": 100,
                    "failure_reason": None,
                    "finished_at": self.clock(),
                    **RELEASED,
                },
            )
            self._event(tx, updated, actor, "completed", 100)
            self.audit(tx, actor, "complete_task", task_id)
            return public_task(updated)

        return self._worker_write(actor, "complete_task", idempotency_key, request, action)

    def fail(
        self,
        actor: str,
        *,
        task_id: str,
        lease_token: str,
        reason: str,
        retryable: bool = False,
        idempotency_key: str | None = None,
    ) -> Task:
        request = {
            "task_id": task_id,
            "lease_token": lease_token,
            "reason": reason,
            "retryable": retryable,
        }

        def action(tx: Transaction) -> Task:
            record = self._held(tx, actor, task_id, lease_token)
            if retryable and record.attempts < record.max_attempts:
                updated = self._requeue(tx, record, actor, "failed_retrying", reason)
            else:
                code = "retries_exhausted" if retryable else "worker_failed"
                updated = self._terminate(tx, record, actor, code, reason)
            self.audit(tx, actor, "fail_task", task_id)
            return public_task(updated)

        return self._worker_write(actor, "fail_task", idempotency_key, request, action)

    def cancel(self, actor: str, *, task_id: str, reason: str | None = None) -> Task:
        self.sweep()
        with self.store.transaction(write=True) as tx:
            record = tx.get_task(task_id)
            if record is None or actor not in (record.creator_id, record.assignee_id):
                raise not_found()
            if record.creator_id != actor:
                raise SpoolError(ErrorCode.FORBIDDEN, "Only the creator can cancel a task")
            if record.status is TaskStatus.CANCELLED:
                return public_task(record)
            if record.status in TERMINAL:
                raise SpoolError(
                    ErrorCode.INVALID_STATE,
                    "A finished task cannot be cancelled",
                    status=record.status.value,
                )
            updated = self._transition(
                tx,
                task_id,
                ACTIVE_STATUSES,
                {
                    "status": TaskStatus.CANCELLED,
                    "cancel_reason": reason,
                    "finished_at": self.clock(),
                    **RELEASED,
                },
            )
            self._event(tx, updated, actor, "cancelled", note=reason)
            self.audit(tx, actor, "cancel_task", task_id)
            return public_task(updated)

    def _lease(self, seconds: int | None) -> timedelta:
        settings = self.settings
        if seconds is None:
            return timedelta(seconds=settings.lease_seconds)
        if not settings.min_lease_seconds <= seconds <= settings.max_lease_seconds:
            raise SpoolError(
                ErrorCode.INVALID_ARGUMENT,
                f"lease_seconds must be between {settings.min_lease_seconds} "
                f"and {settings.max_lease_seconds}",
            )
        return timedelta(seconds=seconds)

    def _worker_write(
        self,
        actor: str,
        operation: str,
        key: str | None,
        request: dict[str, Any],
        action: Any,
    ) -> Task:
        self.sweep()
        with self.store.transaction(write=True) as tx:
            task, _ = self.idempotent(tx, actor, operation, key, request, Task, lambda: action(tx))
        return task
