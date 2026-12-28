"""Task delegation, the claim/lease lifecycle and recovery.

Delivery is at-least-once: an expired lease returns a task to the queue, so a worker that
is slow or partitioned may run a task that another worker later runs again. The lease
token fences writes from the earlier attempt, but it cannot undo that attempt's side effects.
"""

import secrets
from datetime import datetime, timedelta
from typing import Any

from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.models import (
    ACTIVE_STATUSES,
    HELD_STATUSES,
    ClaimResult,
    Priority,
    Task,
    TaskDetail,
    TaskEvent,
    TaskPage,
    TaskResult,
    TaskStatus,
    TaskSummary,
)
from spool_mcp.services.messaging import parse_cursor
from spool_mcp.services.support import PAIR_WINDOW, Service, check_size, digest, new_id
from spool_mcp.storage import Transaction
from spool_mcp.storage.base import Role
from spool_mcp.storage.records import TaskRecord

MAX_CONTEXT_BYTES = 32_768
MAX_RESULT_BYTES = 65_536
MAX_EVENTS_RETURNED = 100
MAX_MESSAGE_IDS_RETURNED = 100

_TERMINAL = (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)
_RELEASED: dict[str, Any] = {"lease_token": None, "lease_expires_at": None}


def public_task(record: TaskRecord) -> Task:
    return Task.model_validate(record.model_dump(include=set(Task.model_fields)))


def _summary(record: TaskRecord) -> TaskSummary:
    return TaskSummary.model_validate(record.model_dump(include=set(TaskSummary.model_fields)))


def _not_found() -> SpoolError:
    return SpoolError(ErrorCode.NOT_FOUND, "Task was not found")


class TaskService(Service):
    # Creation

    def create(
        self,
        actor: str,
        *,
        assignee_id: str,
        title: str,
        instructions: str,
        context: dict[str, Any] | None = None,
        expected_deliverables: list[str] | None = None,
        priority: Priority = Priority.NORMAL,
        deadline: datetime | None = None,
        parent_task_id: str | None = None,
        correlation_id: str | None = None,
        max_attempts: int | None = None,
        idempotency_key: str | None = None,
    ) -> Task:
        context = context or {}
        deliverables = expected_deliverables or []
        check_size("context", context, MAX_CONTEXT_BYTES)
        if deadline is not None and deadline.tzinfo is None:
            raise SpoolError(ErrorCode.INVALID_ARGUMENT, "deadline must include a timezone")
        request = {
            "assignee_id": assignee_id,
            "title": title,
            "instructions": instructions,
            "context": context,
            "expected_deliverables": deliverables,
            "priority": priority,
            "deadline": deadline,
            "parent_task_id": parent_task_id,
            "correlation_id": correlation_id,
            "max_attempts": max_attempts,
        }
        self.sweep()
        with self.store.transaction(write=True) as tx:
            task, _ = self.idempotent(
                tx,
                actor,
                "create_task",
                idempotency_key,
                request,
                Task,
                lambda: self._create(tx, actor, request),
            )
        return task

    def _create(self, tx: Transaction, actor: str, request: dict[str, Any]) -> Task:
        settings = self.settings
        assignee_id: str = request["assignee_id"]
        assignee = tx.get_agent(assignee_id)
        permission = tx.get_permission(actor, assignee_id)
        if not (assignee and assignee.enabled and permission and permission.can_delegate):
            raise SpoolError(ErrorCode.FORBIDDEN, "You may not delegate tasks to this agent")
        if not assignee.accepting_work:
            raise SpoolError(ErrorCode.INVALID_STATE, "This agent is not accepting new tasks")

        now = self.clock()
        deadline: datetime | None = request["deadline"]
        if deadline is not None and deadline <= now:
            raise SpoolError(ErrorCode.INVALID_ARGUMENT, "deadline must be in the future")

        parent_id: str | None = request["parent_task_id"]
        depth_above = -1
        if parent_id is not None:
            parent = tx.get_task(parent_id)
            if parent is None or parent.assignee_id != actor:
                raise SpoolError(ErrorCode.NOT_FOUND, "Parent task was not found")
            if parent.status not in HELD_STATUSES:
                raise SpoolError(ErrorCode.INVALID_STATE, "Parent task is not being worked on")
            depth_above = parent.depth
        # A task created while holding another counts as its child even when the caller
        # omits parent_task_id, so depth cannot be reset by leaving the field out.
        held = tx.max_held_depth(actor)
        depth = max(depth_above, -1 if held is None else held) + 1
        if depth > settings.max_delegation_depth:
            raise SpoolError(
                ErrorCode.DEPTH_EXCEEDED,
                "Delegation depth limit reached",
                max_depth=settings.max_delegation_depth,
            )

        content_hash = digest(
            [
                assignee_id,
                request["title"],
                request["instructions"],
                request["context"],
                request["expected_deliverables"],
                parent_id,
            ]
        )
        window = timedelta(seconds=settings.duplicate_window_seconds)
        duplicate = tx.duplicate_task(actor, content_hash, now - window)
        if duplicate is not None:
            raise SpoolError(
                ErrorCode.DUPLICATE_CONTENT,
                "An identical task is already open or was just created",
                existing_id=duplicate,
            )
        if tx.count_open_tasks(actor, assignee_id) >= settings.max_open_tasks_per_pair:
            raise SpoolError(ErrorCode.LIMIT_EXCEEDED, "Too many open tasks for this agent")
        if tx.count_tasks_between(actor, assignee_id, now - PAIR_WINDOW) >= (
            settings.pair_hourly_limit
        ):
            raise SpoolError(ErrorCode.LIMIT_EXCEEDED, "Hourly task limit for this agent reached")

        task_id = new_id("task")
        record = TaskRecord(
            id=task_id,
            creator_id=actor,
            assignee_id=assignee_id,
            title=request["title"],
            instructions=request["instructions"],
            context=request["context"],
            expected_deliverables=request["expected_deliverables"],
            priority=request["priority"],
            deadline=deadline,
            status=TaskStatus.QUEUED,
            parent_task_id=parent_id,
            depth=depth,
            correlation_id=request["correlation_id"] or new_id("corr"),
            attempts=0,
            max_attempts=request["max_attempts"] or settings.default_max_attempts,
            progress_percent=None,
            progress_note=None,
            result=None,
            failure_code=None,
            failure_reason=None,
            cancel_reason=None,
            lease_expires_at=None,
            claimed_at=None,
            started_at=None,
            finished_at=None,
            created_at=now,
            updated_at=now,
            content_hash=content_hash,
        )
        tx.add_task(record)
        self._event(tx, record, actor, "created")
        self.audit(tx, actor, "create_task", task_id)
        return public_task(record)

    # Queries

    def list(
        self,
        actor: str,
        *,
        role: Role = "any",
        status: TaskStatus | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TaskPage:
        before = parse_cursor(cursor)
        self.sweep()
        with self.store.transaction() as tx:
            records = tx.list_tasks(
                actor, role=role, status=status, before_seq=before, limit=limit + 1
            )
        page = records[:limit]
        next_cursor = str(page[-1].seq) if len(records) > limit else None
        return TaskPage(tasks=[_summary(r) for r in page], next_cursor=next_cursor)

    def get(self, actor: str, *, task_id: str) -> TaskDetail:
        self.sweep()
        with self.store.transaction() as tx:
            record = tx.get_task(task_id)
            if record is None or actor not in (record.creator_id, record.assignee_id):
                raise _not_found()
            return TaskDetail(
                task=public_task(record),
                events=tx.task_events(task_id, MAX_EVENTS_RETURNED),
                message_ids=tx.message_ids_for_task(task_id, actor, MAX_MESSAGE_IDS_RETURNED),
            )

    # Worker operations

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
                raise _not_found()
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
                    **_RELEASED,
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
                raise _not_found()
            if record.creator_id != actor:
                raise SpoolError(ErrorCode.FORBIDDEN, "Only the creator can cancel a task")
            if record.status is TaskStatus.CANCELLED:
                return public_task(record)
            if record.status in _TERMINAL:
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
                    **_RELEASED,
                },
            )
            self._event(tx, updated, actor, "cancelled", note=reason)
            self.audit(tx, actor, "cancel_task", task_id)
            return public_task(updated)

    # Recovery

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

    # Internals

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

    def _held(self, tx: Transaction, actor: str, task_id: str, lease_token: str) -> TaskRecord:
        record = tx.get_task(task_id)
        if record is None or record.assignee_id != actor:
            raise _not_found()
        if record.status in _TERMINAL:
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
                **_RELEASED,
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
                **_RELEASED,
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
