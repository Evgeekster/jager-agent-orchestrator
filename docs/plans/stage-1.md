# Stage 1 ("Ядро") implementation plan

> **For agentic workers:** this plan is executed task by task by the controller. Read only the brief you are given.

**Spec:** `docs/design.md` (the design doc, in Russian). It is the binding authority. Where this plan and the spec disagree, the spec wins.

**Goal:** a background service that takes a task through `DEV → CHECKS → REVIEW → PUBLISH` with Claude Code agents, persists every attempt in SQLite, recovers after a crash at the same step, and is driven through a Unix socket by a CLI. The PySide6 app, `TESTS`, `security`, `QA`, `planner` and budget limits are NOT in this stage.

## Global Constraints

- Python 3.12+, managed with `uv` (`uv run pytest`). Runtime deps: `pydantic>=2`, `httpx`. Dev deps: `pytest`, `pytest-asyncio` (asyncio_mode = "auto"). Standard `sqlite3`, `asyncio`, `tomllib`. No other dependencies without a ruling from the controller.
- Source layout: `src/agent_orchestrator/<module>/`. Tests: `tests/<module>/`. Shared test fakes and fixtures: `tests/fakes/` and `tests/conftest.py`. A task edits only the directories it is assigned plus its own tests; it never edits `models/` or `db/schema.sql` after Task 1 unless its brief says so.
- **Tests never call real Claude Code, GitHub or Telegram.** They use `tests/fakes/fake_claude.py`, `FakeGitHost`, `FakeNotifier`, and local git repos under `tmp_path`. (Task 2 alone may run one tiny real `claude -p` to capture the output format.)
- **Nothing is hard-coded to production paths or users.** The run-as prefix (`["sudo", "-n", "-u", "agent"]` in production, `[]` in tests), socket path, DB path, clone root and mirror root all come from `Config`. Tests run as the current user under `tmp_path`. No test touches `/run`, `useradd`, sudoers or systemd.
- Secrets (GitHub token, Telegram token) come only from environment variables `AO_GITHUB_TOKEN`, `AO_TELEGRAM_TOKEN`. They are never stored in the DB and never appear in logs, exceptions or socket errors. Every module that handles them has a test that asserts the token string is absent from logs/errors.
- Socket protocol: JSON, one message per line (UTF-8, `\n`). Protocol version `1`.
- Step outcomes are exactly `ok`, `fail`, `crash` (spec, "Жизнь задачи").
- Limits: 3 returns allowed, the 4th return → `BLOCKED`; a crashed step is retried up to 2 times, the 3rd consecutive crash → `BLOCKED`. Per-attempt log cap 5 MB; logs of finished tasks are purged after 30 days (results and cost stay).
- Reviewer roles (`reviewer`, `security`) can never get write tools or Bash: the runner strips `Edit`, `Write`, `NotebookEdit`, `Bash` from their allowed tools and adds them to disallowed tools, regardless of agent config.
- Reviewers get the task and the diff, never the `dev` agent's log or reasoning.
- One task runs at a time across all projects.
- Error attribution (spec section «Атрибуция ошибок»): every agent-produced commit carries the git trailers `AO-Task`, `AO-Attempt`, `AO-Step`, `AO-Agent`, `AO-Role`, `AO-Model`, with the agent's name as commit author. Every finding records who found it (attempt) and who introduced it (commit + attempt, or "pre-existing"), with file, line and the line's text. Crashes are never attributed.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Each task commits its own work; all tests (`uv run pytest -q`) pass at every commit.

## Shared contracts (produced by Tasks 1–2, consumed by all later tasks)

- `agent_orchestrator.models`: enums `TaskState`, `Step`, `Outcome`, `Severity`, `Role`, `LogStream`; pydantic models `Project`, `Check`, `Agent`, `AgentSnapshot`, `Task`, `Attempt`, `LogLine`, `Finding`, `FindingIn`, `OutboxMessage`, `StepResult`, `Transition`; `Config`.
- `agent_orchestrator.models.pipeline`: `STEP_ORDER`, `MANDATORY_STEPS`, `STAGE1_STEPS`, `MAX_CRASH_RETRIES = 2`, `DEFAULT_MAX_RETURNS = 3`, `first_step(enabled)`, `next_state(step, enabled)`, `decide(task, step, outcome, enabled_steps, max_returns) -> Transition`.
- `src/agent_orchestrator/db/schema.sql`: the DDL.
- `agent_orchestrator.api.protocol`: `PROTOCOL_VERSION = 1`, method names, event names, error codes, request/response/event models, and the `ServiceFacade` Protocol the API server calls.
- `agent_orchestrator.runner.base`: `RunRequest`, `RunResult`, `AgentRunner` Protocol.
- `agent_orchestrator.workspace.githost`: `PullRequest`, `GitHost` Protocol.
- `agent_orchestrator.notify.base`: `Notifier` Protocol.
- `tests/fakes/`: `fake_claude.py` (executable script), `FakeGitHost`, `FakeNotifier`, fixtures `git_remote` (a bare repo with a `main` branch and one commit) and `config` (a `Config` under `tmp_path`).

---

### Task 1: Models, pipeline decision table, DDL, config

Create `src/agent_orchestrator/models/` (`__init__.py` re-exports everything, `entities.py`, `pipeline.py`, `config.py`) and `src/agent_orchestrator/db/schema.sql`. Tests in `tests/models/`.

**Enums (all `StrEnum`, values are the lowercase/uppercase strings shown):**
- `TaskState`: `QUEUED`, `TESTS`, `DEV`, `CHECKS`, `REVIEW`, `QA`, `PUBLISH`, `HUMAN`, `BLOCKED`.
- `Step`: `TESTS`, `DEV`, `CHECKS`, `REVIEW`, `QA`, `PUBLISH` (same string values as the matching `TaskState`).
- `Outcome`: `ok`, `fail`, `crash`.
- `Severity`: `critical`, `high`, `medium`, `low`. Helper `Severity.blocking` property: true for critical/high.
- `Role`: `planner`, `tester`, `dev`, `reviewer`, `security`, `qa`. Helper `Role.read_only` property: true for reviewer/security.
- `LogStream`: `stdout`, `stderr`, `system`.
- `AttemptStatus`: `running`, `finished`, `interrupted`.
- `FindingStatus`: `open`, `fixed`, `reported` (reported = medium/low listed in the PR).

**Entities (pydantic v2, `id: int | None = None` for DB rows, datetimes are timezone-aware UTC):**
- `Project`: id, name (unique slug `^[a-z0-9][a-z0-9-]*$`), repo (e.g. `owner/name` or a local path/URL for tests), remote_url, base_branch = "main", enabled_steps: list[Step] (default `STAGE1_STEPS`; validator: must contain `MANDATORY_STEPS`, must be in `STEP_ORDER` order, no duplicates), protected_paths: list[str] (glob patterns), max_returns: int = 3, notify_channel: str | None, archived: bool = False.
- `Check`: id, project_id, position: int, name, command: str (shell command), timeout_s: int = 600.
- `Agent`: id, project_id, name, role: Role, cli: str = "claude", model: str, prompt: str, allowed_tools: list[str], disallowed_tools: list[str] = [], timeout_s: int = 1800, active: bool = True.
- `AgentSnapshot`: name, role, cli, model, prompt, allowed_tools, disallowed_tools, timeout_s. Classmethod `from_agent(agent)`.
- `Task`: id, project_id, title, description, acceptance_criteria: list[str] (min length 1), state: TaskState = QUEUED, paused: bool = False, returns: int = 0, crashes: int = 0, branch: str | None, base_commit: str | None, head_commit: str | None, pr_url: str | None, cost_usd: float = 0.0, blocked_reason: str | None, blocked_step: Step | None, created_at, updated_at.
- `Attempt`: id, task_id, agent_id: int | None, step: Step, number: int, status: AttemptStatus, outcome: Outcome | None, summary: str | None, cost_usd: float = 0.0, started_at, finished_at: datetime | None, agent_snapshot: AgentSnapshot | None.
- `LogLine`: attempt_id, seq: int, ts, stream: LogStream, text.
- `FindingIn`: severity, file: str | None, line: int | None, scenario: str (what goes wrong), title: str.
- `Finding`: FindingIn fields + id, task_id, attempt_id, status: FindingStatus.
- `OutboxMessage`: id, task_id: int | None, event: str, text, created_at, sent_at: datetime | None.
- `StepResult`: outcome, summary: str = "", findings: list[FindingIn] = [], cost_usd: float = 0.0, head_commit: str | None, pr_url: str | None, error: str | None.
- `Transition`: new_state: TaskState, returns: int, crashes: int, blocked_reason: str | None, blocked_step: Step | None, events: list[str] (subset of `pr_ready`, `blocked`, `critical_finding`).

**`pipeline.py`:**
- `STEP_ORDER = [TESTS, DEV, CHECKS, REVIEW, QA, PUBLISH]`; `MANDATORY_STEPS = {DEV, CHECKS, REVIEW, PUBLISH}`; `STAGE1_STEPS = [DEV, CHECKS, REVIEW, PUBLISH]`; `OPTIONAL_STEPS = {TESTS, QA}`; `RETURNABLE_STEPS = {CHECKS, REVIEW, QA}`; `MAX_CRASH_RETRIES = 2`; `DEFAULT_MAX_RETURNS = 3`.
- `first_step(enabled) -> TaskState`: first enabled step in `STEP_ORDER`.
- `next_state(step, enabled) -> TaskState`: next enabled step after `step`; after `PUBLISH` → `HUMAN`.
- `decide(task, step, outcome, enabled_steps, max_returns, findings=()) -> Transition` — a pure function, the only place transition rules live:
  - `ok` → `next_state`, crashes reset to 0, returns unchanged. If next is `HUMAN`, events `["pr_ready"]`.
  - `fail` on a step in `RETURNABLE_STEPS` → returns + 1, crashes 0. If returns + 1 > max_returns → `BLOCKED`, blocked_reason `"лимит возвратов"`, blocked_step = `DEV`, events `["blocked"]`. Else → `DEV`.
  - `fail` on a step NOT in `RETURNABLE_STEPS` is treated exactly as `crash` (Ruling: DEV/TESTS/PUBLISH cannot produce findings).
  - `crash` → crashes + 1. If crashes + 1 > MAX_CRASH_RETRIES → `BLOCKED`, blocked_reason `"сбой шага <STEP> 3 раза подряд"`, blocked_step = step, events `["blocked"]`. Else state unchanged (the same step runs again).
  - Any finding with severity `critical` in `findings` adds event `critical_finding`.
  - Raises `ValueError` if `task.state != step` value.
- `retry_blocked(task) -> Transition`: for a `BLOCKED` task → state = blocked_step, returns 0, crashes 0, reason cleared.

**`config.py` — `Config` (pydantic):** db_path: Path, socket_path: Path, clone_root: Path, mirror_root: Path, run_as: list[str] = [], claude_bin: str = "claude", git_bin: str = "git", log_cap_bytes: int = 5 * 1024 * 1024, log_retention_days: int = 30, client_queue_max: int = 1000, poll_interval_s: float = 1.0. Classmethods `load(path)` (TOML) and `production_defaults()` (db `/var/lib/agent-orchestrator/state.db`, socket `/run/agent-orchestrator/api.sock`, clone root `/home/agent/clones`, mirror root `/var/lib/agent-orchestrator/mirrors`, run_as `["sudo","-n","-u","agent"]`). Tokens are NOT fields; helpers `github_token()` / `telegram_token()` read env vars and return `str | None`.

**`db/schema.sql`:** `CREATE TABLE IF NOT EXISTS` for `projects`, `checks`, `agents`, `tasks`, `attempts`, `logs`, `findings`, `outbox`, matching the fields above (lists and the snapshot as JSON TEXT, enums as TEXT, timestamps as ISO TEXT). Include: `PRAGMA foreign_keys=ON` is set by the connection, not in the file; a partial unique index `agents(project_id, role) WHERE active = 1`; unique `(task_id, step, number)` on attempts; primary key `(attempt_id, seq)` on logs; index on `tasks(state)`; `meta(key PRIMARY KEY, value)` table with `schema_version = 1`.

**Tests (`tests/models/`):** every `(step, outcome)` pair across `STEP_ORDER` with stage-1 and full enabled sets; 4th return → BLOCKED and 3rd return → DEV; 3rd consecutive crash → BLOCKED, 2nd → same step; ok resets crashes; `critical_finding` event; `retry_blocked`; Project validator rejects missing mandatory steps and wrong order; `schema.sql` executes in an in-memory sqlite and the partial unique index rejects two active agents with the same role in one project.

Also add `tests/conftest.py` with an empty placeholder (Task 2 fills it).

### Task 2: Socket protocol, interfaces, fakes

Create `src/agent_orchestrator/api/protocol.py`, `src/agent_orchestrator/runner/base.py`, `src/agent_orchestrator/workspace/githost.py`, `src/agent_orchestrator/notify/base.py` (each package gets an `__init__.py`), and `tests/fakes/` + `tests/conftest.py`. Tests in `tests/api/test_protocol.py` and `tests/fakes/test_fakes.py`.

**Step 0 — capture the real format.** Run `claude --help` and ONE tiny real call, e.g. `claude -p "Reply with the single word ok" --output-format stream-json --verbose --model haiku --no-session-persistence --max-budget-usd 0.05`, and save its stdout as `tests/fakes/samples/stream_ok.jsonl`. Do not make any other real call. Record in the report which line carries the final result, cost (`total_cost_usd` or equivalent) and structured output.

**`api/protocol.py`:**
- `PROTOCOL_VERSION = 1`.
- Request `{"id": int, "method": str, "params": dict}`; response `{"id": int, "result": ...}` or `{"id": int, "error": {"code": str, "message": str}}`; event `{"event": str, "data": dict}`. Pydantic models `Request`, `Response`, `ErrorBody`, `Event`; `encode(msg) -> bytes` (one line, `\n`-terminated) and `decode(line) -> Request | Response | Event` raising `ProtocolError`.
- On connect the server sends `Event(event="hello", data={"protocol": 1, "service_version": str})`.
- Methods (constants): `project.list`, `project.save`, `project.archive`, `agent.list`, `agent.save`, `task.list`, `task.get`, `task.add`, `task.stop`, `task.resume`, `task.retry`, `log.read`, `subscribe`. Events: `task_changed`, `attempt_changed`, `log`, `hello`.
- Error codes: `bad_request`, `unknown_method`, `not_found`, `invalid_state`, `validation_error`, `internal`.
- `log.read` params: `attempt_id`, `from_seq` (inclusive), `limit` (default 500, max 5000) → `{"lines": [LogLine...], "next_seq": int}`.
- `subscribe` params: `{"events": [names]}` → `{"subscribed": [names]}`. `log` event data: `{"attempt_id", "seq", "ts", "stream", "text"}`.
- `ServiceFacade` Protocol (async methods, one per method, taking and returning models from `agent_orchestrator.models`): `list_projects()`, `save_project(project, checks)`, `archive_project(project_id)`, `list_agents(project_id)`, `save_agent(agent)`, `list_tasks(project_id=None, state=None)`, `get_task(task_id) -> TaskDetail` (task + attempts + open findings), `add_task(project_id, title, description, acceptance_criteria)`, `stop_task(task_id)`, `resume_task(task_id)`, `retry_task(task_id)`, `read_log(attempt_id, from_seq, limit)`. Plus `TaskDetail` model. Facade methods raise `ApiError(code, message)` for expected errors.

**`runner/base.py`:** `RunRequest`: snapshot: AgentSnapshot, prompt: str, cwd: Path, json_schema: dict | None = None, extra_env: dict[str,str] = {}. `RunResult`: exit_code: int | None, result_text: str, structured: dict | None, cost_usd: float, timed_out: bool, error: str | None. `LineCallback = Callable[[LogStream, str], Awaitable[None]]`. `AgentRunner` Protocol: `async run(request, on_line) -> RunResult`.

**`workspace/githost.py`:** `PullRequest(number: int, url: str, branch: str, state: str)`. `GitHost` Protocol: `async find_open_pr(repo, branch) -> PullRequest | None`, `async create_pr(repo, branch, base, title, body) -> PullRequest`.

**`notify/base.py`:** `Notifier` Protocol: `async send(text: str) -> None` (raises on failure).

**`tests/fakes/`:**
- `fake_claude.py` — executable Python script accepting the same flags the runner will pass (unknown flags ignored, prompt is the final positional arg or `-p` value). Behaviour chosen by env var `FAKE_CLAUDE_SCENARIO` (default `ok`) and optional `FAKE_CLAUDE_STATE_DIR` for counting invocations. It writes stream-json lines shaped exactly like `samples/stream_ok.jsonl`. Scenarios: `ok` (prints a few assistant/tool lines then a result with cost 0.01), `edit` (also creates/modifies `fake_change.txt` in cwd), `findings_high` / `findings_low` / `findings_none` (result with structured output `{"findings":[...]}` for review), `bad_json` (result whose structured output does not match the schema), `crash` (exit code 1, stderr text), `slow` (sleeps `FAKE_CLAUDE_SLEEP` seconds, default 30, emitting a line per second), `sequence` (reads `FAKE_CLAUDE_SEQUENCE` = comma-separated scenarios and uses the N-th per invocation, using the state dir). It also appends its argv as one JSON line to `$FAKE_CLAUDE_STATE_DIR/argv.jsonl` when the dir is set.
- `githost.py`: `FakeGitHost` (in-memory PRs, records calls, `find_open_pr` returns open PRs by branch).
- `notifier.py`: `FakeNotifier` (records texts, can be set to fail N times).
- `conftest.py` fixtures: `config(tmp_path)` → `Config` under tmp_path with run_as `[]`, claude_bin pointing to `tests/fakes/fake_claude.py`; `git_remote(tmp_path)` → path of a bare repo with `main` containing `README.md` and `Makefile` (with a `test` target that exits 0); `fake_claude_env(monkeypatch, tmp_path)` → helper to set scenario and state dir.

**Tests:** encode/decode round-trips, malformed line raises ProtocolError, fake_claude emits parseable lines for every scenario and the `sequence` scenario advances, fixtures produce a cloneable remote.

### Task 2b: Error attribution contracts

Amend the contracts of Tasks 1–2 for the spec section «Атрибуция ошибок». This task MAY edit `src/agent_orchestrator/models/`, `src/agent_orchestrator/db/schema.sql`, `src/agent_orchestrator/api/protocol.py` and `tests/fakes/`. Tests in the existing test files.

- `Attempt`: add `base_sha: str | None` (clone HEAD before the attempt) and `commit_sha: str | None` (HEAD after its checkpoint; None for steps that commit nothing).
- `AttributionKind` StrEnum: `blame` (line traced to a task commit), `checked_commit` (check failure tied to the DEV commit under check), `preexisting` (line older than the task's base commit), `unknown`.
- `FindingIn`: add optional `detail: str | None` (raw error text, e.g. the tail of a failing check's output, at most 4000 chars — truncate in a validator) and `attribution: Attribution | None = None` (filled by the executor; this is how attribution travels executor → engine → `finish_step` without new signatures).
- `Finding`: add `introduced_commit: str | None`, `introduced_attempt_id: int | None`, `attribution: AttributionKind = unknown`, `snippet: str | None` (the offending line's text at the reviewed commit, at most 500 chars).
- `Attribution` model (what attribution code returns): `kind`, `commit: str | None`, `commit_subject: str | None`, `attempt_id: int | None`, `snippet: str | None`. Define it before `FindingIn`.
- `ErrorReport` model (one row of a task's error list, assembled by the DB layer): finding id, severity, title, scenario, detail, file, line, snippet, attribution kind, introduced commit sha + commit subject (`commit_subject: str | None`), introducing attempt (id, step, number) and its agent (name, role, model from the attempt snapshot), the finding attempt (id, step, number, agent name), finding status, task id + title.
- `schema.sql`: columns `attempts.base_sha`, `attempts.commit_sha`, `findings.detail`, `findings.introduced_commit`, `findings.introduced_attempt_id` (FK → attempts, nullable), `findings.attribution`, `findings.snippet`, `findings.commit_subject`; index on `findings(introduced_attempt_id)`. Bump `schema_version` to 2 (no migration code: there is no deployed DB yet).
- `api/protocol.py`: method constant `task.errors` (params `task_id`) → `{"errors": [ErrorReport...]}`; `ServiceFacade.task_errors(task_id) -> list[ErrorReport]`; `TaskDetail` findings become `ErrorReport`s.
- Fakes: `findings_high` / `findings_low` point at `fake_change.txt` line 1 (the file the `edit` scenario writes, whose line 1 is a fixed known text). Add scenario `findings_preexisting` pointing at `README.md` line 1 of the `git_remote` fixture.
- Tests: new fields validate and round-trip; `detail`/`snippet` truncation; schema executes with the new columns and FK; protocol round-trip for `task.errors`; fake scenarios point where stated.

### Task 3: Database and notifications

Create `src/agent_orchestrator/db/` (`__init__.py`, `database.py`) and `src/agent_orchestrator/notify/` (`telegram.py`, `outbox.py`). Do not change `schema.sql` except to fix a defect, reported in the report. Tests in `tests/db/` and `tests/notify/`.

**`Database(path)`** — sync `sqlite3`, `PRAGMA foreign_keys=ON`, `journal_mode=WAL`, `check_same_thread=False` guarded by a `threading.Lock`; `migrate()` applies `schema.sql`. Methods return the pydantic models:
- projects: `save_project(project) -> Project` (insert or update by id), `get_project(id)`, `list_projects(include_archived=False)`, `archive_project(id)`; `save_checks(project_id, checks)` (replaces all), `list_checks(project_id)` ordered by position.
- agents: `save_agent(agent) -> Agent` (if active, deactivates another active agent of the same role in the project in the same transaction), `list_agents(project_id)`, `active_agent(project_id, role) -> Agent | None`.
- tasks: `add_task(task) -> Task`, `get_task(id)`, `list_tasks(project_id=None, state=None)` ordered with `BLOCKED` and `HUMAN` first then by id, `next_runnable_task() -> Task | None` (oldest by id, not paused, state not in HUMAN/BLOCKED, project not archived), `update_task(task_id, **fields) -> Task`.
- attempts: `start_attempt(task_id, step, agent: Agent | None) -> Attempt` (number = previous max for that task+step + 1, snapshot from agent, status running), `get_attempt(id)`, `list_attempts(task_id)`, `running_attempts()`, `interrupt_attempt(id)` (status interrupted, finished_at now).
- `finish_step(attempt_id, result: StepResult, transition: Transition, task_updates: dict) -> Task` — ONE transaction: finish attempt (status finished, outcome, summary, cost), insert findings (status open; medium/low get `reported` when the step later publishes — not here), set task state/returns/crashes/blocked_reason/blocked_step, add cost to task cost, apply `task_updates` (e.g. head_commit, pr_url), insert one outbox row per transition event with Russian text (`pr_ready`: "PR готов: <title> <url>", `blocked`: "Задача #<id> в BLOCKED: <reason>", `critical_finding`: "Критичное замечание в задаче #<id>"). If anything fails, nothing is written. Test it with an injected failure.
- findings: `list_findings(task_id, status=None)`, `set_findings_status(ids, status)`. `finish_step` stores each finding's attribution from `FindingIn.attribution` (None → kind `unknown`), plus `detail` and `commit_subject`. `set_attempt_commits(attempt_id, base_sha, commit_sha)`. `task_errors(task_id) -> list[ErrorReport]` (one query joining findings with the introducing and the finding attempts and their snapshots; newest first) and `errors_by_agent(project_id, agent_name) -> list[ErrorReport]`. The `critical_finding` outbox text names the agent, short commit sha and `file:line` when known: "Критичное замечание в задаче #<id>: <title> — <file>:<line>, коммит <sha7> агента <agent>".
- All timestamps are stored as ISO 8601 strings WITH `+00:00` (models reject offset-less datetimes).
- logs: `append_log(attempt_id, stream, text) -> LogLine | None` (seq = next per attempt; tracks bytes per attempt; once the cap would be exceeded writes ONE system line "лог обрезан: превышен лимит 5 МБ" and then returns None for further lines), `read_log(attempt_id, from_seq, limit) -> list[LogLine]`, `purge_logs(now, retention_days)` deletes logs of attempts whose task is HUMAN or BLOCKED and whose attempt finished more than retention_days ago.
- outbox: `enqueue(task_id, event, text)`, `pending_outbox(limit)`, `mark_sent(id)`.

**`notify/telegram.py`:** `TelegramNotifier(token, chat_id, client: httpx.AsyncClient)` → POST `https://api.telegram.org/bot<token>/sendMessage`. Errors raised must not contain the token (test with `httpx.MockTransport`).
**`notify/outbox.py`:** `OutboxDispatcher(db, notifier_for: Callable[[OutboxMessage], Notifier | None])`, `async run_once() -> int` sends pending messages in order, marks sent on success, leaves on failure (no exception propagates), returns sent count.

### Task 4: Engine (step loop, stop/resume/retry, recovery)

Create `src/agent_orchestrator/engine/` (`__init__.py`, `engine.py`, `executors.py` with the `StepExecutor` Protocol only). Tests in `tests/engine/` using a real `Database` on tmp_path and fake executors.

- `StepExecutor` Protocol: `async execute(ctx: StepContext) -> StepResult`, where `StepContext` holds project, task, attempt, checks, agent (or None), open findings, and `log: LineCallback` (writes to db and to the event bus).
- `EventBus`: `subscribe() -> asyncio.Queue`-like handle with bounded size, `publish(event, data)` non-blocking; on full queue the handle is marked overflowed and dropped (the API disconnects it). Events `task_changed` (data: task), `attempt_changed` (data: attempt), `log` (data: log line).
- `Engine(db, executors: dict[Step, StepExecutor], bus, clock=…)`:
  - `async run_forever(stop_event)`: loop: `next_runnable_task()`; none → sleep poll_interval; else run one step.
  - `async run_one_step(task) -> Task`: if state is QUEUED → transition to `first_step(enabled)` (persist, publish) and return. Else: step = state; agent = `active_agent(project, role_for(step))` where `role_for` maps DEV→dev, REVIEW→reviewer, TESTS→tester, QA→qa, CHECKS/PUBLISH→None; missing required agent → crash result with error "нет активного агента роли <role>". Start attempt, run executor with a per-step timeout (agent timeout, or 1800 s for agent-less steps); exceptions and timeouts become `StepResult(outcome=crash, error=...)`; `decide(...)`; `db.finish_step(...)`; publish `attempt_changed` and `task_changed`.
  - Stop: `stop_task(task_id)` sets paused, and if that task's step is running cancels it; the attempt is marked interrupted (not finished, counters unchanged), the state stays at the step. `resume_task` clears paused. `retry_task` on BLOCKED applies `retry_blocked` and clears paused. Invalid states raise `ApiError("invalid_state", ...)`.
  - `async recover()` at startup: every `running` attempt → interrupted; their tasks keep their state (the step re-runs). It calls an optional `on_recover(task)` hook (the service resets the clone there).
  - Only one step runs at a time.
- Tests: QUEUED → DEV → CHECKS → REVIEW → PUBLISH → HUMAN with ok executors; review fail returns to DEV and the 4th return blocks; executor exception → crash, 3rd consecutive → BLOCKED; timeout → crash; stop cancels a running step and resume re-runs the same step with a new attempt number; retry on BLOCKED resets counters; recover() interrupts running attempts; events are published; a slow subscriber is dropped without stalling the engine.

### Task 5: Claude Code runner and review/dev prompts

Create `src/agent_orchestrator/runner/claude.py` and `src/agent_orchestrator/review/` (`__init__.py`, `prompts.py`, `findings.py`). Tests in `tests/runner/`, `tests/review/` using `tests/fakes/fake_claude.py` and `tests/fakes/samples/`.

- `ClaudeCodeRunner(config)` implements `AgentRunner`. Builds argv = `config.run_as + [config.claude_bin, "-p", prompt, "--output-format", "stream-json", "--verbose", "--model", snapshot.model, "--setting-sources", "user", "--no-session-persistence", "--append-system-prompt", snapshot.prompt]` + `--allowed-tools` / `--disallowed-tools` + `--json-schema <json>` when requested. Verify each flag against `claude --help` (do not make a real call); adjust and report any flag that differs. The prompt is passed as an argument, never through a shell. For `Role.read_only` snapshots, `Edit`, `Write`, `NotebookEdit`, `Bash` are removed from allowed tools and added to disallowed tools — always.
- Streams stdout and stderr line by line to `on_line` while running (stdout lines are rendered to short human-readable text: assistant text, tool use name + short input, tool results truncated to 500 chars; unknown lines verbatim). Parses the final result line for result text, cost and structured output.
- Timeout: kills the whole process group (`start_new_session=True`), returns `timed_out=True`. Non-zero exit → `error` with the last stderr lines. Environment passed to the child excludes `AO_GITHUB_TOKEN` and `AO_TELEGRAM_TOKEN` (test it).
- `review/prompts.py`: `build_dev_prompt(task, open_findings) -> str` (task title, description, criteria; on a return round, the open blocking findings to fix; instruction to commit nothing — the service commits), `build_review_prompt(task, diff) -> str` (task + criteria + diff ONLY; no dev log), `FINDINGS_SCHEMA` (JSON schema: `{"findings": [{"severity", "title", "scenario", "file"?, "line"?}]}`, `additionalProperties: false`, no attribution fields).
- `review/findings.py`: `parse_findings(run_result) -> list[FindingIn]` raising `ReviewParseError` when structured output is missing or invalid; it validates against `FindingBase` (agent-facing fields only) and never accepts `attribution` from the agent — any such key is ignored and attribution stays None (test it); `review_outcome(findings) -> Outcome` (`fail` if any blocking).
- Tests: argv for dev and reviewer snapshots (reviewer never gets Bash/Edit/Write even if configured); lines streamed in order before the process ends; cost parsed from the captured sample; timeout kills a `slow` fake within the timeout; `crash` scenario → error; tokens absent from the child env; review prompt contains the diff and not a given dev-log string; parse_findings for high/low/none/bad_json.

### Task 6: Workspace, checks, publish

Create `src/agent_orchestrator/workspace/` (`git.py`, `workspace.py`), `src/agent_orchestrator/checks/` (`__init__.py`, `runner.py`), `src/agent_orchestrator/publish/` (`__init__.py`, `publish.py`, `github.py`). Tests in `tests/workspace/`, `tests/checks/`, `tests/publish/` against `git_remote` and `FakeGitHost`.

- `Workspace(config)`. The service side owns a bare mirror per project at `mirror_root/<project>.git` (fetched from `project.remote_url`; for an https GitHub URL the token is supplied through `GIT_ASKPASS`/an env-only credential helper, never written to disk or argv). The agent side owns clones at `clone_root/<project>/task-<id>`; every git command in a clone runs with `config.run_as` prefix. Branches cross between them only via `git bundle` files.
  - `sync_mirror(project)`; `prepare_clone(project, task) -> CloneInfo(path, branch, base_commit)` — idempotent: bundle of base branch → clone (as agent) → branch `ao/task-<id>`; if the clone exists, leaves it.
  - `checkpoint(project, task, attempt, snapshot) -> str` — `git add -A` + commit as agent; author name = the agent's name, email `<agent-name>@agent-orchestrator.local`; subject `ao: задача #<id> <title> (попытка <n>)`; body ends with trailers `AO-Task: <id>`, `AO-Attempt: <attempt id>`, `AO-Step: <step>`, `AO-Agent: <name>`, `AO-Role: <role>`, `AO-Model: <model>` (written with `git interpret-trailers` or `--trailer`); returns HEAD sha; no changes → returns current HEAD (no empty commit).
  - `head(project, task) -> str`.
  - `blame(project, task, rev, file, line) -> Attribution` — `git blame --porcelain -L <line>,<line> <rev> -- <file>` as agent. Commit not in `base_commit..rev` (or the base itself) → `preexisting` with that commit; a task commit → read its `AO-Attempt` trailer (`git log -1 --format=%(trailers:key=AO-Attempt,valueonly)`) → `blame` with attempt id; also returns the line text as snippet (from blame porcelain) and is used for the commit subject. Missing file/line or line out of range → `unknown`, never an exception.
  - `commit_subject(project, task, sha) -> str`.
  - `reset_to(project, task, sha)` — hard reset + clean in the clone (used on recovery and before a re-run).
  - `diff(project, task) -> str` and `changed_files(project, task) -> list[str]` against base_commit.
  - `export_branch(project, task) -> str` — bundle the task branch in the clone (as agent) into a file readable by the service, fetch it into the mirror, return sha.
  - `push_branch(project, task)` — push the task branch from the mirror to `remote_url` (token via env only).
  - Clone-side hooks: clones are created with `core.hooksPath=/dev/null`; repository-level `.claude/` settings are irrelevant because the runner passes `--setting-sources user`.
- `checks/runner.py`: `run_checks(workspace, project, task, checks) -> StepResult` — runs ALL checks (as agent, in the clone, each with its timeout, output to the log callback), then checks `changed_files` against `project.protected_paths` (fnmatch); any failure or a protected path changed → `fail` with one `high` finding per failure (title = check name or "изменён защищённый путь <path>", `detail` = tail of the check's output, `file` = the protected path for protected-path findings); timeouts are failures, not crashes; all pass → `ok`. Best effort only: `extract_location(output) -> (file, line) | None` recognises Python tracebacks (`File "x.py", line N`) and `path:N:` (pytest/compilers) for paths inside the clone, and fills file/line of a check finding when found. A check finding with no location is still valid.
- Tests (attribution): checkpoint writes all six trailers and the agent as author; blame of a line written by a checkpointed attempt returns `blame` + that attempt id + the line text; blame of a README line from the base → `preexisting`; bad line → `unknown`; extract_location on a traceback, a pytest line and plain text.
- `publish/publish.py`: `publish(workspace, githost, project, task, minor_findings) -> StepResult` — export + push, then `find_open_pr` first; create only if none (title = task title, body = description, criteria, and a "Замечания" section listing medium/low findings). Returns ok with pr_url. Re-running never creates a second PR (test with FakeGitHost).
- `publish/github.py`: `GitHubHost(token, client: httpx.AsyncClient)` implementing `GitHost` via REST (`GET /repos/{repo}/pulls?head=owner:branch&state=open`, `POST /repos/{repo}/pulls`). Test with `httpx.MockTransport`; token never in raised errors.
- Tests: prepare_clone idempotent; checkpoint/diff/changed_files; reset_to restores state; export+push lands the branch in the bare remote; failing check → fail with finding; protected path → fail even when checks pass; check timeout → fail; publish idempotent; minor findings appear in the PR body.

### Task 7: API server and CLI

Create `src/agent_orchestrator/api/server.py`, `src/agent_orchestrator/api/client.py`, `src/agent_orchestrator/cli/` (`__init__.py`, `main.py`). Add the console script `ao = "agent_orchestrator.cli.main:main"` to `pyproject.toml` (this task may edit `[project.scripts]` only). Tests in `tests/api/`, `tests/cli/` with a fake `ServiceFacade` and a real `EventBus`.

- `ApiServer(socket_path, facade, bus, client_queue_max)`: `asyncio.start_unix_server`; creates the socket with mode `0o660` (group set by the deployment, not here); removes a stale socket file on start. Per connection: send `hello`; read requests line by line, dispatch to facade, write responses; `ApiError` → error body with its code; validation errors → `validation_error`; unknown method → `unknown_method`; malformed line → `bad_request` with `id: null`; any other exception → `internal` with a generic message (details only in the service log, never secrets). `subscribe` attaches the connection to the bus; when its queue overflows the server closes the connection. Max line length 1 MB.
- `ApiClient(socket_path)`: async `connect()` (checks hello protocol version, raises `ProtocolMismatch`), `call(method, **params)`, `events()` async iterator; `follow_log(attempt_id, from_seq)` that reads history with `log.read`, then subscribes to `log` events, and after a disconnect reconnects and continues from the last received seq — no gaps, no duplicates.
- CLI `ao` (argparse, `--socket` option, default from `AO_SOCKET` env or production default): `ao project list`, `ao project save <file.toml>` (project + checks + agents from a TOML file), `ao agent list <project>`, `ao task list [--state S]`, `ao task add <project> --title T --description D --criterion C [--criterion C...]`, `ao task show <id>`, `ao task stop|resume|retry <id>`, `ao task errors <id>` (table: commit sha7 · agent (role, model) · attempt step#number · file:line · severity · title; then per row the scenario, the snippet and the detail; "существовало до задачи" for preexisting, "не определено" for unknown), `ao log <attempt_id> [--follow]`. Output is plain text tables; `--json` prints raw results. Exit code 1 with the error message on API errors; a clear message if the service is unreachable.
- Tests: hello + version mismatch; each method routes to the facade; error codes; malformed input; slow subscriber is disconnected while other clients keep working; follow_log across a forced server restart has no gaps/duplicates; CLI commands against a running test server.

### Task 8: Service assembly and deployment files

Create `src/agent_orchestrator/service/` (`__init__.py`, `service.py`, `executors.py`, `__main__.py`) and `deploy/` (`agent-orchestrator.service`, `install.sh`, `config.example.toml`, `README.md`). Add console script `agent-orchestrator = "agent_orchestrator.service.__main__:main"`. Tests in `tests/service/`.

- Concrete executors implementing `StepExecutor`: `DevExecutor` (prepare_clone, `reset_to(head_commit or base_commit)` before running, build dev prompt with open blocking findings, run dev agent, checkpoint → head_commit; runner error/timeout → crash; mark previously open blocking findings `fixed` after a successful DEV), `ChecksExecutor` (run_checks), `ReviewExecutor` (diff → review prompt → reviewer agent with FINDINGS_SCHEMA → parse → ok/fail; ReviewParseError → crash), `PublishExecutor` (publish with medium/low findings; marks them `reported`).
- Attribution (spec «Атрибуция ошибок»): every executor records the attempt's `base_sha` and, for DEV, `commit_sha` (via `set_attempt_commits`). DEV calls `checkpoint(project, task, attempt, snapshot)`. `ReviewExecutor` attributes each finding with `workspace.blame` against the REVIEWED sha (the task's head_commit at review time) inside the same execution — before any later DEV round resets or changes the clone — and stores the commit subject. `ChecksExecutor` attributes each failed check to the DEV attempt whose commit was checked (`checked_commit`, introduced_commit = that sha), and, when `extract_location` found file:line, upgrades it with `blame`. Crashes produce no findings and no attribution. `Service.task_errors` serves `task.errors`.
- `Service` implements `ServiceFacade` on top of `Database` + `Engine` (validation: a new task needs at least one acceptance criterion; project save validates steps). Startup: migrate DB, `engine.recover()` with an `on_recover` hook that resets the clone to the task's head_commit (or base_commit), start `ApiServer`, `OutboxDispatcher` loop, daily `purge_logs`, then `engine.run_forever`. SIGTERM → graceful stop (running attempt interrupted, task state unchanged).
- `agent-orchestrator serve --config <path>`; `agent-orchestrator check-config --config <path>`.
- `deploy/` (written, NOT executed): systemd unit (User=orchestrator, RuntimeDirectory=agent-orchestrator, EnvironmentFile=/etc/agent-orchestrator/env, Restart=on-failure, OnFailure= hook comment for the crash notification), `install.sh` that creates users `orchestrator` and `agent`, group `orchestrator-ui`, a sudoers rule allowing `orchestrator` to run only `claude`, `git` and `/bin/sh -c` as `agent` without a password, directories with the right owners, and the unit — guarded by `set -euo pipefail` and a root check; README with the steps the human runs. Socket group `orchestrator-ui` via `chgrp` in the service at startup when the group exists.
- Tests: with fake claude + git_remote + FakeGitHost, a task goes QUEUED → HUMAN through the Service API in-process; review `findings_high` then `findings_none` (via `sequence`) gives one return then HUMAN with a PR; tokens absent from all log rows.

### Task 9: End-to-end tests

Create `tests/e2e/` that runs the real `agent-orchestrator serve` as a subprocess with a tmp config (fake claude as `claude_bin`, a local bare remote, a test-only GitHost selected by config `githost = "fake-file"` that records PRs to a JSON file — add that option to the service in this task, clearly marked test-only), and talks to it only through `ApiClient`/the `ao` CLI.

- E2E 1: project + checks + agents saved via `project.save`; task added; it reaches `HUMAN` with a PR recorded; the bare remote has the branch with the fake change.
- E2E 2 (crash resume): fake claude `slow` during DEV; `kill -9` the service mid-step; restart; the attempt is `interrupted`, the step re-runs with a new attempt number, the clone was reset, and the task reaches `HUMAN`.
- E2E 3 (second project): a second project with a different remote and checks is added with no code change and its task reaches `HUMAN`.
- E2E 4 (logs): `follow_log` during a running step across a service restart: received seqs are strictly increasing with no gaps.
- E2E 5 (stop/resume/retry): stop during DEV pauses the task; resume re-runs DEV; a `crash` sequence blocks the task after 3 crashes; retry resets counters and the task finishes.
- E2E 6 (attribution): sequence `edit` (DEV) → `findings_high` on `fake_change.txt:1` (REVIEW) → `edit` → `findings_none` → task reaches `HUMAN`; `ao task errors <id>` and `task.errors` show the finding attributed (`blame`) to the first DEV attempt, its commit sha, agent name/model and the line text; the branch's commits carry the AO-* trailers; a `findings_preexisting` finding is shown as preexisting.
- Mark e2e tests with `@pytest.mark.e2e` and register the marker; they run in the default suite (they use only fakes) and finish in under 60 s total.
