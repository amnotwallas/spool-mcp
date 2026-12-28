"""Persistence. Services depend only on the interfaces in `base`."""

from spool_mcp.storage.base import Store, Transaction
from spool_mcp.storage.sqlite import SQLiteStore

__all__ = ["SQLiteStore", "Store", "Transaction"]
