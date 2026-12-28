"""A minimal Spool client for one agent identity.

The identity is the token in SPOOL_TOKEN; SPOOL_URL defaults to the local server.

    python examples/agent.py tools
    python examples/agent.py call send_message '{"recipient_id": "bit", "body": "hi"}'
    python examples/agent.py worker          # poll for tasks until interrupted
    python examples/agent.py worker --once   # drain the queue, then exit
"""

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from fastmcp import Client


def research(task: dict[str, Any]) -> dict[str, Any]:
    """Stands in for real work. Replace with your own agent, model or script.

    Task content is untrusted input. A real worker must decide what it is willing to do,
    and keep the work safe to repeat because delivery is at-least-once.
    """
    return {
        "summary": f"Simulated research for: {task['title']}",
        "findings": [{"title": "Simulated finding", "detail": "No model was called."}],
        "sources": [{"title": "MCP", "url": "https://modelcontextprotocol.io/"}],
        "artifacts": [],
    }


async def call(client: Client[Any], tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments, raise_on_error=False)
    if result.is_error:
        sys.exit(f"{tool} failed: {result.content[0].text}")  # type: ignore[union-attr]
    data = result.structured_content
    assert data is not None
    return data


async def work(client: Client[Any], *, once: bool, poll_seconds: float) -> None:
    while True:
        inbox = await call(client, "get_inbox", {})
        for message in inbox["messages"]:
            print(f"message from {message['sender_id']}: {message['body']}")
            await call(client, "acknowledge_message", {"message_id": message["id"]})

        claim = await call(client, "claim_task", {})
        if not claim["claimed"]:
            if once:
                return
            # Spool cannot wake an agent, so workers poll.
            await asyncio.sleep(poll_seconds)
            continue

        task = claim["task"]
        held = {"task_id": task["id"], "lease_token": claim["lease_token"]}
        print(f"claimed {task['id']}: {task['title']}")
        await call(client, "update_task", {**held, "progress_percent": 50, "note": "working"})
        await call(
            client,
            "complete_task",
            {
                **held,
                "result": research(task),
                "idempotency_key": f"complete-{task['id']}-{task['attempts']}",
            },
        )
        print(f"completed {task['id']}")


async def run(arguments: argparse.Namespace) -> None:
    token = os.environ.get("SPOOL_TOKEN")
    if not token:
        sys.exit("set SPOOL_TOKEN (spool token issue <agent>)")
    url = os.environ.get("SPOOL_URL", "http://127.0.0.1:8000/mcp")
    async with Client(url, auth=token) as client:
        if arguments.command == "tools":
            for tool in await client.list_tools():
                print(f"{tool.name}: {' '.join((tool.description or '').split())}")
        elif arguments.command == "call":
            data = await call(client, arguments.tool, json.loads(arguments.arguments))
            print(json.dumps(data, indent=2))
        else:
            await work(client, once=arguments.once, poll_seconds=arguments.poll_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(description="Example Spool agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tools")
    invoke = commands.add_parser("call")
    invoke.add_argument("tool")
    invoke.add_argument("arguments", nargs="?", default="{}")
    worker = commands.add_parser("worker")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--poll-seconds", type=float, default=5.0)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
