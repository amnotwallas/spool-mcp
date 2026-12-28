"""The SQLite schema."""

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE agents (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    capabilities TEXT NOT NULL,
    scopes TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    accepting_work INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_seen_at TEXT
);
CREATE TABLE tokens (
    token_hash TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    created_at TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT
);
CREATE TABLE identities (
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    client_id TEXT NOT NULL,  -- empty string: any client of this subject
    agent_id TEXT NOT NULL REFERENCES agents(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY (issuer, subject, client_id)
);
CREATE TABLE permissions (
    from_agent TEXT NOT NULL REFERENCES agents(id),
    to_agent TEXT NOT NULL REFERENCES agents(id),
    can_message INTEGER NOT NULL,
    can_delegate INTEGER NOT NULL,
    PRIMARY KEY (from_agent, to_agent)
);
CREATE TABLE tasks (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    creator_id TEXT NOT NULL REFERENCES agents(id),
    assignee_id TEXT NOT NULL REFERENCES agents(id),
    title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    context TEXT NOT NULL,
    expected_deliverables TEXT NOT NULL,
    priority INTEGER NOT NULL,
    deadline TEXT,
    status TEXT NOT NULL,
    parent_task_id TEXT REFERENCES tasks(id),
    depth INTEGER NOT NULL,
    correlation_id TEXT,
    attempts INTEGER NOT NULL,
    max_attempts INTEGER NOT NULL,
    lease_token TEXT,
    lease_expires_at TEXT,
    progress_percent INTEGER,
    progress_note TEXT,
    result TEXT,
    failure_code TEXT,
    failure_reason TEXT,
    cancel_reason TEXT,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    claimed_at TEXT,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX tasks_queue ON tasks(assignee_id, status, priority DESC, seq);
CREATE INDEX tasks_creator ON tasks(creator_id, seq);
CREATE INDEX tasks_lease ON tasks(status, lease_expires_at);
CREATE TABLE task_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    at TEXT NOT NULL,
    agent_id TEXT,
    event TEXT NOT NULL,
    status TEXT NOT NULL,
    progress_percent INTEGER,
    note TEXT
);
CREATE INDEX task_events_task ON task_events(task_id, seq);
CREATE TABLE messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    sender_id TEXT NOT NULL REFERENCES agents(id),
    recipient_id TEXT NOT NULL REFERENCES agents(id),
    body TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    reply_to TEXT REFERENCES messages(id),
    correlation_id TEXT,
    task_id TEXT REFERENCES tasks(id),
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    acknowledged_at TEXT
);
CREATE INDEX messages_recipient ON messages(recipient_id, acknowledged_at, seq);
CREATE INDEX messages_sender ON messages(sender_id, created_at);
CREATE INDEX messages_thread ON messages(thread_id, seq);
CREATE INDEX messages_task ON messages(task_id, seq);
CREATE TABLE idempotency (
    agent_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (agent_id, operation, key)
);
CREATE TABLE audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    agent_id TEXT,
    action TEXT NOT NULL,
    target_id TEXT,
    outcome TEXT NOT NULL
);
"""
