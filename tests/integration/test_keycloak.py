"""Identity separation against a real Keycloak. Skipped unless one is running:

SPOOL_TEST_KEYCLOAK_URL=http://127.0.0.1:8180 SPOOL_TEST_KEYCLOAK_PASSWORD=... uv run pytest

Tokens come from the authorization code flow with PKCE, signed in as two synthetic users.
Each run creates its own realms and deletes them afterwards.
"""

import os
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx2
import pytest
from keycloak import CLIENT_ID, SCOPES, Admin, User, issuer_url, sign_in
from support import Server, call, error_code

URL = os.environ.get("SPOOL_TEST_KEYCLOAK_URL", "")
PASSWORD = os.environ.get("SPOOL_TEST_KEYCLOAK_PASSWORD", "")

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(not (URL and PASSWORD), reason="no test Keycloak configured"),
]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Setup:
    server: Server
    issuer: str
    other_issuer: str
    users: dict[str, User]
    stranger: User
    outsider: User  # exists only in the other realm

    @property
    def resource(self) -> str:
        return f"{self.server.url}/mcp"

    def token(self, name: str, **options: object) -> str:
        user = self.users.get(name, self.stranger)
        return sign_in(self.issuer, user, resource=self.resource, **options)  # type: ignore[arg-type]


@pytest.fixture(scope="module")
def setup(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Setup]:
    directory: Path = tmp_path_factory.mktemp("keycloak")
    admin = Admin(URL, PASSWORD)
    realm = f"spool-test-{secrets.token_hex(4)}"
    other = f"{realm}-other"
    issuer = issuer_url(URL, realm)
    server = Server(
        directory,
        auth_mode="oauth",
        oauth_issuer=issuer,
        oauth_jwks_url=f"{issuer}/protocol/openid-connect/certs",
    )
    resource = f"{server.url}/mcp"
    created = []
    try:
        for name in (realm, other):
            admin.create_realm(name, resource)
            created.append(name)
            admin.add_client(name)
        admin.add_client(realm, "no-audience", audience=False)
        admin.add_client(realm, "short-lived", token_seconds=2)
        admin.add_client(realm, "unbound")
        users = {name: admin.add_user(realm, f"{name}-test") for name in ("byte", "bit", "eve")}
        stranger = admin.add_user(realm, "stranger-test")
        outsider = admin.add_user(other, "byte-test")

        for name in users:
            server.cli("agent", "add", name)
        server.cli("grant", "byte", "bit", "--both-ways")
        for name, user in users.items():
            for client in (CLIENT_ID, "short-lived", "no-audience"):
                server.cli("oauth", "bind", name, "--subject", user.subject, "--client-id", client)
        server.start()
        yield Setup(server, issuer, issuer_url(URL, other), users, stranger, outsider)
    finally:
        server.stop()
        for name in created:
            admin.delete_realm(name)


async def status(setup: Setup, token: str) -> int:
    headers = {
        "accept": "application/json, text/event-stream",
        "authorization": f"Bearer {token}",
    }
    async with httpx2.AsyncClient() as http:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        return (await http.post(setup.resource, json=request, headers=headers)).status_code


async def test_discovery_leads_to_the_provider(setup: Setup) -> None:
    async with httpx2.AsyncClient() as http:
        url = f"{setup.server.url}/.well-known/oauth-protected-resource/mcp"
        resource = (await http.get(url)).json()
        (issuer,) = resource["authorization_servers"]
        provider = (await http.get(f"{issuer}/.well-known/oauth-authorization-server")).json()
    assert resource["resource"] == setup.resource
    assert provider["issuer"] == setup.issuer
    assert "S256" in provider["code_challenge_methods_supported"]


async def test_two_identities_exchange_messages_across_a_restart(setup: Setup) -> None:
    byte, bit = setup.token("byte"), setup.token("bit")
    for round_number in (1, 2):
        async with setup.server.client(byte) as client:
            assert (await call(client, "whoami"))["id"] == "byte"
            sent = await call(
                client, "send_message", recipient_id="bit", body=f"synthetic {round_number}"
            )
        async with setup.server.client(bit) as client:
            me = await call(client, "whoami")
            assert (me["id"], me["scopes"]) == ("bit", sorted(SCOPES))
            (received,) = (await call(client, "get_inbox"))["messages"]
            assert (received["id"], received["sender_id"]) == (sent["id"], "byte")
            await call(client, "acknowledge_message", message_id=sent["id"])
            assert (await call(client, "get_inbox"))["messages"] == []
        setup.server.stop()
        setup.server.start()


async def test_one_identity_cannot_reach_or_imitate_another(setup: Setup) -> None:
    byte, bit, eve = (setup.token(name) for name in ("byte", "bit", "eve"))
    async with setup.server.client(byte) as client:
        message = await call(client, "send_message", recipient_id="bit", body="only for bit")
        task = await call(
            client, "create_task", assignee_id="bit", title="private", instructions="synthetic"
        )
        # The sender cannot claim the recipient's work or acknowledge for them.
        assert await error_code(client, "claim_task", task_id=task["id"]) == "not_found"
        assert await error_code(client, "acknowledge_message", message_id=message["id"]) == (
            "not_found"
        )
    async with setup.server.client(eve) as client:
        assert (await call(client, "whoami"))["id"] == "eve"
        assert (await call(client, "get_inbox", box="all", unread_only=False))["messages"] == []
        assert await error_code(client, "get_task", task_id=task["id"]) == "not_found"
        assert await error_code(client, "claim_task", task_id=task["id"]) == "not_found"
        assert await error_code(client, "send_message", recipient_id="bit", body="x") != ""
        assert await error_code(client, "whoami", agent_id="byte") == "invalid_argument"
    async with setup.server.client(bit) as client:
        claim = await call(client, "claim_task", task_id=task["id"])
        held = {"task_id": task["id"], "lease_token": claim["lease_token"]}
        await call(client, "update_task", progress_percent=50, **held)
        await call(client, "complete_task", result={"summary": "synthetic"}, **held)
    async with setup.server.client(byte) as client:
        done = await call(client, "get_task", task_id=task["id"])
    assert done["task"]["status"] == "completed"


async def test_only_granted_scopes_work(setup: Setup) -> None:
    narrow = setup.token("byte", scopes=("messages:read",))
    async with setup.server.client(narrow) as client:
        assert (await call(client, "whoami"))["scopes"] == ["messages:read"]
        await call(client, "get_inbox")
        assert await error_code(client, "send_message", recipient_id="bit", body="x") == (
            "forbidden"
        )


async def test_tokens_that_do_not_fit_are_refused(setup: Setup) -> None:
    valid = setup.token("byte")
    assert await status(setup, valid) == 200

    wrong_audience = setup.token("byte", client_id="no-audience")
    wrong_issuer = sign_in(setup.other_issuer, setup.outsider, resource=setup.resource)
    unbound_user = setup.token("stranger")
    unbound_client = setup.token("byte", client_id="unbound")
    header, payload, signature = valid.split(".")
    tampered = f"{header}.{payload}.{signature[::-1]}"
    for token in (wrong_audience, wrong_issuer, unbound_user, unbound_client, tampered):
        assert await status(setup, token) == 401


async def test_expired_tokens_are_refused(setup: Setup) -> None:
    token = setup.token("byte", client_id="short-lived")
    assert await status(setup, token) == 200
    time.sleep(3)
    assert await status(setup, token) == 401
