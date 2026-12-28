"""The acceptance workflow over real MCP: two agents, separate credentials, real processes."""

import asyncio
import json
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import httpx2
import pytest
from fastmcp.exceptions import ToolError
from support import Server, call, error_code

pytestmark = pytest.mark.anyio

RESULT = {
    "summary": "SQLite WAL is enough for this load.",
    "findings": [{"title": "Single writer", "detail": "Writes are serialized."}],
    "sources": [{"title": "SQLite WAL", "url": "https://sqlite.org/wal.html", "note": None}],
    "artifacts": [{"name": "notes", "url": "https://example.com/notes.md", "media_type": None}],
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    running = Server(tmp_path, min_lease_seconds="1")
    for agent in ("byte", "bit", "eve"):
        running.cli("agent", "add", agent)
    running.cli("grant", "byte", "bit", "--both-ways")
    running.start()
    try:
        yield running
    finally:
        running.stop()


@pytest.fixture
def tokens(server: Server) -> dict[str, str]:
    return {agent: server.cli("token", "issue", agent) for agent in ("byte", "bit", "eve")}


async def test_two_agents_collaborate_across_restarts(
    server: Server, tokens: dict[str, str]
) -> None:
    async with server.client(tokens["byte"]) as byte:
        hello = await call(byte, "send_message", recipient_id="bit", body="I have a task for you")
        task = await call(
            byte,
            "create_task",
            assignee_id="bit",
            title="Compare storage engines",
            instructions="Is SQLite enough for the queue?",
            context={"expected_load": "low"},
            expected_deliverables=["recommendation"],
            priority="high",
        )
        waiting = await call(
            byte, "create_task", assignee_id="bit", title="Later", instructions="Not yet"
        )

    async with server.client(tokens["bit"]) as bit:
        (received,) = (await call(bit, "get_inbox"))["messages"]
        assert (received["id"], received["sender_id"]) == (hello["id"], "byte")
        await call(bit, "acknowledge_message", message_id=received["id"])
        claim = await call(bit, "claim_task")
        assert claim["task"]["id"] == task["id"]
        held = {"task_id": task["id"], "lease_token": claim["lease_token"]}
        progress = await call(bit, "update_task", progress_percent=40, note="reading", **held)
        assert progress["status"] == "in_progress"
        await call(bit, "complete_task", result=RESULT, **held)
        await call(
            bit,
            "send_message",
            recipient_id="byte",
            body="Done",
            reply_to=received["id"],
            task_id=task["id"],
        )

    server.kill()
    server.start()

    # A new client process has no state but its credential.
    async with server.client(tokens["byte"]) as byte:
        done = await call(byte, "get_task", task_id=task["id"])
        assert done["task"]["status"] == "completed"
        assert done["task"]["result"] == RESULT
        assert [e["event"] for e in done["events"]] == [
            "created",
            "claimed",
            "started",
            "completed",
        ]
        assert len(done["message_ids"]) == 1
        assert (await call(byte, "get_task", task_id=waiting["id"]))["task"]["status"] == "queued"
        (reply,) = (await call(byte, "get_inbox"))["messages"]
        assert reply["thread_id"] == hello["thread_id"]
        sent = await call(byte, "get_inbox", box="sent", unread_only=False)
        assert sent["messages"][0]["acknowledged_at"] is not None


async def test_identity_comes_only_from_the_credential(
    server: Server, tokens: dict[str, str]
) -> None:
    async with server.client(tokens["byte"]) as byte:
        task = await call(
            byte, "create_task", assignee_id="bit", title="Private", instructions="secret-plan"
        )
        message = await call(byte, "send_message", recipient_id="bit", body="secret-note")
        # There is no way to name another sender.
        for spoof in ({"sender_id": "bit"}, {"agent_id": "bit"}):
            code = await error_code(
                byte, "send_message", recipient_id="bit", body="as bit", **spoof
            )
            assert code == "invalid_argument"

    async with server.client(tokens["eve"]) as eve:
        inbox = await call(eve, "get_inbox", box="all", unread_only=False)
        assert inbox["messages"] == []
        assert (await call(eve, "list_tasks"))["tasks"] == []
        assert await error_code(eve, "get_task", task_id=task["id"]) == "not_found"
        assert await error_code(eve, "claim_task", task_id=task["id"]) == "not_found"
        assert await error_code(eve, "acknowledge_message", message_id=message["id"]) == "not_found"
        assert await error_code(eve, "send_message", recipient_id="bit", body="x") == "forbidden"

    log = server.log.read_text()
    # One log format with UTC timestamps, including the libraries' records.
    assert all(re.match(r"\d{4}-\d\d-\d\d [\d:,]+Z ", line) for line in log.splitlines()), log
    assert "secret-plan" not in log and "secret-note" not in log
    assert all(token not in log for token in tokens.values())


async def test_missing_bad_revoked_and_disabled_credentials_get_401(
    server: Server, tokens: dict[str, str]
) -> None:
    async def status(token: str | None) -> int:
        headers = {"accept": "application/json, text/event-stream"}
        if token:
            headers["authorization"] = f"Bearer {token}"
        async with httpx2.AsyncClient() as http:
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            return (await http.post(f"{server.url}/mcp", json=request, headers=headers)).status_code

    assert await status(None) == 401
    assert await status("sp_not-a-token") == 401
    server.cli("token", "revoke", "bit")
    server.cli("agent", "disable", "eve")
    assert await status(tokens["bit"]) == 401
    assert await status(tokens["eve"]) == 401


async def test_whoami_reports_the_credential_and_nothing_secret(
    server: Server, tokens: dict[str, str]
) -> None:
    identities = {}
    for name in ("byte", "bit"):
        async with server.client(tokens[name]) as client:
            identities[name] = await call(client, "whoami")
            # The identity cannot be chosen by an argument.
            assert await error_code(client, "whoami", id="eve") == "invalid_argument"

    assert [identities[n]["id"] for n in ("byte", "bit")] == ["byte", "bit"]
    assert identities["byte"]["peers"] == [
        {
            "agent_id": "bit",
            "you_may_message": True,
            "you_may_delegate": True,
            "may_message_you": True,
            "may_delegate_to_you": True,
        }
    ]
    assert not any(token in str(identities) for token in tokens.values())


async def test_an_administrator_deletes_content_while_the_server_runs(
    server: Server, tokens: dict[str, str]
) -> None:
    send = {"recipient_id": "bit", "body": "synthetic", "idempotency_key": "once"}
    async with server.client(tokens["byte"]) as byte:
        message = await call(byte, "send_message", **send)
        assert server.cli("delete", "message", message["id"]) == (
            "deleted 1 message(s) and 0 task(s)"
        )
        assert await error_code(byte, "send_message", **send) == "not_found"
    async with server.client(tokens["bit"]) as bit:
        assert (await call(bit, "get_inbox"))["messages"] == []
    assert server.cli("purge") == "deleted 0 message(s) and 0 task(s)"


async def test_older_protocol_clients_are_served(server: Server, tokens: dict[str, str]) -> None:
    async with server.client(tokens["byte"], mode="legacy") as byte:
        assert byte.initialize_result is not None
        assert byte.initialize_result.protocol_version == "2025-11-25"
        assert len(await byte.list_tools()) == 13
        assert (await call(byte, "list_agents"))["agents"]


async def test_tools_declare_schemas_and_annotations(
    server: Server, tokens: dict[str, str]
) -> None:
    async with server.client(tokens["byte"]) as byte:
        tools = {tool.name: tool for tool in await byte.list_tools()}

    assert list(tools) == [
        "whoami",
        "list_agents",
        "send_message",
        "get_inbox",
        "acknowledge_message",
        "create_task",
        "list_tasks",
        "claim_task",
        "update_task",
        "complete_task",
        "fail_task",
        "cancel_task",
        "get_task",
    ]
    read_only = {name for name, t in tools.items() if t.annotations.read_only_hint}
    assert read_only == {"whoami", "list_agents", "get_inbox", "list_tasks", "get_task"}
    assert tools["cancel_task"].annotations.destructive_hint
    for tool in tools.values():
        assert tool.description and tool.output_schema
        assert tool.annotations.open_world_hint is False


async def test_simultaneous_claims_through_two_servers(
    server: Server, tokens: dict[str, str], tmp_path: Path
) -> None:
    second = Server(tmp_path, min_lease_seconds="1")
    second.start()
    try:
        async with server.client(tokens["byte"]) as byte:
            task = await call(
                byte, "create_task", assignee_id="bit", title="one", instructions="once"
            )
        async with server.client(tokens["bit"]) as a, second.client(tokens["bit"]) as b:
            claims = await asyncio.gather(*(call(client, "claim_task") for client in (a, b) * 8))
        assert [c["claimed"] for c in claims].count(True) == 1
        async with server.client(tokens["byte"]) as byte:
            assert (await call(byte, "get_task", task_id=task["id"]))["task"]["attempts"] == 1
    finally:
        second.stop()


WORKER = """
import asyncio, json, sys
from fastmcp import Client

async def main():
    async with Client(sys.argv[1], auth=sys.argv[2]) as client:
        claim = (await client.call_tool("claim_task", {"lease_seconds": 1})).structured_content
        print(json.dumps(claim), flush=True)
        await asyncio.sleep(60)

asyncio.run(main())
"""


async def test_a_crashed_worker_loses_its_lease(server: Server, tokens: dict[str, str]) -> None:
    async with server.client(tokens["byte"]) as byte:
        task = await call(
            byte, "create_task", assignee_id="bit", title="fragile", instructions="work"
        )
    worker = subprocess.Popen(
        [sys.executable, "-c", WORKER, f"{server.url}/mcp", tokens["bit"]],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert worker.stdout is not None
    lost = json.loads(worker.stdout.readline())
    worker.kill()
    worker.wait()
    await asyncio.sleep(1.2)

    async with server.client(tokens["bit"]) as bit:
        retry = await call(bit, "claim_task")
        assert (retry["task"]["id"], retry["task"]["attempts"]) == (task["id"], 2)
        stale = {"task_id": task["id"], "lease_token": lost["lease_token"]}
        assert await error_code(bit, "update_task", **stale) == "stale_lease"
        assert await error_code(bit, "complete_task", result=RESULT, **stale) == "stale_lease"
        held = {"task_id": task["id"], "lease_token": retry["lease_token"]}
        assert await error_code(bit, "complete_task", result=RESULT, **held) == "invalid_state"
        with pytest.raises(ToolError):
            await bit.call_tool("complete_task", {"result": RESULT, **held})


async def test_rate_limit_counts_malformed_calls(tmp_path: Path) -> None:
    server = Server(tmp_path, requests_per_minute="3")
    server.cli("agent", "add", "byte")
    token = server.cli("token", "issue", "byte")
    server.start()
    try:
        async with server.client(token) as byte:
            for _ in range(3):
                assert await error_code(byte, "get_task", wrong="x") == "invalid_argument"
            assert await error_code(byte, "list_agents") == "rate_limited"
    finally:
        server.stop()


async def test_malformed_requests_do_not_leak_content_into_logs(
    server: Server, tokens: dict[str, str]
) -> None:
    headers = {
        "accept": "application/json, text/event-stream",
        "authorization": f"Bearer {tokens['byte']}",
    }
    secret = "private-body-marker"
    bodies: list[str] = [
        f'{{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{{"name":1,"x":"{secret}"}}}}',
        f'{{"jsonrpc":"2.0","id":2,"method":"tools/call","params":"{secret}"}}',
        f'{{"jsonrpc":"2.0","method":"notifications/nonsense","params":{{"x":"{secret}"}}}}',
        f'{{"jsonrpc":"2.0","id":3,"result":"{secret}"}}',
        f"not json {secret}",
    ]
    async with httpx2.AsyncClient() as http:
        for body in bodies:
            response = await http.post(
                f"{server.url}/mcp",
                content=body,
                headers={**headers, "content-type": "application/json"},
            )
            assert response.status_code < 500
        oversized = await http.post(
            f"{server.url}/mcp",
            content="x" * 300_000,
            headers={**headers, "content-type": "application/json"},
        )
    assert oversized.status_code == 413
    assert secret not in server.log.read_text()
