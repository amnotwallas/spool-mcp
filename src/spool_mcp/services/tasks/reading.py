"""Listing and reading tasks."""

from spool_mcp.models import TaskDetail, TaskPage, TaskStatus
from spool_mcp.services.messaging import parse_cursor
from spool_mcp.services.tasks.lifecycle import Lifecycle
from spool_mcp.services.tasks.records import (
    MAX_EVENTS_RETURNED,
    MAX_MESSAGE_IDS_RETURNED,
    not_found,
    public_task,
    summary,
)
from spool_mcp.storage.base import Role


class Reading(Lifecycle):
    """Listing and reading tasks."""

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
        return TaskPage(tasks=[summary(r) for r in page], next_cursor=next_cursor)

    def get(self, actor: str, *, task_id: str) -> TaskDetail:
        self.sweep()
        with self.store.transaction() as tx:
            record = tx.get_task(task_id)
            if record is None or actor not in (record.creator_id, record.assignee_id):
                raise not_found()
            return TaskDetail(
                task=public_task(record),
                events=tx.task_events(task_id, MAX_EVENTS_RETURNED),
                message_ids=tx.message_ids_for_task(task_id, actor, MAX_MESSAGE_IDS_RETURNED),
            )
