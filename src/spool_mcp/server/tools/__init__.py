"""The tools, grouped by domain. Registration order is the order clients see."""

from spool_mcp.server.gateway import Gateway, ToolDecorator
from spool_mcp.server.tools import agents, messages, tasks
from spool_mcp.services import Spool


def register_all(spool: Spool, gateway: Gateway, tool: ToolDecorator) -> None:
    for group in (agents, messages, tasks):
        group.register(spool, gateway, tool)
