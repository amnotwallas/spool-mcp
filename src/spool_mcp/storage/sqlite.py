"""SQLite implementation in WAL mode, one short-lived connection per transaction."""

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from spool_mcp.clock import from_text, to_text
from spool_mcp.models import (
    ACTIVE_STATUSES,
    HELD_STATUSES,
    PRIORITY_RANK,
    Agent,
    AuditEntry,
    Permission,
    Priority,
    TaskEvent,
    TaskStatus,
)
from spool_mcp.storage.base import Box, Role
from spool_mcp.storage.records import IdempotencyRecord, MessageRecord, TaskRecord

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE agents (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    capabilities TEXT NOT NULL,
    scopes TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    accepting_work INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_seen_at TEXT
);
CREATE TABLE tokens (
    token_hash TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    created_at TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT
);
CREATE TABLE identities (
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    client_id TEXT NOT NULL,  -- empty string: any client of this subject
    agent_id TEXT NOT NULL REFERENCES agents(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY (issuer, subject, client_id)
);
CREATE TABLE permissions (
    from_agent TEXT NOT NULL REFERENCES agents(id),
    to_agent TEXT NOT NULL REFERENCES agents(id),
    can_message INTEGER NOT NULL,
    can_delegate INTEGER NOT NULL,
    PRIMARY KEY (from_agent, to_agent)
);
CREATE TABLE tasks (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    creator_id TEXT NOT NULL REFERENCES agents(id),
    assignee_id TEXT NOT NULL REFERENCES agents(id),
    title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    context TEXT NOT NULL,
    expected_deliverables TEXT NOT NULL,
    priority INTEGER NOT NULL,
    deadline TEXT,
    status TEXT NOT NULL,
    parent_task_id TEXT REFERENCES tasks(id),
    depth INTEGER NOT NULL,
    correlation_id TEXT,
    attempts INTEGER NOT NULL,
    max_attempts INTEGER NOT NULL,
    lease_token TEXT,
    lease_expires_at TEXT,
    progress_percent INTEGER,
    progress_note TEXT,
    result TEXT,
    failure_code TEXT,
    failure_reason TEXT,
    cancel_reason TEXT,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    claimed_at TEXT,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX tasks_queue ON tasks(assignee_id, status, priority DESC, seq);
CREATE INDEX tasks_creator ON tasks(creator_id, seq);
CREATE INDEX tasks_lease ON tasks(status, lease_expires_at);
CREATE TABLE task_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    at TEXT NOT NULL,
    agent_id TEXT,
    event TEXT NOT NULL,
    status TEXT NOT NULL,
    progress_percent INTEGER,
    note TEXT
);
CREATE INDEX task_events_task ON task_events(task_id, seq);
CREATE TABLE messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    sender_id TEXT NOT NULL REFERENCES agents(id),
    recipient_id TEXT NOT NULL REFERENCES agents(id),
    body TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    reply_to TEXT REFERENCES messages(id),
    correlation_id TEXT,
    task_id TEXT REFERENCES tasks(id),
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    acknowledged_at TEXT
);
CREATE INDEX messages_recipient ON messages(recipient_id, acknowledged_at, seq);
CREATE INDEX messages_sender ON messages(sender_id, created_at);
CREATE INDEX messages_thread ON messages(thread_id, seq);
CREATE INDEX messages_task ON messages(task_id, seq);
CREATE TABLE idempotency (
    agent_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (agent_id, operation, key)
);
CREATE TABLE audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    agent_id TEXT,
    action TEXT NOT NULL,
    target_id TEXT,
    outcome TEXT NOT NULL
);
"""

_TIME_FIELDS = frozenset(
    {
        "created_at",
        "updated_at",
        "claimed_at",
        "started_at",
        "finished_at",
        "deadline",
        "lease_expires_at",
        "acknowledged_at",
        "last_seen_at",
    }
)


def _encode(column: str, value: Any) -> Any:
    if value is None:
        return None
    if column == "priority":
        return PRIORITY_RANK[Priority(value)]
    if isinstance(value, datetime):
        return to_text(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


def _decode_times(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    for key in _TIME_FIELDS & data.keys():
        if data[key] is not None:
            data[key] = from_text(data[key])
    return data


def _agent(row: sqlite3.Row) -> Agent:
    data = _decode_times(row)
    data["capabilities"] = json.loads(data["capabilities"])
    data["scopes"] = json.loads(data["scopes"])
    return Agent.model_validate(data)


def _message(row: sqlite3.Row) -> MessageRecord:
    return MessageRecord.model_validate(_decode_times(row))


_PRIORITIES = {rank: priority for priority, rank in PRIORITY_RANK.items()}


def _task(row: sqlite3.Row) -> TaskRecord:
    data = _decode_times(row)
    data["priority"] = _PRIORITIES[data["priority"]]
    data["context"] = json.loads(data["context"])
    data["expected_deliverables"] = json.loads(data["expected_deliverables"])
    if data["result"] is not None:
        data["result"] = json.loads(data["result"])
    return TaskRecord.model_validate(data)


def _marks(values: Sequence[Any]) -> str:
    return ",".join("?" * len(values))


class SQLiteTransaction:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._db = connection

    def _one(self, sql: str, *params: Any) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self._db.execute(sql, params).fetchone()
        return row

    def _all(self, sql: str, *params: Any) -> list[sqlite3.Row]:
        return self._db.execute(sql, params).fetchall()

    def _scalar(self, sql: str, *params: Any) -> Any:
        row = self._one(sql, *params)
        return None if row is None else row[0]

    def _insert(self, table: str, values: Mapping[str, Any]) -> None:
        # Table and column names come from this module and the models, never from callers.
        encoded = [_encode(column, value) for column, value in values.items()]
        self._db.execute(
            f"INSERT INTO {table} ({','.join(values)}) VALUES ({_marks(encoded)})", encoded
        )

    # Agents, credentials and permissions

    def get_agent(self, agent_id: str) -> Agent | None:
        row = self._one("SELECT * FROM agents WHERE id = ?", agent_id)
        return None if row is None else _agent(row)

    def list_agents(self) -> list[Agent]:
        return [_agent(row) for row in self._all("SELECT * FROM agents ORDER BY id")]

    def add_agent(self, agent: Agent) -> None:
        self._insert("agents", agent.model_dump())

    def update_agent(self, agent_id: str, changes: Mapping[str, Any]) -> bool:
        assignments = ",".join(f"{column} = ?" for column in changes)
        params = [_encode(column, value) for column, value in changes.items()]
        cursor = self._db.execute(
            f"UPDATE agents SET {assignments} WHERE id = ?", [*params, agent_id]
        )
        return cursor.rowcount == 1

    def add_token(
        self, token_hash: str, agent_id: str, created_at: datetime, expires_at: datetime | None
    ) -> None:
        self._insert(
            "tokens",
            {
                "token_hash": token_hash,
                "agent_id": agent_id,
                "created_at": created_at,
                "expires_at": expires_at,
            },
        )

    def agent_for_token(self, token_hash: str, now: datetime) -> str | None:
        result: str | None = self._scalar(
            "SELECT agent_id FROM tokens WHERE token_hash = ? AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?)",
            token_hash,
            to_text(now),
        )
        return result

    def revoke_tokens(self, agent_id: str, now: datetime) -> int:
        return self._db.execute(
            "UPDATE tokens SET revoked_at = ? WHERE agent_id = ? AND revoked_at IS NULL",
            (to_text(now), agent_id),
        ).rowcount

    def bind_identity(
        self, issuer: str, subject: str, client_id: str | None, agent_id: str, at: datetime
    ) -> None:
        self._insert(
            "identities",
            {
                "issuer": issuer,
                "subject": subject,
                "client_id": client_id or "",
                "agent_id": agent_id,
                "created_at": at,
            },
        )

    def bindings_for_subject(self, issuer: str, subject: str) -> list[tuple[str | None, str]]:
        rows = self._all(
            "SELECT client_id, agent_id FROM identities WHERE issuer = ? AND subject = ?",
            issuer,
            subject,
        )
        return [(row["client_id"] or None, row["agent_id"]) for row in rows]

    def agent_for_identity(self, issuer: str, subject: str, client_id: str | None) -> str | None:
        result: str | None = self._scalar(
            "SELECT agent_id FROM identities WHERE issuer = ? AND subject = ? "
            "AND client_id IN (?, '')",
            issuer,
            subject,
            client_id or "",
        )
        return result

    def unbind_identities(self, agent_id: str) -> int:
        return self._db.execute("DELETE FROM identities WHERE agent_id = ?", (agent_id,)).rowcount

    def get_permission(self, from_agent: str, to_agent: str) -> Permission | None:
        row = self._one(
            "SELECT * FROM permissions WHERE from_agent = ? AND to_agent = ?", from_agent, to_agent
        )
        return None if row is None else Permission.model_validate(dict(row))

    def permissions_involving(self, agent_id: str) -> list[Permission]:
        rows = self._all(
            "SELECT * FROM permissions WHERE from_agent = ? OR to_agent = ?", agent_id, agent_id
        )
        return [Permission.model_validate(dict(row)) for row in rows]

    def set_permission(self, permission: Permission) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO permissions VALUES (?, ?, ?, ?)",
            (
                permission.from_agent,
                permission.to_agent,
                int(permission.can_message),
                int(permission.can_delegate),
            ),
        )

    def delete_permission(self, from_agent: str, to_agent: str) -> bool:
        cursor = self._db.execute(
            "DELETE FROM permissions WHERE from_agent = ? AND to_agent = ?", (from_agent, to_agent)
        )
        return cursor.rowcount == 1

    # Messages

    def add_message(self, message: MessageRecord) -> None:
        self._insert("messages", message.model_dump(exclude={"seq", "content_notice"}))

    def get_message(self, message_id: str) -> MessageRecord | None:
        row = self._one("SELECT * FROM messages WHERE id = ?", message_id)
        return None if row is None else _message(row)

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
        return [_message(row) for row in self._all(sql, *params, limit)]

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

    # Tasks

    def add_task(self, task: TaskRecord) -> None:
        self._insert("tasks", task.model_dump(exclude={"seq", "content_notice"}))

    def get_task(self, task_id: str) -> TaskRecord | None:
        row = self._one("SELECT * FROM tasks WHERE id = ?", task_id)
        return None if row is None else _task(row)

    def update_task(
        self, task_id: str, changes: Mapping[str, Any], *, expected: Sequence[TaskStatus]
    ) -> bool:
        assignments = ",".join(f"{column} = ?" for column in changes)
        params = [_encode(column, value) for column, value in changes.items()]
        cursor = self._db.execute(
            f"UPDATE tasks SET {assignments} WHERE id = ? AND status IN ({_marks(expected)})",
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
        return [_task(row) for row in self._all(sql, *params, limit)]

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
        return None if row is None else _task(row)

    def _overdue_sql(self, now: datetime) -> tuple[str, list[str]]:
        active = [status.value for status in ACTIVE_STATUSES]
        held = [status.value for status in HELD_STATUSES]
        where = (
            f"(status IN ({_marks(active)}) AND deadline <= ?) "
            f"OR (status IN ({_marks(held)}) AND lease_expires_at <= ?)"
        )
        return where, [*active, to_text(now), *held, to_text(now)]

    def overdue_tasks(self, now: datetime) -> list[TaskRecord]:
        where, params = self._overdue_sql(now)
        return [_task(row) for row in self._all(f"SELECT * FROM tasks WHERE {where}", *params)]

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

    # Idempotency, audit and metrics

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


class SQLiteStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._initialise()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        # FULL keeps acknowledged writes across power loss, not only process crashes.
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    def _initialise(self) -> None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION:
                raise RuntimeError(f"unsupported database schema version {version}")
            connection.execute("COMMIT")
        finally:
            connection.close()
        self.path.chmod(0o600)

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[SQLiteTransaction]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield SQLiteTransaction(connection)
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")
        finally:
            connection.close()

    def ping(self) -> None:
        with self.transaction() as tx:
            tx.get_agent("")
