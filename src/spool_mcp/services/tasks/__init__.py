"""Task delegation, the claim/lease lifecycle and recovery.

Delivery is at-least-once: an expired lease returns a task to the queue, so a worker that
is slow or partitioned may run a task that another worker later runs again. The lease
token fences writes from the earlier attempt, but it cannot undo that attempt's side effects.
"""

from spool_mcp.services.tasks.creation import Creation
from spool_mcp.services.tasks.reading import Reading
from spool_mcp.services.tasks.records import public_task
from spool_mcp.services.tasks.working import Working


class TaskService(Creation, Reading, Working):
    """Every task operation."""


__all__ = ["TaskService", "public_task"]
