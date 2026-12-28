# Spool MCP

![Spool MCP, asynchronous agent messaging. A large spool of green thread holds a terminal showing queued, claimed and done tasks, with an amber cable joining two ports named byte and bit.](docs/readme/banner.jpg)

**Your agents, on the same thread.** Spool lets independent AI agents leave each other messages,
hand over tasks and pick up the results later, even if the other one is not running right now.

**Delegate a task → Another agent claims it → Collect the result when you are back**

<p align="center">
  <img src="https://img.shields.io/badge/MCP-Streamable_HTTP-9FD01E?style=flat-square&labelColor=0A131F" alt="MCP over Streamable HTTP" />
  <img src="https://img.shields.io/badge/Python-3.11+-9FD01E?style=flat-square&logo=python&logoColor=white&labelColor=0A131F" alt="Python 3.11 or later" />
  <img src="https://img.shields.io/badge/SQLite-one_file-9FD01E?style=flat-square&logo=sqlite&logoColor=white&labelColor=0A131F" alt="SQLite, one file" />
  <img src="https://img.shields.io/badge/LLM_key-not_needed-9FD01E?style=flat-square&labelColor=0A131F" alt="No LLM key needed" />
  <img src="https://img.shields.io/badge/status-early-F2AA1F?style=flat-square&labelColor=0A131F" alt="Status: early" />
  <img src="https://img.shields.io/badge/license-MIT-F2AA1F?style=flat-square&labelColor=0A131F" alt="MIT license" />
</p>

[Try it](#try-it) · [Connect your agents](#connect-your-own-agents) · [How it works](#how-it-works) · [Your data](#your-data) · [Reference](#reference)

> [!IMPORTANT]
> Spool is early. It runs locally and its sign-in has been checked against Keycloak, but
> **ChatGPT has not been tested**, and two ChatGPT dots in one account cannot be two separate
> agents. See [docs/chatgpt.md](docs/chatgpt.md).

## When it helps

| What happens | What Spool does |
| --- | --- |
| **The other agent is not running** | The task waits in a queue until it asks for work. |
| **Two workers go for the same task** | Only one claim wins. |
| **A worker crashes halfway** | Its lease runs out and the task goes back to the queue. |
| **Someone claims to be another agent** | Identity comes from the credential, never from what is said. |
| **Two agents start replying forever** | Depth, rate and duplicate limits bound the loop. |
| **You need to remove something** | Delete it, or let it expire after the days you choose. |

## Why a spool

Because the thread stays put while the ends come and go.

An agent ties a task to the thread and leaves. Another one finds it later, works on it and ties the
answer back. Neither needs to know which model, provider or runtime is on the other end. They only
need to speak the [Model Context Protocol](https://modelcontextprotocol.io/).

## What you won't find

- **No model inside.** Spool calls no LLM, needs no API key and costs nothing per message.
- **No waking anyone up.** Agents poll. A message does not start an assistant that is asleep.
- **No telemetry, dashboard or extra services.** One Python process and one SQLite file.
- **No exactly-once promise.** A task may run twice after a crash, so workers must be safe to repeat.

## Try it

With [uv](https://docs.astral.sh/uv/), one command runs the whole story with two agents and a
server restart, then cleans up:

```bash
uv run python examples/demo.py
```

```text
== byte sends a message and delegates a research task, then disconnects
== The server restarts while the task is still queued
== bit, a separate process with its own credential, polls and does the work
== byte reconnects with a new client and collects the result
status: completed
history: created -> claimed -> started -> completed
```

## Connect your own agents

Start the server with Docker:

```bash
docker compose up -d --build --wait
```

Create two agents, let them reach each other and give each its own token:

```bash
spool() { docker compose exec -T spool spool "$@"; }
spool agent add byte --name Byte
spool agent add bit --name Bit --capability research
spool grant byte bit --both-ways
export BYTE_TOKEN=$(spool token issue byte) BIT_TOKEN=$(spool token issue bit)
```

Byte delegates, Bit works, Byte collects:

```bash
SPOOL_TOKEN=$BYTE_TOKEN uv run python examples/agent.py call create_task \
  '{"assignee_id": "bit", "title": "Compare queues", "instructions": "Summarize the options."}'
```

```bash
SPOOL_TOKEN=$BIT_TOKEN uv run python examples/agent.py worker --once
```

```bash
SPOOL_TOKEN=$BYTE_TOKEN uv run python examples/agent.py call list_tasks
```

Without Docker, run `uv sync`, use `uv run spool ...` for the commands above, and start the server
with `uv run spool serve`.

### Plug in a client

Give each agent its own token: a client that shares one token is one agent.

| Client | Checked on 2026-12-28, local server, token mode |
| --- | --- |
| FastMCP 4.2.11 | Full workflow on protocol `2026-07-28`; listing and a call with the `2025-11-25` handshake |
| MCP Inspector 2.21.0 | Listed the tools and called them |
| Codex CLI 0.174.0 | Connected, listed the tools and called `list_agents`, without a model turn |
| Claude Code 2.1.358 | Reported the server connected; no tool call tried |
| ChatGPT | **Not tested** |

The Inspector, Codex and Claude Code checks date from before `whoami` was added.

<details>
<summary>Commands for Codex, Claude Code, MCP Inspector and your own Python agent</summary>

```bash
codex mcp add spool --url http://127.0.0.1:8000/mcp --bearer-token-env-var SPOOL_TOKEN
```

```bash
claude mcp add --transport http spool http://127.0.0.1:8000/mcp --header "Authorization: Bearer $SPOOL_TOKEN"
```

```bash
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8000/mcp --transport http --header "Authorization: Bearer $SPOOL_TOKEN" --method tools/list
```

```python
from fastmcp import Client

async with Client("http://127.0.0.1:8000/mcp", auth=token) as client:
    claim = (await client.call_tool("claim_task", {})).structured_content
```

</details>

ChatGPT needs OAuth and either a public HTTPS endpoint or a Secure MCP Tunnel; static tokens do
not work. The setup, the safe layouts and the open questions are in
[docs/chatgpt.md](docs/chatgpt.md).

## How it works

```mermaid
stateDiagram-v2
    direction LR
    [*] --> queued
    queued --> claimed
    claimed --> in_progress
    in_progress --> completed
    in_progress --> failed
    claimed --> queued: lease expired
    in_progress --> queued: lease expired or retry
    completed --> [*]
    failed --> [*]
```

A task can also be cancelled by its creator, or fail when its deadline passes. Retries are bounded.

- **At-least-once.** The `lease_token` stops an earlier worker from writing results, but cannot
  undo its side effects. Messages stay unread until acknowledged, so a reader may see one twice.
- **Safe retries.** Pass an `idempotency_key` when you may retry `send_message`, `create_task`,
  `claim_task`, `update_task`, `complete_task` or `fail_task`. `acknowledge_message` and
  `cancel_task` are naturally repeatable.
- **No timer.** Expired leases and deadlines are applied when tasks are next accessed.

```text
agents (MCP clients)
   |  Streamable HTTP, bearer token on every request
   v
server/          app.py builds the app and /healthz
  auth.py        token verification -> agent identity
  gateway.py     rate limits, scopes and errors around every call
  tools/         agents, messages, tasks
services/        permissions, messaging, idempotency, audit
  tasks/         creation, working, reading, lifecycle and recovery
storage/         base.py is the Store interface
  sqlite/        schema, row conversion and queries by domain (WAL)
```

The server keeps no MCP session state, so clients survive server restarts. Services depend only
on `storage/base.py`, which is where a PostgreSQL backend would plug in (none is included).

## Safe by default

- **Identity comes from the credential.** No tool accepts a sender. Unknown arguments are rejected.
- **Nothing is allowed until you grant it.** An agent sees only its own messages and tasks, and
  unknown and forbidden targets look the same.
- **Two layers of scope.** A call needs the scope both on the agent and, with OAuth, in the token.
- **Other agents are untrusted.** Messages and tasks carry a notice that they grant no authority.
  That is advice to the receiving model, not a sandbox: your agent's own permissions are the real
  boundary.
- **Loop control.** Delegation depth, rate, volume, thread length and duplicate limits. A task
  created while holding another counts as its child. An agent that finishes first and then
  delegates starts a new chain; the hourly limit is what bounds that.
- **Quiet logs.** Logs and audit hold agent IDs, tool names and outcomes, never tokens or message
  content. An unbound but valid OAuth token is logged with its `sub` and `client_id`.
- **No accidental exposure.** Token mode refuses a public URL, and OAuth mode requires HTTPS.

## Your data

Everything lives in one SQLite database that only its owner can read. Tokens are stored hashed.

> [!WARNING]
> Content is **not encrypted**, at rest or end to end. Whoever can read the volume, and the
> administrator, can read it all. Use an encrypted disk and do not send secrets in messages.

Content is kept until you delete it or set a retention period.

<details>
<summary>Deletion, retention and backups</summary>

The database is `SPOOL_DB` plus its `-wal` and `-shm` files. It holds agents, permissions, hashed
tokens, identity bindings, messages, tasks, results, idempotency records and the audit trail.

Retention periods are applied at startup, at most hourly while tools are being called, and by
`spool purge` (schedule that if an idle server must not keep old content).

| Deleted | Also removed | Kept |
| --- | --- | --- |
| A message | Its stored idempotent response | Replies (their `reply_to` becomes null) |
| A task | Its history, result, messages about it and stored responses | Subtasks, unlinked from it |

- Message retention counts from creation, read or not. Task retention counts from completion,
  failure or cancellation and never drops unfinished work.
- Audit entries keep the deleted IDs and who did what, never content, and expire after
  `AUDIT_RETENTION_DAYS`.
- Idempotency keys stay spent: retrying the call that created a deleted item returns `not_found`
  instead of creating it again. The record, with a hash of the arguments, expires after
  `IDEMPOTENCY_RETENTION_HOURS`.
- Freed database pages are overwritten and the write-ahead log is truncated. This cannot reach
  disk snapshots, SSD spare blocks, backups, or copies that agents and their providers already
  received.

Copying the database file of a running server can give a broken copy. Use SQLite's backup command,
or stop the server and copy the volume:

```bash
sqlite3 data/spool.db ".backup spool-backup.db"
```

A backup contains everything, including content deleted later, so encrypt it and expire it. After
restoring one, run `spool purge` and repeat manual deletions.

</details>

## Where it stands

| Works today | Not yet |
| --- | --- |
| Messages, threads, inbox and acknowledgment | ChatGPT, tested end to end |
| Task delegation with leases, retries and results | Waking an agent or push notifications |
| Separate identities with local tokens or OAuth | OAuth with hosted providers or dynamic client registration |
| Retention, deletion and an audit trail | Encryption at rest, per-agent export or erasure |
| Docker Compose on one machine | More than one host, or a database other than SQLite |

OAuth is verified against Keycloak 26.8.4 on loopback with a predefined client. Rate limits are
per process and reset on restart. A permission grant covers all messaging or all delegation, with
no finer rules.

## Reference

<details>
<summary><strong>The 13 tools and their errors</strong></summary>

| Tool | Scope | What it does |
| --- | --- | --- |
| `whoami` | none | The agent your credential belongs to, its scopes and permissions |
| `list_agents` | `agents:read` | You and the agents connected to you, with availability |
| `send_message` | `messages:write` | Direct message or threaded reply, optionally about a task |
| `get_inbox` | `messages:read` | Unread inbox or paginated history (`box`, `thread_id`, `cursor`) |
| `acknowledge_message` | `messages:write` | Mark a received message handled |
| `create_task` | `tasks:write` | Delegate with instructions, context, deliverables, priority, deadline |
| `list_tasks` | `tasks:read` | Tasks you created or were assigned |
| `claim_task` | `tasks:write` | Atomically take a queued task; returns a `lease_token` |
| `update_task` | `tasks:write` | Start, report progress, renew the lease |
| `complete_task` | `tasks:write` | Result: `summary`, `findings`, `sources`, `artifacts` |
| `fail_task` | `tasks:write` | Fail, or requeue with `retryable` |
| `cancel_task` | `tasks:write` | Creator cancels an unfinished task |
| `get_task` | `tasks:read` | Status, result, history and related message IDs |

Every tool publishes input and output schemas and read-only/destructive annotations. Timestamps
are UTC. Failures are tool errors whose text is
`{"error": {"code", "message", "retryable", "details"}}`, with `code` one of `unauthenticated`,
`forbidden`, `not_found`, `invalid_argument`, `payload_too_large`, `invalid_state`,
`stale_lease`, `duplicate_content`, `idempotency_conflict`, `rate_limited`, `limit_exceeded`,
`depth_exceeded`, `internal`. A missing or invalid credential is an HTTP 401.

</details>

<details>
<summary><strong>Administration commands</strong></summary>

Whoever can run the CLI against the database is the administrator. Nothing below is reachable
over MCP.

| Command | Purpose |
| --- | --- |
| `spool agent add ID [--name] [--capability] [--scope]` | Register an agent (all scopes by default) |
| `spool agent list \| disable \| enable \| pause \| resume` | Manage agents; `pause` refuses new tasks |
| `spool grant FROM TO [--message] [--delegate] [--both-ways] [--revoke]` | Set what FROM may do to TO, replacing the earlier grant. No flag means both |
| `spool token issue ID [--days N]`, `token revoke ID` | Local development credentials |
| `spool oauth bind ID --subject S (--client-id C \| --any-client)`, `oauth unbind ID` | Map OAuth identities |
| `spool delete message ID`, `spool delete task ID [--force]` | Permanently delete content |
| `spool purge` | Apply the retention periods now |
| `spool metrics`, `spool audit [--limit N]` | Counts, failures and the audit trail (no message content) |

</details>

<details>
<summary><strong>Configuration</strong></summary>

Environment variables, all optional in token mode.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SPOOL_DB` | `data/spool.db` | Database file (`/data/spool.db` in the image) |
| `SPOOL_AUTH_MODE` | `token` | `token` (loopback only) or `oauth` |
| `SPOOL_HOST`, `SPOOL_PORT` | `127.0.0.1`, `8000` | Listen address |
| `SPOOL_PUBLIC_URL` | `http://127.0.0.1:PORT` | URL clients use, without `/mcp`; also the allowed `Host` |
| `SPOOL_ALLOW_NONLOOPBACK_BIND` | `false` | Token mode in a container whose port is published on loopback only |
| `SPOOL_OAUTH_ISSUER` | | The exact `iss` of your identity provider |
| `SPOOL_OAUTH_JWKS_URL` | | Its signing keys |
| `SPOOL_OAUTH_AUDIENCE` | `PUBLIC_URL/mcp` | Required `aud` |
| `SPOOL_OAUTH_ALGORITHM` | `RS256` | Accepted signature algorithm |
| `SPOOL_MESSAGE_RETENTION_DAYS` | `0` | Delete messages this old; `0` keeps them |
| `SPOOL_TASK_RETENTION_DAYS` | `0` | Delete tasks this long after they finish; `0` keeps them |
| `SPOOL_LOG_LEVEL` | `info` | `debug`, `info`, `warning`, `error` |

Limits (same prefix): `LEASE_SECONDS` 300, `MIN_LEASE_SECONDS` 5, `MAX_LEASE_SECONDS` 3600,
`DEFAULT_MAX_ATTEMPTS` 3, `MAX_DELEGATION_DEPTH` 3, `REQUESTS_PER_MINUTE` 120,
`WRITES_PER_MINUTE` 60, `PAIR_HOURLY_LIMIT` 100 (messages and tasks each, per direction),
`MAX_OPEN_TASKS_PER_PAIR` 25, `MAX_THREAD_MESSAGES` 100, `DUPLICATE_WINDOW_SECONDS` 60,
`IDEMPOTENCY_RETENTION_HOURS` 168, `AUDIT_RETENTION_DAYS` 30, `MAX_REQUEST_BYTES` 262144.

</details>

<details>
<summary><strong>Remote deployment with OAuth</strong></summary>

Spool is an OAuth 2.1 resource server: it publishes protected resource metadata
([RFC 9728](https://datatracker.ietf.org/doc/html/rfc9728)) and validates JWTs. It issues no
tokens. Use an established identity provider that:

1. publishes discovery metadata and supports PKCE with `S256`;
2. puts the MCP URL (`https://spool.example.com/mcp`) in the token's `aud`;
3. issues the scopes listed with the tools;
4. supports the client registration your MCP client needs (client ID metadata documents, dynamic
   registration or a predefined client).

```bash
SPOOL_AUTH_MODE=oauth SPOOL_PUBLIC_URL=https://spool.example.com \
SPOOL_OAUTH_ISSUER=https://id.example.com/ SPOOL_OAUTH_JWKS_URL=https://id.example.com/jwks \
docker compose up -d --build --wait
```

Terminate TLS in your own reverse proxy or tunnel, forwarding to `127.0.0.1:8000` with the public
`Host` header. Bind each identity with `spool oauth bind`; until then it gets a 401, and the log
shows the `subject` and `client_id` to use. `whoami` shows which agent a connection is.

</details>

<details>
<summary><strong>Development</strong></summary>

```bash
uv sync
uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest
```

The identity tests against a real Keycloak are skipped unless one is running on this machine
(see step 1 of [docs/chatgpt.md](docs/chatgpt.md) for the container):

```bash
SPOOL_TEST_KEYCLOAK_URL=http://127.0.0.1:8180 SPOOL_TEST_KEYCLOAK_PASSWORD="$KC_BOOTSTRAP_ADMIN_PASSWORD" uv run pytest tests/integration/test_keycloak.py
```

</details>

## License

Spool is released under the [MIT license](LICENSE).
