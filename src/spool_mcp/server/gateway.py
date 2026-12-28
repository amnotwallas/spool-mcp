"""What every tool call passes through: rate limits, authentication, scope and errors."""

import json
import logging
import time
from collections.abc import Callable
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ValidationError as ArgumentError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp_types import CallToolRequestParams, TextContent, ToolAnnotations
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from spool_mcp.config import Settings
from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.server.auth import AGENT_CLAIM
from spool_mcp.services import Spool
from spool_mcp.services.support import RateLimiter

logger = logging.getLogger("spool_mcp.server")

# `tool(...)` returns the decorator that registers one function.
ToolDecorator = Callable[..., Callable[[Callable[..., ToolResult]], Any]]


def _result(payload: dict[str, Any], *, is_error: bool = False) -> ToolResult:
    text = TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
    # Errors carry no structured content: it would not match the tool's output schema.
    return ToolResult(
        content=[text], structured_content=None if is_error else payload, is_error=is_error
    )


def _current_agent() -> str | None:
    token = get_access_token()
    return None if token is None else token.claims.get(AGENT_CLAIM)


class Guard(Middleware):
    """Rate limit every call, including malformed ones, and report schema violations with
    the same error shape as every other failure."""

    def __init__(self, limiter: RateLimiter) -> None:
        self.limiter = limiter

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        if actor := _current_agent():
            try:
                self.limiter.check(actor, "request")
            except SpoolError as error:
                return _result(error.payload(), is_error=True)
        try:
            return await call_next(context)
        except (ArgumentError, PydanticValidationError) as exc:
            cause = exc if isinstance(exc, PydanticValidationError) else exc.__cause__
            problems = []
            if isinstance(cause, PydanticValidationError):
                for detail in cause.errors(include_url=False, include_input=False)[:10]:
                    field = ".".join(str(part) for part in detail["loc"])
                    problems.append({"field": field, "problem": detail["msg"]})
            invalid = SpoolError(ErrorCode.INVALID_ARGUMENT, "Invalid arguments", problems=problems)
            return _result(invalid.payload(), is_error=True)


class Gateway:
    """Authentication, scope, write limit and error mapping around every tool."""

    def __init__(self, spool: Spool, limiter: RateLimiter) -> None:
        self.spool = spool
        self.limiter = limiter
        self._next_retention = 0.0

    def _retain_hourly(self) -> None:
        if time.monotonic() >= self._next_retention:
            self._next_retention = time.monotonic() + 3600
            self.spool.retention.apply()

    def call(
        self, action: str, scope: str | None, operation: Callable[[str], BaseModel]
    ) -> ToolResult:
        actor: str | None = None
        try:
            token = get_access_token()
            actor = _current_agent()
            if token is None or actor is None:
                raise SpoolError(ErrorCode.UNAUTHENTICATED, "Authentication required")
            if scope and scope.endswith(":write"):
                self.limiter.check(actor, "write")
            if scope and scope not in token.scopes:
                raise SpoolError(
                    ErrorCode.FORBIDDEN, f"Missing scope {scope}", required_scope=scope
                )
            self.spool.registry.touch(actor)
            self._retain_hourly()
            outcome = operation(actor)
            logger.info("tool=%s agent=%s outcome=ok", action, actor)
            return _result(outcome.model_dump(mode="json"))
        except SpoolError as error:
            logger.info("tool=%s agent=%s outcome=%s", action, actor, error.code)
            if actor is not None and error.code is not ErrorCode.RATE_LIMITED:
                self.spool.registry.record_rejection(actor, action, error.code)
            return _result(error.payload(), is_error=True)
        except Exception as error:
            # Only the type: exception text can contain message bodies or SQL values.
            logger.error("tool=%s agent=%s crashed: %s", action, actor, type(error).__name__)
            failure = SpoolError(ErrorCode.INTERNAL, "Internal error")
            return _result(failure.payload(), is_error=True)


def tool_factory(server: FastMCP, settings: Settings) -> ToolDecorator:
    """A decorator that registers a tool with its output schema, hints and scope."""

    def tool(
        output: type[BaseModel],
        scope: str | None,
        *,
        title: str,
        read_only: bool = False,
        destructive: bool = False,
        idempotent: bool = False,
        extra_meta: dict[str, Any] | None = None,
    ) -> Callable[[Callable[..., ToolResult]], Any]:
        meta: dict[str, Any] = dict(extra_meta or {})
        if settings.auth_mode == "oauth":
            scopes = [scope] if scope else []
            meta["securitySchemes"] = [{"type": "oauth2", "scopes": scopes}]
        return server.tool(
            title=title,
            output_schema=output.model_json_schema(mode="serialization"),
            meta=meta or None,
            annotations=ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=destructive,
                idempotent_hint=idempotent or read_only,
                open_world_hint=False,
            ),
        )

    return tool
