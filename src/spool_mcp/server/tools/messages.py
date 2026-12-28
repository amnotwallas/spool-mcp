"""Messaging tools."""

from typing import Annotated

from fastmcp.tools.base import ToolResult
from pydantic import Field

from spool_mcp.models import Message, MessagePage
from spool_mcp.server.gateway import Gateway, ToolDecorator
from spool_mcp.server.params import (
    AgentId,
    CorrelationId,
    Cursor,
    IdempotencyKey,
    Identifier,
    PageSize,
)
from spool_mcp.services import Spool
from spool_mcp.storage.base import Box


def register(spool: Spool, gateway: Gateway, tool: ToolDecorator) -> None:
    @tool(Message, "messages:write", title="Send message")
    def send_message(
        recipient_id: AgentId,
        body: Annotated[str, Field(min_length=1, max_length=16_000)],
        thread_id: Annotated[str | None, Field(max_length=80)] = None,
        reply_to: Annotated[
            str | None, Field(max_length=80, description="ID of the message you are answering")
        ] = None,
        correlation_id: CorrelationId = None,
        task_id: Annotated[
            str | None, Field(max_length=80, description="Task this message is about")
        ] = None,
        idempotency_key: IdempotencyKey = None,
    ) -> ToolResult:
        """Send a direct message to another agent. Use reply_to to answer within a thread."""
        return gateway.call(
            "send_message",
            "messages:write",
            lambda actor: spool.messaging.send(
                actor,
                recipient_id=recipient_id,
                body=body,
                thread_id=thread_id,
                reply_to=reply_to,
                correlation_id=correlation_id,
                task_id=task_id,
                idempotency_key=idempotency_key,
            ),
        )

    @tool(MessagePage, "messages:read", title="Read messages", read_only=True)
    def get_inbox(
        box: Annotated[Box, Field(description="inbox is received, sent is yours")] = "inbox",
        unread_only: Annotated[
            bool | None,
            Field(description="Only unacknowledged messages. Defaults to true for the inbox"),
        ] = None,
        thread_id: Annotated[str | None, Field(max_length=80)] = None,
        correlation_id: CorrelationId = None,
        limit: PageSize = 20,
        cursor: Cursor = None,
    ) -> ToolResult:
        """Read your messages, oldest first. Reading does not acknowledge them. For full
        thread history use box=all, unread_only=false and thread_id."""
        return gateway.call(
            "get_inbox",
            "messages:read",
            lambda actor: spool.messaging.inbox(
                actor,
                box=box,
                unread_only=unread_only,
                thread_id=thread_id,
                correlation_id=correlation_id,
                limit=limit,
                cursor=cursor,
            ),
        )

    @tool(Message, "messages:write", title="Acknowledge message", idempotent=True)
    def acknowledge_message(message_id: Identifier) -> ToolResult:
        """Mark a message you received as handled, removing it from the unread inbox."""
        return gateway.call(
            "acknowledge_message",
            "messages:write",
            lambda actor: spool.messaging.acknowledge(actor, message_id=message_id),
        )
