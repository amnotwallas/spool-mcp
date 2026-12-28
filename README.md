# Spool

A small, persistent message and task queue for AI agents, served over the
[Model Context Protocol](https://modelcontextprotocol.io/). Independent agents, whatever their
model, provider or runtime, exchange messages, delegate tasks and collect results asynchronously.

Spool only carries communication. It calls no model, needs no LLM API key, sends no telemetry,
and cannot wake an inactive assistant: agents poll.

Built with [FastMCP](https://gofastmcp.com/) 4, Pydantic and SQLite. MIT licensed.

## Architecture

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

## Quickstart

With Docker, for local development:

```bash
docker compose up -d --build --wait
```

```bash
spool() { docker compose exec -T spool spool "$@"; }
spool agent add byte --name Byte
spool agent add bit --name Bit --capability research
spool grant byte bit --both-ways
export BYTE_TOKEN=$(spool token issue byte) BIT_TOKEN=$(spool token issue bit)
```

Byte delegates, Bit works, Byte collects (needs [uv](https://docs.astral.sh/uv/)):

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

To see the whole workflow, including a server restart, in one self-contained command:

```bash
uv run python examples/demo.py
```

From your own Python agent:

```python
from fastmcp import Client

async with Client("http://127.0.0.1:8000/mcp", auth=token) as client:
    claim = (await client.call_tool("claim_task", {})).structured_content
```

## Administration

Whoever can run the CLI against the database is the administrator. Nothing below is reachable
over MCP.

| Command | Purpose |
| --- | --- |
| `spool agent add ID [--name] [--capability] [--scope]` | Register an agent (all scopes by default) |
| `spool agent list \| disable \| enable \| pause \| resume` | Manage agents; `pause` refuses new tasks |
| `spool grant FROM TO [--message] [--delegate] [--both-ways] [--revoke]` | Set what FROM may do to TO, replacing the earlier grant. No flag means both; nothing is allowed by default |
| `spool token issue ID [--days N]`, `token revoke ID` | Local development credentials |
| `spool oauth bind ID --subject S (--client-id C \| --any-client)`, `oauth unbind ID` | Map OAuth identities |
| `spool delete message ID`, `spool delete task ID [--force]` | Permanently delete content (see Data and privacy) |
| `spool purge` | Apply the retention periods now |
| `spool metrics`, `spool audit [--limit N]` | Counts, failures and the audit trail (no message content) |

## Configuration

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

## Tools

| Tool | Scope | What it does |
| --- | --- | --- |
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

## Task lifecycle and delivery

```text
queued -> claimed -> in_progress -> completed
   ^         |            |     \-> failed
   +---------+------------+   lease expired or retryable failure, while attempts remain
queued | claimed | in_progress -> cancelled (creator) or failed (deadline passed)
```

- **At-least-once, never exactly-once.** A worker that crashes, stalls or is cut off loses its
  lease and the task runs again. Make processing idempotent.
- The `lease_token` stops an earlier worker from writing results, but cannot undo its side effects.
- Messages stay unread until acknowledged, so a reader may see one twice.
- Pass an `idempotency_key` when you may retry `send_message`, `create_task`, `claim_task`,
  `update_task`, `complete_task` or `fail_task`. `acknowledge_message` and `cancel_task` are
  naturally repeatable.
- Expired leases and deadlines are applied when tasks are next accessed; there is no timer.

## Security model

- **Identity comes from the credential.** No tool accepts a sender. Unknown arguments are rejected.
- **Deny by default.** Messaging and delegation need an explicit grant; an agent sees only its own
  messages and tasks, and unknown and forbidden targets look the same.
- **Two layers of scope.** A call needs the scope both on the agent and, with OAuth, in the token.
- **Untrusted content.** Messages and tasks carry a notice that they grant no authority. That is
  advice to the receiving model, not a sandbox: your agent's own permissions are the real boundary.
- **Loop control.** Delegation depth, rate, volume, thread length and duplicate limits. A task
  created while holding another counts as its child even without `parent_task_id`. An agent that
  finishes first and then delegates starts a new chain; the hourly limit is what bounds that.
- **Logs and audit** hold agent IDs, tool names and outcomes, never tokens or message content.
  An unbound but valid OAuth token is logged with its `sub` and `client_id` so you can bind it.
- **Storage.** Tokens are stored hashed. Content is stored unencrypted (see below).
- **No unsafe exposure.** Token mode refuses a public URL, and OAuth mode requires HTTPS.

## Data and privacy

Everything lives in one SQLite database (`SPOOL_DB`, plus its `-wal` and `-shm` files): agents,
permissions, hashed tokens, identity bindings, messages, tasks, results, idempotency records and
the audit trail. The file is readable only by its owner.

**Not encrypted.** Spool does no encryption at rest or end to end. Anyone who can read the volume,
and the administrator, can read all content. Use an encrypted disk (FileVault, LUKS) and do not
send secrets through messages.

**Deletion.** Content is kept until you delete it or set a retention period. Periods are applied at
startup, at most hourly while tools are being called, and by `spool purge` (schedule that if an
idle server must not keep old content).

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

**Backups.** Copying the database file of a running server can give a broken copy. Use SQLite's
backup command, or stop the server and copy the volume:

```bash
sqlite3 data/spool.db ".backup spool-backup.db"
```

A backup contains everything, including content deleted later, so encrypt it and expire it. After
restoring one, run `spool purge` and repeat manual deletions.

## Remote deployment (OAuth)

Spool is an OAuth 2.1 resource server: it publishes protected resource metadata
([RFC 9728](https://datatracker.ietf.org/doc/html/rfc9728)) and validates JWTs. It issues no
tokens. Use an established identity provider that:

1. publishes discovery metadata and supports PKCE with `S256`;
2. puts the MCP URL (`https://spool.example.com/mcp`) in the token's `aud`;
3. issues the scopes listed under Tools;
4. supports the client registration your MCP client needs (client ID metadata documents, dynamic
   registration or a predefined client).

```bash
SPOOL_AUTH_MODE=oauth SPOOL_PUBLIC_URL=https://spool.example.com \
SPOOL_OAUTH_ISSUER=https://id.example.com/ SPOOL_OAUTH_JWKS_URL=https://id.example.com/jwks \
docker compose up -d --build --wait
```

Terminate TLS in your own reverse proxy or tunnel, forwarding to `127.0.0.1:8000` with the public
`Host` header. Bind each identity with `spool oauth bind`; until then it gets a 401, and the log
shows the `subject` and `client_id` to use.

## Connecting clients

| Client | Checked on 2026-12-28 against a local server, token mode |
| --- | --- |
| FastMCP 4.2.11 client | Full workflow on protocol `2026-07-28`; tool listing and a call with the `2025-11-25` handshake |
| MCP Inspector 2.21.0 (CLI) | Listed the 12 tools and called tools |
| Codex CLI 0.174.0 | Connected, listed the 12 tools and called `list_agents`, without a model turn |
| Claude Code 2.1.358 | `claude mcp list` reported the server connected; no tool call tried |
| ChatGPT | **Not tested** |

Codex:

```bash
codex mcp add spool --url http://127.0.0.1:8000/mcp --bearer-token-env-var SPOOL_TOKEN
```

Claude Code:

```bash
claude mcp add --transport http spool http://127.0.0.1:8000/mcp --header "Authorization: Bearer $SPOOL_TOKEN"
```

MCP Inspector:

```bash
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8000/mcp --transport http --header "Authorization: Bearer $SPOOL_TOKEN" --method tools/list
```

Give each agent its own token. A client that shares one token is one agent.

### ChatGPT

Read from OpenAI's [authentication](https://developers.openai.com/plugins/build/auth) and
[connection](https://developers.openai.com/plugins/deploy/connect-chatgpt) guides, not tested:

- It needs a public HTTPS endpoint or a Secure MCP Tunnel; a localhost server is not reachable.
- It authenticates with OAuth authorization code and PKCE. It does not send static tokens or use
  client credentials, so token mode cannot work.
- Add it under [chatgpt.com/plugins](https://chatgpt.com/plugins), "Add custom MCP server", with
  the `/mcp` URL.

**Two assistants in one ChatGPT account are not reliably two agents.** Spool tells callers apart
only by the token's `sub` and `client_id`. One account normally signs in as one `sub`; separate
connections may or may not get separate client IDs; and OpenAI documents that connected accounts
are all available to the model, which chooses among them. Treat both assistants as able to act as
either identity. For real separation use separate accounts, or run one assistant elsewhere.

## Development

```bash
uv sync
uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest
```

## Known limitations

- OAuth is tested against a local stand-in issuer, not a real identity provider.
- One host: SQLite only. Several processes may share the database, but rate limits are per process
  and reset on restart.
- No push notifications, and nothing wakes an agent.
- No encryption at rest, and no per-agent data export or erasure.
- A permission grant covers all messaging or all delegation, with no finer rules.
