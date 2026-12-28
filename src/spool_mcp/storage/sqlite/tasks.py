"""Tasks and their history."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from spool_mcp.clock import from_text, to_text
from spool_mcp.models import ACTIVE_STATUSES, HELD_STATUSES, TaskEvent, TaskStatus
from spool_mcp.storage.base import Role
from spool_mcp.storage.records import TaskRecord
from spool_mcp.storage.sqlite.codec import encode, marks, task
from spool_mcp.storage.sqlite.queries import Queries


class TaskQueries(Queries):
    """Tasks and their history."""

    def add_task(self, task: TaskRecord) -> None:
        self._insert("tasks", task.model_dump(exclude={"seq", "content_notice"}))

    def get_task(self, task_id: str) -> TaskRecord | None:
        row = self._one("SELECT * FROM tasks WHERE id = ?", task_id)
        return None if row is None else task(row)

    def update_task(
        self, task_id: str, changes: Mapping[str, Any], *, expected: Sequence[TaskStatus]
    ) -> bool:
        assignments = ",".join(f"{column} = ?" for column in changes)
        params = [encode(column, value) for column, value in changes.items()]
        cursor = self._db.execute(
            f"UPDATE tasks SET {assignments} WHERE id = ? AND status IN ({marks(expected)})",
            [*params, task_id, *(status.value for status in expected)],
        )
        return cursor.rowcount == 1

    def list_tasks(
        self,
        agent_id: str,
        *,
        role: Role,
        status: TaskStatus | None,
        before_seq: int | None,
        limit: int,
    ) -> list[TaskRecord]:
        if role == "assigned":
            clauses, params = ["assignee_id = ?"], list[Any]([agent_id])
        elif role == "created":
            clauses, params = ["creator_id = ?"], [agent_id]
        else:
            clauses, params = ["(assignee_id = ? OR creator_id = ?)"], [agent_id, agent_id]
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if before_seq is not None:
            clauses.append("seq < ?")
            params.append(before_seq)
        sql = f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} ORDER BY seq DESC LIMIT ?"
        return [task(row) for row in self._all(sql, *params, limit)]

    def next_claimable(self, assignee: str, now: datetime) -> TaskRecord | None:
        row = self._one(
            "SELECT t.* FROM tasks t "
            "JOIN agents c ON c.id = t.creator_id AND c.enabled = 1 "
            "JOIN permissions p ON p.from_agent = t.creator_id "
            "  AND p.to_agent = t.assignee_id AND p.can_delegate = 1 "
            "WHERE t.assignee_id = ? AND t.status = ? "
            "  AND (t.deadline IS NULL OR t.deadline > ?) "
            "ORDER BY t.priority DESC, t.seq LIMIT 1",
            assignee,
            TaskStatus.QUEUED.value,
            to_text(now),
        )
        return None if row is None else task(row)

    def _overdue_sql(self, now: datetime) -> tuple[str, list[str]]:
        active = [status.value for status in ACTIVE_STATUSES]
        held = [status.value for status in HELD_STATUSES]
        where = (
            f"(status IN ({marks(active)}) AND deadline <= ?) "
            f"OR (status IN ({marks(held)}) AND lease_expires_at <= ?)"
        )
        return where, [*active, to_text(now), *held, to_text(now)]

    def overdue_tasks(self, now: datetime) -> list[TaskRecord]:
        where, params = self._overdue_sql(now)
        return [task(row) for row in self._all(f"SELECT * FROM tasks WHERE {where}", *params)]

    def has_overdue_tasks(self, now: datetime) -> bool:
        where, params = self._overdue_sql(now)
        return self._one(f"SELECT 1 FROM tasks WHERE {where} LIMIT 1", *params) is not None

    def max_held_depth(self, agent_id: str) -> int | None:
        result: int | None = self._scalar(
            "SELECT MAX(depth) FROM tasks WHERE assignee_id = ? AND status IN (?, ?)",
            agent_id,
            *(status.value for status in HELD_STATUSES),
        )
        return result

    def count_open_tasks(self, creator: str, assignee: str) -> int:
        return int(
            self._scalar(
                "SELECT COUNT(*) FROM tasks WHERE creator_id = ? AND assignee_id = ? "
                "AND status IN (?, ?, ?)",
                creator,
                assignee,
                *(status.value for status in ACTIVE_STATUSES),
            )
        )

    def count_tasks_between(self, creator: str, assignee: str, since: datetime) -> int:
        return int(
            self._scalar(
                "SELECT COUNT(*) FROM tasks WHERE creator_id = ? AND assignee_id = ? "
                "AND created_at > ?",
                creator,
                assignee,
                to_text(since),
            )
        )

    def duplicate_task(self, creator: str, content_hash: str, since: datetime) -> str | None:
        result: str | None = self._scalar(
            "SELECT id FROM tasks WHERE creator_id = ? AND content_hash = ? "
            "AND (status IN (?, ?, ?) OR created_at > ?) LIMIT 1",
            creator,
            content_hash,
            *(status.value for status in ACTIVE_STATUSES),
            to_text(since),
        )
        return result

    def add_task_event(self, task_id: str, event: TaskEvent) -> None:
        self._insert("task_events", {"task_id": task_id, **event.model_dump()})

    def task_events(self, task_id: str, limit: int) -> list[TaskEvent]:
        """The most recent events, oldest first."""
        rows = self._all(
            "SELECT at, agent_id, event, status, progress_percent, note FROM task_events "
            "WHERE task_id = ? ORDER BY seq DESC LIMIT ?",
            task_id,
            limit,
        )
        return [
            TaskEvent.model_validate({**dict(row), "at": from_text(row["at"])})
            for row in reversed(rows)
        ]

    def expired_task_ids(self, before: datetime) -> list[str]:
        active = [status.value for status in ACTIVE_STATUSES]
        rows = self._all(
            f"SELECT id FROM tasks WHERE status NOT IN ({marks(active)}) AND finished_at < ?",
            *active,
            to_text(before),
        )
        return [row["id"] for row in rows]

    def delete_task(self, task_id: str) -> None:
        self._db.execute(
            "UPDATE tasks SET parent_task_id = NULL WHERE parent_task_id = ?", (task_id,)
        )
        self._db.execute("DELETE FROM task_events WHERE task_id = ?", (task_id,))
        self._db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
