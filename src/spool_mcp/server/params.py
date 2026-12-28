"""Argument types shared by the tools."""

from typing import Annotated

from pydantic import Field

Identifier = Annotated[str, Field(min_length=1, max_length=80)]
AgentId = Annotated[str, Field(min_length=1, max_length=64, description="Agent ID")]
IdempotencyKey = Annotated[
    str | None,
    Field(
        min_length=1,
        max_length=128,
        description="Reuse the same key when retrying so the operation happens only once",
    ),
]
CorrelationId = Annotated[str | None, Field(min_length=1, max_length=80)]
LeaseToken = Annotated[str, Field(min_length=1, max_length=80, description="From claim_task")]
LeaseSeconds = Annotated[int | None, Field(description="How long to hold the lease")]
PageSize = Annotated[int, Field(ge=1, le=50)]
Cursor = Annotated[str | None, Field(description="next_cursor from the previous page")]
