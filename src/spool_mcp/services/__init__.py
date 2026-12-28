"""Business rules. Every operation takes the authenticated agent ID as its actor."""

from spool_mcp.clock import Clock, utc_now
from spool_mcp.config import Settings
from spool_mcp.services.messaging import MessagingService
from spool_mcp.services.registry import RegistryService
from spool_mcp.services.retention import RetentionService
from spool_mcp.services.tasks import TaskService
from spool_mcp.storage import SQLiteStore, Store


class Spool:
    def __init__(self, settings: Settings, store: Store | None = None, clock: Clock = utc_now):
        self.settings = settings
        self.store = store or SQLiteStore(settings.db)
        self.registry = RegistryService(self.store, settings, clock)
        self.messaging = MessagingService(self.store, settings, clock)
        self.tasks = TaskService(self.store, settings, clock)
        self.retention = RetentionService(self.store, settings, clock)


__all__ = ["Spool"]
