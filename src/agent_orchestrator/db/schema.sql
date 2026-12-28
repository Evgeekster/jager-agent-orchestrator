CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '3');

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    repo TEXT NOT NULL,
    remote_url TEXT NOT NULL,
    base_branch TEXT NOT NULL DEFAULT 'main',
    enabled_steps TEXT NOT NULL,           -- JSON list
    protected_paths TEXT NOT NULL,         -- JSON list
    max_returns INTEGER NOT NULL DEFAULT 3,
    notify_channel TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    sandbox_ro_paths TEXT NOT NULL DEFAULT '[]',   -- JSON list
    secret_exceptions TEXT NOT NULL DEFAULT '[]'   -- JSON list
);

CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    position INTEGER NOT NULL,
    name TEXT NOT NULL,
    command TEXT NOT NULL,
    timeout_s INTEGER NOT NULL DEFAULT 600
);

CREATE TABLE IF NOT EXISTS agents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    cli TEXT NOT NULL DEFAULT 'claude',
    model TEXT NOT NULL,
    prompt TEXT NOT NULL,
    allowed_tools TEXT NOT NULL,           -- JSON list
    disallowed_tools TEXT NOT NULL DEFAULT '[]',
    timeout_s INTEGER NOT NULL DEFAULT 1800,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS agents_one_active_per_role
    ON agents(project_id, role) WHERE active = 1;

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL,     -- JSON list
    state TEXT NOT NULL DEFAULT 'QUEUED',
    paused INTEGER NOT NULL DEFAULT 0,
    returns INTEGER NOT NULL DEFAULT 0,
    crashes INTEGER NOT NULL DEFAULT 0,
    branch TEXT,
    base_commit TEXT,
    head_commit TEXT,
    pr_url TEXT,
    cost_usd REAL NOT NULL DEFAULT 0,
    blocked_reason TEXT,
    blocked_step TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    tainted INTEGER NOT NULL DEFAULT 0     -- a secret is in the branch history
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    agent_id INTEGER REFERENCES agents(id),
    step TEXT NOT NULL,
    number INTEGER NOT NULL,
    status TEXT NOT NULL,
    outcome TEXT,
    summary TEXT,
    cost_usd REAL NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    agent_snapshot TEXT,                   -- JSON object
    base_sha TEXT,                         -- clone HEAD before the attempt
    commit_sha TEXT,                       -- HEAD after its checkpoint
    prompt TEXT,                           -- NULL: not recorded
    input_finding_ids TEXT,                -- JSON list; NULL: not recorded
    error TEXT,                            -- step failure text
    UNIQUE (task_id, step, number)
);

CREATE TABLE IF NOT EXISTS logs (
    attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    seq INTEGER NOT NULL,
    ts TEXT NOT NULL,
    stream TEXT NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (attempt_id, seq)
);

CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    severity TEXT NOT NULL,
    file TEXT,
    line INTEGER,
    scenario TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    detail TEXT,
    introduced_commit TEXT,
    introduced_attempt_id INTEGER REFERENCES attempts(id),
    attribution TEXT NOT NULL DEFAULT 'unknown',
    snippet TEXT,
    commit_subject TEXT,
    category TEXT,
    origin_file TEXT                       -- the file's name in introduced_commit, if renamed since
);
CREATE INDEX IF NOT EXISTS findings_introduced_attempt ON findings(introduced_attempt_id);

CREATE TABLE IF NOT EXISTS commits (
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    sha TEXT NOT NULL,
    parent TEXT NOT NULL,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    subject TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    files TEXT NOT NULL,                   -- JSON list of CommitFile
    files_omitted INTEGER NOT NULL DEFAULT 0,
    diff TEXT NOT NULL,
    diff_truncated INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS commits_sha ON commits(sha);
CREATE INDEX IF NOT EXISTS commits_task ON commits(task_id);

CREATE TABLE IF NOT EXISTS attempt_events (
    attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    seq INTEGER NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    tool TEXT,
    file TEXT,                             -- repo-relative
    tool_use_id TEXT,
    payload TEXT NOT NULL,
    truncated INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (attempt_id, seq)
);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER REFERENCES tasks(id),
    event TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent_at TEXT
);
