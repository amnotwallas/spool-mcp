"""Connections and transactions."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from spool_mcp.storage.sqlite.agents import AgentQueries
from spool_mcp.storage.sqlite.messages import MessageQueries
from spool_mcp.storage.sqlite.operations import OperationQueries
from spool_mcp.storage.sqlite.schema import SCHEMA, SCHEMA_VERSION
from spool_mcp.storage.sqlite.tasks import TaskQueries


class SQLiteTransaction(AgentQueries, MessageQueries, TaskQueries, OperationQueries):
    """Everything that can be done inside one transaction."""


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
        # Overwrite freed space, so deleted content does not linger in the file.
        connection.execute("PRAGMA secure_delete = ON")
        return connection

    def _initialise(self) -> None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in SCHEMA.split(";"):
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

    def compact(self) -> None:
        """Empty the write-ahead log, which still holds earlier versions of deleted pages.

        Best effort: a concurrent reader can delay it until a later checkpoint.
        """
        connection = self._connect()
        try:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            connection.close()

    def ping(self) -> None:
        with self.transaction() as tx:
            tx.get_agent("")
