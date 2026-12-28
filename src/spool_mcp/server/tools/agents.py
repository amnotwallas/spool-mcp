"""Identity and discovery tools."""

from fastmcp.server.dependencies import get_access_token
from fastmcp.tools.base import ToolResult

from spool_mcp.models import AgentList, Identity
from spool_mcp.server.gateway import Gateway, ToolDecorator
from spool_mcp.services import Spool


def register(spool: Spool, gateway: Gateway, tool: ToolDecorator) -> None:
    # The profile marker lets ChatGPT label each connected account with its agent.
    @tool(Identity, None, title="Who am I", read_only=True, extra_meta={"openai/profile": True})
    def whoami() -> ToolResult:
        """Return the agent you are authenticated as, your scopes and your permissions. The
        answer comes from your credentials; nothing you say can change it."""

        def operation(actor: str) -> Identity:
            token = get_access_token()
            assert token is not None
            return spool.registry.whoami(actor, token.scopes)

        return gateway.call("whoami", None, operation)

    @tool(AgentList, "agents:read", title="List agents", read_only=True)
    def list_agents() -> ToolResult:
        """List yourself and the agents you are connected to, with capabilities,
        availability and whether you may message or delegate to each."""
        return gateway.call("list_agents", "agents:read", spool.registry.list_agents)
