"""Task delegation and lifecycle tools."""

from datetime import datetime
from typing import Annotated, Any

from fastmcp.tools.base import ToolResult
from pydantic import Field

from spool_mcp.models import (
    ClaimResult,
    Priority,
    Task,
    TaskDetail,
    TaskPage,
    TaskResult,
    TaskStatus,
)
from spool_mcp.server.gateway import Gateway, ToolDecorator
from spool_mcp.server.params import (
    AgentId,
    CorrelationId,
    Cursor,
    IdempotencyKey,
    Identifier,
    LeaseSeconds,
    LeaseToken,
    PageSize,
)
from spool_mcp.services import Spool
from spool_mcp.storage.base import Role


def register(spool: Spool, gateway: Gateway, tool: ToolDecorator) -> None:
    @tool(Task, "tasks:write", title="Create task")
    def create_task(
        assignee_id: AgentId,
        title: Annotated[str, Field(min_length=1, max_length=200)],
        instructions: Annotated[str, Field(min_length=1, max_length=16_000)],
        context: Annotated[
            dict[str, Any] | None, Field(description="JSON object, at most 32 KiB")
        ] = None,
        expected_deliverables: Annotated[
            list[Annotated[str, Field(max_length=500)]] | None, Field(max_length=20)
        ] = None,
        priority: Priority = Priority.NORMAL,
        deadline: Annotated[
            datetime | None, Field(description="ISO 8601 with timezone; the task fails after it")
        ] = None,
        parent_task_id: Annotated[
            str | None, Field(max_length=80, description="Task you hold that this is part of")
        ] = None,
        correlation_id: CorrelationId = None,
        max_attempts: Annotated[int | None, Field(ge=1, le=10)] = None,
        idempotency_key: IdempotencyKey = None,
    ) -> ToolResult:
        """Delegate a task to another agent. It stays queued until that agent claims it."""
        return gateway.call(
            "create_task",
            "tasks:write",
            lambda actor: spool.tasks.create(
                actor,
                assignee_id=assignee_id,
                title=title,
                instructions=instructions,
                context=context,
                expected_deliverables=expected_deliverables,
                priority=priority,
                deadline=deadline,
                parent_task_id=parent_task_id,
                correlation_id=correlation_id,
                max_attempts=max_attempts,
                idempotency_key=idempotency_key,
            ),
        )

    @tool(TaskPage, "tasks:read", title="List tasks", read_only=True)
    def list_tasks(
        role: Annotated[Role, Field(description="assigned to you, or created by you")] = "any",
        status: TaskStatus | None = None,
        limit: PageSize = 20,
        cursor: Cursor = None,
    ) -> ToolResult:
        """List tasks you created or were assigned, newest first. Use get_task for details."""
        return gateway.call(
            "list_tasks",
            "tasks:read",
            lambda actor: spool.tasks.list(
                actor, role=role, status=status, limit=limit, cursor=cursor
            ),
        )

    @tool(ClaimResult, "tasks:write", title="Claim task")
    def claim_task(
        task_id: Annotated[
            str | None, Field(max_length=80, description="Omit to take the most urgent one")
        ] = None,
        lease_seconds: LeaseSeconds = None,
        idempotency_key: IdempotencyKey = None,
    ) -> ToolResult:
        """Atomically take one queued task assigned to you. Returns claimed=false when there
        is none. Keep the lease_token; you need it to report progress and results."""
        return gateway.call(
            "claim_task",
            "tasks:write",
            lambda actor: spool.tasks.claim(
                actor,
                task_id=task_id,
                lease_seconds=lease_seconds,
                idempotency_key=idempotency_key,
            ),
        )

    @tool(Task, "tasks:write", title="Report progress")
    def update_task(
        task_id: Identifier,
        lease_token: LeaseToken,
        progress_percent: Annotated[int | None, Field(ge=0, le=100)] = None,
        note: Annotated[str | None, Field(max_length=2_000)] = None,
        lease_seconds: LeaseSeconds = None,
        idempotency_key: IdempotencyKey = None,
    ) -> ToolResult:
        """Start a claimed task or report progress on it. Every call renews the lease."""
        return gateway.call(
            "update_task",
            "tasks:write",
            lambda actor: spool.tasks.update(
                actor,
                task_id=task_id,
                lease_token=lease_token,
                progress_percent=progress_percent,
                note=note,
                lease_seconds=lease_seconds,
                idempotency_key=idempotency_key,
            ),
        )

    @tool(Task, "tasks:write", title="Complete task")
    def complete_task(
        task_id: Identifier,
        lease_token: LeaseToken,
        result: TaskResult,
        idempotency_key: IdempotencyKey = None,
    ) -> ToolResult:
        """Finish an in-progress task with a structured result."""
        return gateway.call(
            "complete_task",
            "tasks:write",
            lambda actor: spool.tasks.complete(
                actor,
                task_id=task_id,
                lease_token=lease_token,
                result=result,
                idempotency_key=idempotency_key,
            ),
        )

    @tool(Task, "tasks:write", title="Fail task")
    def fail_task(
        task_id: Identifier,
        lease_token: LeaseToken,
        reason: Annotated[str, Field(min_length=1, max_length=2_000)],
        retryable: Annotated[
            bool, Field(description="Requeue if attempts remain, instead of failing")
        ] = False,
        idempotency_key: IdempotencyKey = None,
    ) -> ToolResult:
        """Give up on a task you hold, saying why."""
        return gateway.call(
            "fail_task",
            "tasks:write",
            lambda actor: spool.tasks.fail(
                actor,
                task_id=task_id,
                lease_token=lease_token,
                reason=reason,
                retryable=retryable,
                idempotency_key=idempotency_key,
            ),
        )

    @tool(Task, "tasks:write", title="Cancel task", destructive=True, idempotent=True)
    def cancel_task(
        task_id: Identifier,
        reason: Annotated[str | None, Field(max_length=2_000)] = None,
    ) -> ToolResult:
        """Cancel an unfinished task you created. A worker holding it can no longer report."""
        return gateway.call(
            "cancel_task",
            "tasks:write",
            lambda actor: spool.tasks.cancel(actor, task_id=task_id, reason=reason),
        )

    @tool(TaskDetail, "tasks:read", title="Get task", read_only=True)
    def get_task(task_id: Identifier) -> ToolResult:
        """Read a task you created or were assigned: status, result, history and the IDs of
        related messages."""
        return gateway.call(
            "get_task", "tasks:read", lambda actor: spool.tasks.get(actor, task_id=task_id)
        )
