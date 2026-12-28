"""Agents, credentials and permissions."""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from spool_mcp.clock import to_text
from spool_mcp.models import Agent, Permission
from spool_mcp.storage.sqlite.codec import agent, encode
from spool_mcp.storage.sqlite.queries import Queries


class AgentQueries(Queries):
    """Agents, credentials and permissions."""

    def get_agent(self, agent_id: str) -> Agent | None:
        row = self._one("SELECT * FROM agents WHERE id = ?", agent_id)
        return None if row is None else agent(row)

    def list_agents(self) -> list[Agent]:
        return [agent(row) for row in self._all("SELECT * FROM agents ORDER BY id")]

    def add_agent(self, agent: Agent) -> None:
        self._insert("agents", agent.model_dump())

    def update_agent(self, agent_id: str, changes: Mapping[str, Any]) -> bool:
        assignments = ",".join(f"{column} = ?" for column in changes)
        params = [encode(column, value) for column, value in changes.items()]
        cursor = self._db.execute(
            f"UPDATE agents SET {assignments} WHERE id = ?", [*params, agent_id]
        )
        return cursor.rowcount == 1

    def add_token(
        self, token_hash: str, agent_id: str, created_at: datetime, expires_at: datetime | None
    ) -> None:
        self._insert(
            "tokens",
            {
                "token_hash": token_hash,
                "agent_id": agent_id,
                "created_at": created_at,
                "expires_at": expires_at,
            },
        )

    def agent_for_token(self, token_hash: str, now: datetime) -> str | None:
        result: str | None = self._scalar(
            "SELECT agent_id FROM tokens WHERE token_hash = ? AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?)",
            token_hash,
            to_text(now),
        )
        return result

    def revoke_tokens(self, agent_id: str, now: datetime) -> int:
        return self._db.execute(
            "UPDATE tokens SET revoked_at = ? WHERE agent_id = ? AND revoked_at IS NULL",
            (to_text(now), agent_id),
        ).rowcount

    def bind_identity(
        self, issuer: str, subject: str, client_id: str | None, agent_id: str, at: datetime
    ) -> None:
        self._insert(
            "identities",
            {
                "issuer": issuer,
                "subject": subject,
                "client_id": client_id or "",
                "agent_id": agent_id,
                "created_at": at,
            },
        )

    def bindings_for_subject(self, issuer: str, subject: str) -> list[tuple[str | None, str]]:
        rows = self._all(
            "SELECT client_id, agent_id FROM identities WHERE issuer = ? AND subject = ?",
            issuer,
            subject,
        )
        return [(row["client_id"] or None, row["agent_id"]) for row in rows]

    def agent_for_identity(self, issuer: str, subject: str, client_id: str | None) -> str | None:
        result: str | None = self._scalar(
            "SELECT agent_id FROM identities WHERE issuer = ? AND subject = ? "
            "AND client_id IN (?, '')",
            issuer,
            subject,
            client_id or "",
        )
        return result

    def unbind_identities(self, agent_id: str) -> int:
        return self._db.execute("DELETE FROM identities WHERE agent_id = ?", (agent_id,)).rowcount

    def get_permission(self, from_agent: str, to_agent: str) -> Permission | None:
        row = self._one(
            "SELECT * FROM permissions WHERE from_agent = ? AND to_agent = ?", from_agent, to_agent
        )
        return None if row is None else Permission.model_validate(dict(row))

    def permissions_involving(self, agent_id: str) -> list[Permission]:
        rows = self._all(
            "SELECT * FROM permissions WHERE from_agent = ? OR to_agent = ?", agent_id, agent_id
        )
        return [Permission.model_validate(dict(row)) for row in rows]

    def set_permission(self, permission: Permission) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO permissions VALUES (?, ?, ?, ?)",
            (
                permission.from_agent,
                permission.to_agent,
                int(permission.can_message),
                int(permission.can_delegate),
            ),
        )

    def delete_permission(self, from_agent: str, to_agent: str) -> bool:
        cursor = self._db.execute(
            "DELETE FROM permissions WHERE from_agent = ? AND to_agent = ?", (from_agent, to_agent)
        )
        return cursor.rowcount == 1
