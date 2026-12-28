"""Runs the real server and CLI as subprocesses for the end-to-end tests."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from fastmcp import Client

SPOOL = [sys.executable, "-m", "spool_mcp.cli"]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


class Server:
    def __init__(self, directory: Path, **env: str) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = directory / f"server-{self.port}.log"
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("SPOOL_", "FASTMCP_"))},
            "SPOOL_DB": str(directory / "spool.db"),
            "SPOOL_PORT": str(self.port),
            **{f"SPOOL_{name.upper()}": value for name, value in env.items()},
        }
        self.process: subprocess.Popen[bytes] | None = None

    def cli(self, *arguments: str) -> str:
        completed = subprocess.run(
            [*SPOOL, *arguments], env=self.env, check=True, capture_output=True, text=True
        )
        return completed.stdout.strip()

    def start(self) -> None:
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(
                [*SPOOL, "serve"], env=self.env, stdout=log, stderr=subprocess.STDOUT
            )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                break
            try:
                with urlopen(f"{self.url}/healthz", timeout=1):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"server did not start:\n{self.log.read_text()}")

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            self.process.wait(timeout=20)
            self.process = None

    def kill(self) -> None:
        """Stop without any chance to clean up, as in a crash."""
        if self.process is not None:
            self.process.kill()
            self.process.wait(timeout=20)
            self.process = None

    def client(self, token: str, **options: Any) -> Client[Any]:
        return Client(f"{self.url}/mcp", auth=token, **options)


async def call(client: Client[Any], tool: str, /, **arguments: Any) -> dict[str, Any]:
    """Call a tool that is expected to succeed."""
    result = await client.call_tool(tool, arguments)
    assert result.structured_content is not None
    return result.structured_content


async def error_code(client: Client[Any], tool: str, /, **arguments: Any) -> str:
    """Call a tool that is expected to fail and return its error code."""
    result = await client.call_tool(tool, arguments, raise_on_error=False)
    assert result.is_error, result.structured_content
    code: str = json.loads(result.content[0].text)["error"]["code"]  # type: ignore[union-attr]
    return code
