"""OAuth resource-server behaviour against a local stand-in for an identity provider."""

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx2
import pytest
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey
from support import Server, call, error_code

pytestmark = pytest.mark.anyio

SCOPES = "agents:read messages:read messages:write tasks:read tasks:write"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Issuer:
    def __init__(self) -> None:
        self.key = RSAKey.generate_key(2048, parameters={"kid": "test"}, private=True)
        jwks = json.dumps({"keys": [self.key.as_dict(private=False)]}).encode()

        class Jwks(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(jwks)

            def log_message(self, *_: Any) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Jwks)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def token(self, audience: str, *, key: RSAKey | None = None, **claims: Any) -> str:
        body = {
            "iss": self.url,
            "aud": audience,
            "sub": "user-1",
            "client_id": "client-byte",
            "scope": SCOPES,
            "exp": int(time.time()) + 300,
            **claims,
        }
        payload = {name: value for name, value in body.items() if value is not None}
        return jwt.encode({"alg": "RS256", "kid": "test"}, payload, key or self.key)


@pytest.fixture(scope="module")
def issuer() -> Iterator[Issuer]:
    fake = Issuer()
    yield fake
    fake.http.shutdown()


@pytest.fixture(scope="module")
def server(issuer: Issuer, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    directory: Path = tmp_path_factory.mktemp("oauth")
    running = Server(
        directory,
        auth_mode="oauth",
        oauth_issuer=issuer.url,
        oauth_jwks_url=f"{issuer.url}/jwks",
    )
    running.cli("agent", "add", "byte")
    running.cli("agent", "add", "bit")
    running.cli("agent", "add", "reader", "--scope", "messages:read")
    running.cli("grant", "byte", "bit", "--both-ways")
    # Two assistants of one user are told apart by their OAuth client.
    running.cli("oauth", "bind", "byte", "--subject", "user-1", "--client-id", "client-byte")
    running.cli("oauth", "bind", "bit", "--subject", "user-1", "--client-id", "client-bit")
    running.cli("oauth", "bind", "reader", "--subject", "user-2", "--any-client")
    running.start()
    try:
        yield running
    finally:
        running.stop()


@pytest.fixture
def audience(server: Server) -> str:
    return f"{server.url}/mcp"


async def post(server: Server, token: str | None) -> httpx2.Response:
    headers = {"accept": "application/json, text/event-stream"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    async with httpx2.AsyncClient() as http:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        return await http.post(f"{server.url}/mcp", json=request, headers=headers)


async def test_discovery_points_clients_at_the_identity_provider(
    server: Server, issuer: Issuer, audience: str
) -> None:
    challenge = await post(server, None)
    metadata_url = f"{server.url}/.well-known/oauth-protected-resource/mcp"

    assert challenge.status_code == 401
    assert f'resource_metadata="{metadata_url}"' in challenge.headers["www-authenticate"]
    assert "tasks:write" in challenge.headers["www-authenticate"]
    async with httpx2.AsyncClient() as http:
        metadata = (await http.get(metadata_url)).json()
    assert metadata["resource"] == audience
    # Issuers are compared as exact strings, so no trailing slash may be added.
    assert metadata["authorization_servers"] == [issuer.url]
    assert sorted(metadata["scopes_supported"]) == sorted(SCOPES.split())


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "https://other.example.com/mcp"},
        {"iss": "https://evil.example.com"},
        {"exp": 1_000},
        {"exp": None},
        {"sub": None},
        {"nbf": 4_000_000_000},
        {"sub": "stranger"},
        {"client_id": "client-unbound"},
    ],
    ids=[
        "audience",
        "issuer",
        "expired",
        "no-expiry",
        "no-subject",
        "not-yet-valid",
        "unbound-subject",
        "unbound-client",
    ],
)
async def test_unacceptable_tokens_get_401(
    server: Server, issuer: Issuer, audience: str, claims: dict[str, Any]
) -> None:
    token = issuer.token(**{"audience": audience, **claims})
    assert (await post(server, token)).status_code == 401


async def test_forged_signatures_get_401(server: Server, issuer: Issuer, audience: str) -> None:
    forger = RSAKey.generate_key(2048, parameters={"kid": "test"}, private=True)
    symmetric = jwt.encode(
        {"alg": "HS256", "kid": "test"},
        {"iss": issuer.url, "aud": audience, "sub": "user-1", "exp": int(time.time()) + 300},
        OctKey.generate_key(256),
    )
    valid = issuer.token(audience)
    header, payload, _ = valid.split(".")

    for token in (issuer.token(audience, key=forger), symmetric, f"{header}.{payload}."):
        assert (await post(server, token)).status_code == 401
    assert (await post(server, valid)).status_code == 200


async def test_one_user_with_two_clients_is_two_agents(
    server: Server, issuer: Issuer, audience: str
) -> None:
    byte = issuer.token(audience, client_id="client-byte", spool_agent_id="bit")
    bit = issuer.token(audience, client_id=None, azp="client-bit")

    async with server.client(byte) as client:
        me = [a["id"] for a in (await call(client, "list_agents"))["agents"] if a["is_self"]]
        # A claim inside the token cannot choose the agent.
        assert me == ["byte"]
        sent = await call(client, "send_message", recipient_id="bit", body="over OAuth")
    async with server.client(bit) as client:
        (received,) = (await call(client, "get_inbox"))["messages"]
    assert (received["id"], received["sender_id"]) == (sent["id"], "byte")


async def test_scopes_need_both_the_token_and_the_agent(
    server: Server, issuer: Issuer, audience: str
) -> None:
    narrow = issuer.token(audience, scope="messages:read")
    async with server.client(narrow) as client:
        await call(client, "get_inbox")
        assert await error_code(client, "list_tasks") == "forbidden"

    # The token carries every scope, but the agent is registered with one.
    reader = issuer.token(audience, sub="user-2")
    async with server.client(reader) as client:
        await call(client, "get_inbox")
        assert await error_code(client, "list_agents") == "forbidden"

    async with server.client(narrow) as client:
        tools = {t.name: t for t in await client.list_tools()}
    assert tools["get_inbox"].meta is not None
    assert tools["get_inbox"].meta["securitySchemes"] == [
        {"type": "oauth2", "scopes": ["messages:read"]}
    ]
