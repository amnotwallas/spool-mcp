"""Two agents with separate credentials collaborating through a real server.

Run with: uv run python examples/demo.py
It uses a temporary database and a random local port, and removes both afterwards.
"""

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from agent import call
from fastmcp import Client

SPOOL = [sys.executable, "-m", "spool_mcp.cli"]
AGENT = [sys.executable, str(Path(__file__).with_name("agent.py"))]


def say(step: str) -> None:
    print(f"\n== {step}", flush=True)


def spool(env: dict[str, str], *arguments: str) -> str:
    done = subprocess.run([*SPOOL, *arguments], env=env, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def start(env: dict[str, str], health_url: str, log: Path) -> subprocess.Popen[bytes]:
    with log.open("ab") as output:
        server = subprocess.Popen([*SPOOL, "serve"], env=env, stdout=output, stderr=output)
    for _ in range(200):
        try:
            with urlopen(health_url, timeout=1):
                return server
        except OSError:
            time.sleep(0.1)
    server.kill()
    sys.exit(f"the server did not start:\n{log.read_text()}")


async def main() -> None:
    with tempfile.TemporaryDirectory() as directory, socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        env = {k: v for k, v in os.environ.items() if not k.startswith("SPOOL_")}
        env |= {"SPOOL_DB": f"{directory}/demo.db", "SPOOL_PORT": str(port)}
        url = f"http://127.0.0.1:{port}/mcp"
        health = f"http://127.0.0.1:{port}/healthz"
        log = Path(directory, "server.log")

        say("The administrator registers byte and bit and connects them")
        for agent in ("byte", "bit"):
            spool(env, "agent", "add", agent)
        spool(env, "grant", "byte", "bit", "--both-ways")
        tokens = {a: spool(env, "token", "issue", a) for a in ("byte", "bit")}

        server = start(env, health, log)
        try:
            say("byte sends a message and delegates a research task, then disconnects")
            async with Client(url, auth=tokens["byte"]) as byte:
                await call(
                    byte, "send_message", {"recipient_id": "bit", "body": "Research, please"}
                )
                task: dict[str, Any] = await call(
                    byte,
                    "create_task",
                    {
                        "assignee_id": "bit",
                        "title": "How should two assistants share work?",
                        "instructions": "Summarize the options with sources.",
                        "expected_deliverables": ["summary", "sources"],
                    },
                )
            print(f"queued {task['id']}")

            say("The server restarts while the task is still queued")
            server.terminate()
            server.wait()
            server = start(env, health, log)

            say("bit, a separate process with its own credential, polls and does the work")
            subprocess.run(
                [*AGENT, "worker", "--once"],
                env=env | {"SPOOL_URL": url, "SPOOL_TOKEN": tokens["bit"]},
                check=True,
            )

            say("byte reconnects with a new client and collects the result")
            async with Client(url, auth=tokens["byte"]) as byte:
                detail = await call(byte, "get_task", {"task_id": task["id"]})
            print(f"status: {detail['task']['status']}")
            print(f"summary: {detail['task']['result']['summary']}")
            print("history: " + " -> ".join(e["event"] for e in detail["events"]))
        finally:
            server.terminate()
            server.wait()


if __name__ == "__main__":
    asyncio.run(main())
