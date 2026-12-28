"""Base of the query groups that make up a transaction."""

import sqlite3
from collections.abc import Mapping
from typing import Any

from spool_mcp.storage.sqlite.codec import encode, marks


class Queries:
    """Statement helpers shared by the query groups."""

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
        encoded = [encode(column, value) for column, value in values.items()]
        self._db.execute(
            f"INSERT INTO {table} ({','.join(values)}) VALUES ({marks(encoded)})", encoded
        )
