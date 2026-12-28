"""Authentication. The acting agent always comes from the validated credential.

Token mode (local development) checks opaque bearer tokens issued by the administrator.
OAuth mode makes Spool an OAuth 2.1 resource server: an external identity provider issues
the tokens, FastMCP's JWTVerifier validates them, and the administrator decides which
(issuer, subject, client) acts as which agent.
"""

import logging

from anyio import to_thread
from fastmcp.server.auth import AccessToken, AuthProvider, RemoteAuthProvider, TokenVerifier
from fastmcp.server.auth.providers.jwt import JWTVerifier
from pydantic import AnyHttpUrl, ConfigDict, TypeAdapter

from spool_mcp.config import Settings
from spool_mcp.models import SCOPES, Agent
from spool_mcp.services import Spool

# Claim carrying the resolved agent ID. Always overwritten, never read from the incoming token.
AGENT_CLAIM = "spool_agent_id"

logger = logging.getLogger("spool_mcp.auth")

# Clients compare issuer identifiers as exact strings, so parsing must not add a slash.
_ISSUER_URL = TypeAdapter(AnyHttpUrl, config=ConfigDict(url_preserve_empty_path=True))


class OpaqueTokenVerifier(TokenVerifier):
    def __init__(self, spool: Spool) -> None:
        super().__init__(base_url=spool.settings.base_url)
        self._spool = spool

    async def verify_token(self, token: str) -> AccessToken | None:
        agent = await to_thread.run_sync(self._spool.registry.authenticate_token, token)
        if agent is None:
            return None
        return AccessToken(
            token=token,
            client_id=agent.id,
            scopes=agent.scopes,
            claims={AGENT_CLAIM: agent.id},
        )


class AgentJWTVerifier(TokenVerifier):
    def __init__(self, spool: Spool) -> None:
        settings = spool.settings
        super().__init__(base_url=settings.base_url)
        assert settings.oauth_issuer and settings.oauth_jwks_url
        self._spool = spool
        self._issuer = settings.oauth_issuer
        self._jwt = JWTVerifier(
            jwks_uri=settings.oauth_jwks_url,
            issuer=settings.oauth_issuer,
            audience=settings.audience,
            algorithm=settings.oauth_algorithm,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        verified = await self._jwt.verify_token(token)
        if verified is None:
            return None
        claims = verified.claims
        subject = claims.get("sub")
        # JWTVerifier only checks `exp` when present; a token without one never expires.
        if not isinstance(subject, str) or not subject or claims.get("exp") is None:
            logger.warning("rejected a token without sub or exp")
            return None
        client = claims.get("client_id") or claims.get("azp") or claims.get("cid")
        client_id = client if isinstance(client, str) else None
        agent: Agent | None = await to_thread.run_sync(
            self._spool.registry.authenticate_identity, self._issuer, subject, client_id
        )
        if agent is None:
            # Logged so the administrator can bind it; these are identifiers, not secrets.
            logger.warning(
                "valid token for an unbound identity: subject=%r client_id=%r", subject, client_id
            )
            return None
        return AccessToken(
            token=token,
            client_id=client_id or subject,
            scopes=sorted(set(verified.scopes) & set(agent.scopes)),
            expires_at=verified.expires_at,
            claims={**claims, AGENT_CLAIM: agent.id},
        )


def build_auth(spool: Spool) -> AuthProvider:
    settings: Settings = spool.settings
    if settings.auth_mode == "token":
        return OpaqueTokenVerifier(spool)
    assert settings.oauth_issuer
    return RemoteAuthProvider(
        token_verifier=AgentJWTVerifier(spool),
        authorization_servers=[_ISSUER_URL.validate_python(settings.oauth_issuer)],
        base_url=settings.base_url,
        scopes_supported=list(SCOPES),
        challenge_scopes=list(SCOPES),
        resource_name="Spool",
    )
