"""Agent registry, credentials and permissions.

Only `list_agents`, `whoami`, `authenticate_*` and `touch` are reachable over MCP. Everything
else is administration, performed with the CLI by whoever controls the database file.
"""

import hashlib
import re
import secrets
from datetime import timedelta
from typing import Any

from spool_mcp.errors import ErrorCode, SpoolError
from spool_mcp.models import (
    SCOPES,
    Agent,
    AgentInfo,
    AgentList,
    AuditEntry,
    Identity,
    PeerAccess,
    Permission,
)
from spool_mcp.services.support import Service

AGENT_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
ACTIVE_WINDOW = timedelta(minutes=5)
_TOUCH_INTERVAL = timedelta(seconds=30)


def hash_token(token: str) -> str:
    # Tokens carry 256 bits of randomness, so a fast unsalted hash is sufficient.
    return hashlib.sha256(token.encode()).hexdigest()


class RegistryService(Service):
    # Reachable over MCP

    def list_agents(self, actor: str) -> AgentList:
        now = self.clock()
        with self.store.transaction() as tx:
            permissions = tx.permissions_involving(actor)
            outgoing = {p.to_agent: p for p in permissions if p.from_agent == actor}
            visible = {actor, *outgoing, *(p.from_agent for p in permissions)}
            agents = []
            for agent in tx.list_agents():
                if agent.id not in visible or not agent.enabled:
                    continue
                if not agent.accepting_work:
                    availability = "unavailable"
                elif agent.last_seen_at is None:
                    availability = "never_seen"
                elif now - agent.last_seen_at <= ACTIVE_WINDOW:
                    availability = "active"
                else:
                    availability = "idle"
                grant = outgoing.get(agent.id)
                agents.append(
                    AgentInfo.model_validate(
                        {
                            "id": agent.id,
                            "display_name": agent.display_name,
                            "capabilities": agent.capabilities,
                            "availability": availability,
                            "last_seen_at": agent.last_seen_at,
                            "is_self": agent.id == actor,
                            "can_message": bool(grant and grant.can_message),
                            "can_delegate": bool(grant and grant.can_delegate),
                        }
                    )
                )
        return AgentList(agents=agents)

    def whoami(self, actor: str, scopes: list[str]) -> Identity:
        with self.store.transaction() as tx:
            me = tx.get_agent(actor)
            self._require(me, actor)
            assert me is not None
            permissions = tx.permissions_involving(actor)
            outgoing = {p.to_agent: p for p in permissions if p.from_agent == actor}
            incoming = {p.from_agent: p for p in permissions if p.to_agent == actor}
            peers = []
            for agent in tx.list_agents():
                sent, received = outgoing.get(agent.id), incoming.get(agent.id)
                if not agent.enabled or not (sent or received):
                    continue
                peers.append(
                    PeerAccess(
                        agent_id=agent.id,
                        you_may_message=bool(sent and sent.can_message),
                        you_may_delegate=bool(sent and sent.can_delegate),
                        may_message_you=bool(received and received.can_message),
                        may_delegate_to_you=bool(received and received.can_delegate),
                    )
                )
        return Identity(
            id=me.id,
            name=me.display_name,
            capabilities=me.capabilities,
            scopes=sorted(scopes),
            accepting_work=me.accepting_work,
            peers=peers,
        )

    def authenticate_token(self, token: str) -> Agent | None:
        with self.store.transaction() as tx:
            agent_id = tx.agent_for_token(hash_token(token), self.clock())
            agent = None if agent_id is None else tx.get_agent(agent_id)
        return agent if agent and agent.enabled else None

    def authenticate_identity(
        self, issuer: str, subject: str, client_id: str | None
    ) -> Agent | None:
        with self.store.transaction() as tx:
            agent_id = tx.agent_for_identity(issuer, subject, client_id)
            agent = None if agent_id is None else tx.get_agent(agent_id)
        return agent if agent and agent.enabled else None

    def touch(self, agent_id: str) -> None:
        now = self.clock()
        with self.store.transaction() as tx:
            agent = tx.get_agent(agent_id)
        if agent is None or (agent.last_seen_at and now - agent.last_seen_at < _TOUCH_INTERVAL):
            return
        with self.store.transaction(write=True) as tx:
            tx.update_agent(agent_id, {"last_seen_at": now})

    def record_rejection(self, agent_id: str, action: str, code: ErrorCode) -> None:
        with self.store.transaction(write=True) as tx:
            self.audit(tx, agent_id, action, outcome=code.value)

    # Administration

    def add_agent(
        self,
        agent_id: str,
        display_name: str,
        capabilities: list[str] | None = None,
        scopes: list[str] | None = None,
    ) -> Agent:
        if not AGENT_ID.fullmatch(agent_id):
            raise SpoolError(
                ErrorCode.INVALID_ARGUMENT, "Agent IDs use a-z, 0-9, '-' and '_' (max 64)"
            )
        granted = list(SCOPES) if scopes is None else scopes
        if unknown := sorted(set(granted) - set(SCOPES)):
            raise SpoolError(ErrorCode.INVALID_ARGUMENT, f"Unknown scopes: {unknown}")
        agent = Agent(
            id=agent_id,
            display_name=display_name,
            capabilities=capabilities or [],
            scopes=granted,
            enabled=True,
            accepting_work=True,
            created_at=self.clock(),
            last_seen_at=None,
        )
        with self.store.transaction(write=True) as tx:
            if tx.get_agent(agent_id) is not None:
                raise SpoolError(ErrorCode.INVALID_STATE, "An agent with this ID already exists")
            tx.add_agent(agent)
            self.audit(tx, None, "add_agent", agent_id)
        return agent

    def agents(self) -> list[Agent]:
        with self.store.transaction() as tx:
            return tx.list_agents()

    def update_agent(self, agent_id: str, **changes: bool) -> None:
        with self.store.transaction(write=True) as tx:
            if not tx.update_agent(agent_id, changes):
                raise SpoolError(ErrorCode.NOT_FOUND, f"No agent named {agent_id}")
            self.audit(tx, None, "update_agent", agent_id)

    def grant(
        self, from_agent: str, to_agent: str, *, message: bool = True, delegate: bool = True
    ) -> None:
        """Replace what `from_agent` may do towards `to_agent`. Nothing is allowed by default."""
        if from_agent == to_agent:
            raise SpoolError(ErrorCode.INVALID_ARGUMENT, "An agent cannot be granted to itself")
        with self.store.transaction(write=True) as tx:
            self._require(tx.get_agent(from_agent), from_agent)
            self._require(tx.get_agent(to_agent), to_agent)
            if message or delegate:
                tx.set_permission(
                    Permission(
                        from_agent=from_agent,
                        to_agent=to_agent,
                        can_message=message,
                        can_delegate=delegate,
                    )
                )
            else:
                tx.delete_permission(from_agent, to_agent)
            self.audit(tx, None, "grant", f"{from_agent}>{to_agent}")

    def issue_token(self, agent_id: str, ttl: timedelta | None = None) -> str:
        """Return a new bearer token. Only its hash is stored, so it cannot be shown again."""
        token = f"sp_{secrets.token_urlsafe(32)}"
        now = self.clock()
        with self.store.transaction(write=True) as tx:
            self._require(tx.get_agent(agent_id), agent_id)
            tx.add_token(hash_token(token), agent_id, now, None if ttl is None else now + ttl)
            self.audit(tx, None, "issue_token", agent_id)
        return token

    def revoke_tokens(self, agent_id: str) -> int:
        with self.store.transaction(write=True) as tx:
            count = tx.revoke_tokens(agent_id, self.clock())
            self.audit(tx, None, "revoke_tokens", agent_id)
        return count

    def bind_identity(
        self, agent_id: str, issuer: str, subject: str, client_id: str | None
    ) -> None:
        with self.store.transaction(write=True) as tx:
            self._require(tx.get_agent(agent_id), agent_id)
            existing = tx.bindings_for_subject(issuer, subject)
            if (client_id, agent_id) not in existing:
                # One subject has either one any-client binding or per-client bindings,
                # so a token can never match two agents.
                for bound_client, bound_agent in existing:
                    if client_id is None or bound_client is None or bound_client == client_id:
                        raise SpoolError(
                            ErrorCode.INVALID_STATE,
                            f"This conflicts with a binding of {bound_agent}; unbind it first",
                        )
                tx.bind_identity(issuer, subject, client_id, agent_id, self.clock())
            self.audit(tx, None, "bind_identity", agent_id)

    def unbind_identities(self, agent_id: str) -> int:
        with self.store.transaction(write=True) as tx:
            count = tx.unbind_identities(agent_id)
            self.audit(tx, None, "unbind_identities", agent_id)
        return count

    def metrics(self) -> dict[str, Any]:
        with self.store.transaction() as tx:
            return tx.metrics()

    def audit_log(self, limit: int = 50) -> list[AuditEntry]:
        with self.store.transaction() as tx:
            return tx.list_audit(limit)

    def prune(self) -> None:
        now = self.clock()
        with self.store.transaction(write=True) as tx:
            tx.prune(
                idempotency_before=now - timedelta(hours=self.settings.idempotency_retention_hours),
                audit_before=now - timedelta(days=self.settings.audit_retention_days),
            )

    def _require(self, agent: Agent | None, agent_id: str) -> None:
        if agent is None:
            raise SpoolError(ErrorCode.NOT_FOUND, f"No agent named {agent_id}")
