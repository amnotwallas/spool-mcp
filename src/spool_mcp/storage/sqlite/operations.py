"""Idempotency records, audit, pruning and metrics."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from spool_mcp.clock import from_text, to_text
from spool_mcp.models import AuditEntry
from spool_mcp.storage.records import IdempotencyRecord
from spool_mcp.storage.sqlite.codec import batches, marks
from spool_mcp.storage.sqlite.queries import Queries


class OperationQueries(Queries):
    """Idempotency records, audit, pruning and metrics."""

    def get_idempotency(self, agent_id: str, operation: str, key: str) -> IdempotencyRecord | None:
        row = self._one(
            "SELECT request_hash, response, created_at FROM idempotency "
            "WHERE agent_id = ? AND operation = ? AND key = ?",
            agent_id,
            operation,
            key,
        )
        if row is None:
            return None
        return IdempotencyRecord(row["request_hash"], row["response"], from_text(row["created_at"]))

    def put_idempotency(
        self, agent_id: str, operation: str, key: str, record: IdempotencyRecord
    ) -> None:
        self._insert(
            "idempotency",
            {
                "agent_id": agent_id,
                "operation": operation,
                "key": key,
                "request_hash": record.request_hash,
                "response": record.response,
                "created_at": record.created_at,
            },
        )

    def forget_responses(self, item_ids: Sequence[str]) -> None:
        for batch in batches(item_ids):
            # A response is a message, a task or a claim result wrapping a task.
            self._db.execute(
                "UPDATE idempotency SET response = '' WHERE CASE WHEN response = '' THEN 0 ELSE "
                f"json_extract(response, '$.id') IN ({marks(batch)}) "
                f"OR json_extract(response, '$.task.id') IN ({marks(batch)}) END",
                [*batch, *batch],
            )

    def add_audit(self, entry: AuditEntry) -> None:
        self._insert("audit", entry.model_dump())

    def list_audit(self, limit: int) -> list[AuditEntry]:
        rows = self._all(
            "SELECT at, agent_id, action, target_id, outcome FROM audit ORDER BY seq DESC LIMIT ?",
            limit,
        )
        return [
            AuditEntry.model_validate({**dict(row), "at": from_text(row["at"])}) for row in rows
        ]

    def prune(self, *, idempotency_before: datetime, audit_before: datetime) -> None:
        self._db.execute(
            "DELETE FROM idempotency WHERE created_at < ?", (to_text(idempotency_before),)
        )
        self._db.execute("DELETE FROM audit WHERE at < ?", (to_text(audit_before),))

    def metrics(self) -> dict[str, Any]:
        def grouped(sql: str) -> dict[str, int]:
            return {row[0]: row[1] for row in self._all(sql)}

        return {
            "agents": self._scalar("SELECT COUNT(*) FROM agents"),
            "messages_total": self._scalar("SELECT COUNT(*) FROM messages"),
            "messages_unacknowledged": self._scalar(
                "SELECT COUNT(*) FROM messages WHERE acknowledged_at IS NULL"
            ),
            "tasks_by_status": grouped("SELECT status, COUNT(*) FROM tasks GROUP BY status"),
            "task_failures_by_code": grouped(
                "SELECT failure_code, COUNT(*) FROM tasks WHERE status = 'failed' "
                "GROUP BY failure_code"
            ),
            "tasks_retried": self._scalar("SELECT COUNT(*) FROM tasks WHERE attempts > 1"),
            "average_completion_seconds": self._scalar(
                "SELECT ROUND(AVG((julianday(finished_at) - julianday(created_at)) * 86400), 3) "
                "FROM tasks WHERE status = 'completed'"
            ),
            "rejected_operations": grouped(
                "SELECT outcome, COUNT(*) FROM audit WHERE outcome != 'ok' GROUP BY outcome"
            ),
        }
