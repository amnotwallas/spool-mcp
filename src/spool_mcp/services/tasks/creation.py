"""Delegating a task."""

from datetime import datetime, timedelta
from typing import Any

from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.models import HELD_STATUSES, Priority, Task, TaskStatus
from spool_mcp.services.support import PAIR_WINDOW, check_size, digest, new_id
from spool_mcp.services.tasks.lifecycle import Lifecycle
from spool_mcp.services.tasks.records import MAX_CONTEXT_BYTES, public_task
from spool_mcp.storage import Transaction
from spool_mcp.storage.records import TaskRecord


class Creation(Lifecycle):
    """Delegating a task."""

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
