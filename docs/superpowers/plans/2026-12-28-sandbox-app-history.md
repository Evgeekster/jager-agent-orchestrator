# Sandbox, security step, history and desktop app: Implementation Plan

> **For agentic workers:** each stream implements its own tasks in order, test-first, in its own git worktree. Steps use checkbox (`- [ ]`) syntax. The orchestrator dispatches, merges and routes review findings.

**Goal:** run agents without sudo in a bubblewrap sandbox, add a mandatory SECURITY step, record the full history behind every error, and ship a PySide6 desktop app.

**Architecture:** one sandbox module launches every process that touches a clone. The service is a plain background process started on demand by the app or `ao`. History is structured rows in SQLite exposed through protocol 2; the app is a pure socket client.

**Tech Stack:** Python 3.12, asyncio, sqlite3, pydantic 2, httpx, bubblewrap, slirp4netns, PySide6 (optional extra `app`), pytest.

**Spec:** `docs/superpowers/specs/2026-12-28-sandbox-app-history-design.md` (authoritative; read it fully before your first task).

## Global Constraints

- No sudo, root, systemd, Docker or separate Linux users anywhere: code, docs, tests.
- The sandbox cannot be disabled through config. Missing/broken `bwrap` or `slirp4netns` is a step crash with a clear message, never a fallback to an unsandboxed run.
- Never share the host network namespace with a process that runs agent or project code.
- Values of `AO_GITHUB_TOKEN`, `AO_TELEGRAM_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN` never reach argv, DB, logs, events, socket replies or commits.
- User-facing text is Russian; code, comments and commit messages are English.
- Migration 2 -> 3 only adds; the DB file is backed up first.
- Tests never call real Claude, GitHub or Telegram, and never touch the real `~/.config`, `~/.local/state` or `$XDG_RUNTIME_DIR/agent-orchestrator`.
- Stay inside this repository. Do not read or modify other projects or the user's credentials.
- Run `uv run pytest -q` before each commit; commit messages end with the `Co-Authored-By` line of the model that wrote the code.

## Review Focus

1. Agent leaves a symlink in the worktree pointing outside the clone: no service or sandboxed git operation reads or writes its target. (Task 2.3)
2. Host has no network, or slirp4netns dies mid-step: the step ends as a crash within its timeout, no hang, no orphans. (Task 2.2)
3. Non-UTF-8, binary or multi-megabyte output and diffs: stored with a truncation mark, shown as plain text, service and app stay responsive. (Tasks 3.1, 4.3)
4. The app and `ao` start at the same instant after a `kill -9`, with a stale socket file: exactly one service, both connect. (Task 2.5)
5. A secret found in a commit, then retry: the new branch contains no earlier commit of the task. (Task 2.6)

## Shared contracts (Task 1 creates them; later streams must not change them without asking the orchestrator)

```python
# models/entities.py
Step.SECURITY, TaskState.SECURITY = "SECURITY"
Project.sandbox_ro_paths: list[str] = []      ; Project.secret_exceptions: list[str] = []
Task.tainted: bool = False                    # a secret is in the branch history; retry restarts from base
Attempt.error: str | None = None              # step failure text; no longer mixed into summary
                                              # (attempts older than schema 3 keep it in summary)
FindingBase.category: str | None = None       ; ErrorReport.category: str | None = None ; ErrorReport.origin_file: str | None = None  # name of the file in introduced_commit
StepResult.commit: CommitDetail | None = None ; StepResult.block_reason: str | None = None

class AttemptDetail(Attempt): prompt: str | None; input_findings: list[ErrorReport]
                             input_findings_omitted: int = 0   # left out to bound the reply
class CommitFile: path: str; added: int | None; deleted: int | None        # None = binary
class CommitRecord: sha, parent: str; task_id, attempt_id: int; subject, agent_name: str;
                    files: list[CommitFile]; files_omitted: int = 0; created_at: UtcDatetime
class CommitDetail(CommitRecord): diff: str; diff_truncated: bool
class EventKind(StrEnum): text, tool_use, tool_result
class AttemptEventIn: kind: EventKind; tool, file, tool_use_id: str | None; payload: str
class AttemptEvent(AttemptEventIn): attempt_id, seq: int; ts: UtcDatetime; truncated: bool
# kind=text with tool="orchestrator" (history.SERVICE) is a note of the service, not the agent's words
class HistoryKind(StrEnum): commit, finding, crash
class HistoryItem: kind: HistoryKind; ref: str     # sha | finding id | attempt id
                   ts; project_id, task_id: int; task_title: str; attempt_id: int; step: Step
                   agent_name: str | None          # who wrote the commit / introduced the finding / crashed
                   severity: Severity | None; title: str; file: str | None; line: int | None
                   security: bool; attribution: AttributionKind | None
class ErrorContext: error: ErrorReport; found_by: AttemptDetail; commit: CommitDetail | None
                    introduced_by: AttemptDetail | None; file_events: list[AttemptEvent]
                    events_recorded: bool          # False: purged or never recorded
                    events_incomplete: bool = False   # recording stopped at its limit, or lines were not parsed
class ServiceStatus: pid: int; version: str; protocol: int; started_at; running_task_id, running_attempt_id: int | None
                     problems: list[str]; missing_tokens: list[str]; env_path: str

# models/pipeline.py
STEP_ORDER = [TESTS, DEV, CHECKS, REVIEW, SECURITY, QA, PUBLISH]
STAGE1_STEPS = [DEV, CHECKS, REVIEW, SECURITY, PUBLISH]  # ordered: the default of Project.enabled_steps
MANDATORY_STEPS = set(STAGE1_STEPS); SECURITY is returnable; ROLE_FOR_STEP[SECURITY] = Role.security
decide(..., block_reason: str | None = None)  # set -> BLOCKED at once, blocked_step=DEV, event "blocked"; returns/crashes unchanged
retry_blocked(task)                            # tainted -> DEV; the engine also sets head_commit=None, tainted=False
# Marking: the executor calls db.update_task(task.id, tainted=True), then returns StepResult(block_reason=...)

# api/protocol.py, PROTOCOL_VERSION = 2; ServiceFacade gains
list_checks(project_id) -> list[Check]   # check.list -> {"checks": [...]}; project.save replaces all checks
get_attempt(attempt_id) -> AttemptDetail                                             # attempt.get
read_events(attempt_id, from_seq, limit, file=None) -> EventPage(events, next_seq)   # attempt.events
list_commits(task_id) -> list[CommitRecord]                                          # commit.list
get_commit(sha) -> CommitDetail                                                      # commit.get; unique prefix >= 7 ok
list_history(project_id=None, task_id=None, agent=None, kind=None, security=None, cursor=None, limit=50)
    -> HistoryPage(items, next_cursor: str | None)                                   # history.list, newest first
error_context(finding_id) -> ErrorContext                                            # error.context
service_status() -> ServiceStatus                                                    # service.status
stop_service(force: bool) -> None   # service.stop; running step and not force -> invalid_state
# Wire: request params have the names above. Replies: a model is returned as is (AttemptDetail, EventPage, CommitDetail,
#   HistoryPage, ErrorContext, ServiceStatus); commit.list -> {"commits": [...]} oldest first;
#   task.errors -> {"errors": [...], "omitted": int}, most severe first; TaskDetail.open_findings_omitted: int = 0;
#   service.stop -> {}.
# Limits: attempt.events 100, max 500; history.list 50, max 200. from_seq is inclusive.
#   read_events may return fewer than limit events to bound the reply size; only an empty page is the end so far.
#   ErrorContext.file_events: the first ERROR_CONTEXT_MAX_EVENTS (100), the rest via attempt.events with file=.
#   Both must keep the reply below MAX_REPLY_BYTES (an attempt may hold 20 MB of events; JSON escaping adds more).
# commit.get: bad or ambiguous sha -> validation_error, none -> not_found. history.list: bad cursor -> validation_error.
# HistoryItem.security = found by the SECURITY step or category is set (the pre-commit secret scan); agent_name of a finding only when attribution is blame.
# ErrorContext: checked_commit has commit and introduced_by (the UI labels it "виновник не установлен");
#   preexisting/unknown have neither, and events_recorded is False.
# Lines: requests up to MAX_REQUEST_BYTES (1 MiB), replies up to MAX_REPLY_BYTES (64 MiB); a larger reply -> internal.
# Event service_stopping (p.SERVICE_STOPPING, no data, subscribable): sent to every subscriber just before the service goes
#   down on purpose (service.stop, SIGTERM); a client must not take what follows for a crash and start it again.
# service.stop: the service sends the reply before it goes down; clients treat ConnectionLost after it as success.

# paths.py
class Paths (frozen): config_file, env_file, state_dir, db, mirrors, clones, log_file, lock_file, socket
Paths.from_env(env=os.environ) -> Paths        # XDG-aware; no XDG_RUNTIME_DIR -> socket in <state_dir>/run

# sandbox/base.py
class Profile(StrEnum): dev, review, checks, git
class SandboxSpec: profile; clone: Path; argv: list[str]; env: dict[str, str]
                   ro_paths: list[Path]; ro_binds: list[Path]; rw_binds: list[Path]   # binds: git bundles only
class SandboxProcess(Protocol): proc: asyncio.subprocess.Process; async terminate(grace_s: float) -> list[str]
                                async close() -> None       # idempotent; nothing survives it
class Sandbox(Protocol): async start(spec, *, stdin, stdout, stderr, limit) -> SandboxProcess
class SandboxError(RuntimeError)

# launcher.py
async ensure_running(paths: Paths, timeout_s: float = 10) -> Path     # socket path
class LaunchError(RuntimeError): log_tail: str  # LaunchError(message, log_tail="")

# runner/base.py
AgentRunner.run(request, on_line, on_event: Callable[[AttemptEventIn], Awaitable[None]] | None = None)
# engine/executors.py
# EventCallback = Callable[[AttemptEventIn], Awaitable[None]] lives in runner/base.py; no-ops until Task 3.3
StepContext.record_event: EventCallback; StepContext.record_prompt: Callable[[str, list[int]], None]
```

CLI: `cli/main.py` calls `register(subparsers)` of `cli/service_cmds.py`, `cli/history_cmds.py`, `cli/app_cmd.py`; each command sets `args.handler`, a synchronous `handler(args) -> exit code` called before any connection is made (`ao app` runs its own event loop). `args.socket` and `args.json` are global options. Shared helpers are in `cli/common.py`: `CliError`, `table`, `indent`, `emit`, `call_service(args, async body(client) -> exit code)`; never import them from `cli/main.py`. Streams edit only their own module.

Test doubles: `tests/fakes/fake_service.py` (`FakeService`), `tests/fakes/direct_sandbox.py` (`DirectSandbox`), `tests/fakes/security.py` (stub SECURITY executor used by the service and e2e tests until Task 2.6 replaces it).

DB schema 3: `attempts` + prompt, input_finding_ids (JSON), error; `tasks` + tainted; `projects` + sandbox_ro_paths, secret_exceptions; `findings` + category, origin_file; tables `commits(attempt_id PK, sha, parent, task_id, subject, agent_name, files, files_omitted, diff, diff_truncated, created_at)` and `attempt_events(attempt_id, seq, ts, kind, tool, file, tool_use_id, payload, truncated, PK(attempt_id, seq))`. SECURITY is added to `enabled_steps` of existing projects. `prompt` and `input_finding_ids` are NULL when not recorded.

---

## Task 1: Contracts (sequential, on `stage-1`)

**Files:** the ones above; `db/schema.sql`, `db/migrations.py`, `api/server.py`, `api/client.py`; `tests/fakes/fake_service.py`, `tests/fakes/direct_sandbox.py`.

- [ ] Tests first: a real schema-2 file (built from the old `schema.sql`, kept as a test fixture) with rows in every table migrates with no row lost, has a `.bak-v2` copy, gains SECURITY in `enabled_steps`; migrating twice is a no-op; a schema newer than 3 is refused.
- [ ] Tests: pipeline order `REVIEW -> SECURITY -> PUBLISH`; SECURITY fail -> DEV; project without SECURITY is rejected; `block_reason` blocks immediately; tainted retry gives DEV.
- [ ] Tests: every new method round-trips through the real ApiServer/ApiClient against `FakeService`, including a 2 MB diff.
- [ ] Implement. New `Service` methods that streams own raise `ApiError("internal", ...)` for now. Executors, runner and `run_as` keep working until stream 2.
- [ ] `FakeService(ServiceFacade)`: in-memory, seeded with 2 projects, tasks in every state, a two-round DEV task with commits, findings of every attribution kind, a security finding, a crash; `add/stop/resume/retry` work; `emit_log()` streams live lines. `python -m tests.fakes.fake_service <socket>` serves it for manual use.
- [ ] `DirectSandbox` (tests only): runs argv in `clone` without isolation. Full suite green; commit.

## Stream 2: Core (owner of `runner/claude.py`, `service/executors.py`, `workspace/workspace.py`, `checks/runner.py`)

### Task 2.1: bubblewrap command builder
**Files:** `sandbox/bwrap.py`, `tests/sandbox/test_bwrap_args.py`
- [ ] Tests per profile table in the spec: `.git` ro except `git`; clone ro for `review`; no `/run`, `/home`, docker socket; env is exactly the allowlist plus `spec.env`; token value absent from argv.
- [ ] `resolve_ro_paths(paths) -> list[Path]` rejects, after symlink resolution, every path the spec lists and any parent of one. Same absolute mount point; PATH extended.

### Task 2.2: running it, with network
**Files:** `sandbox/runner.py`, `tests/sandbox/test_isolation.py` (real bwrap; skipped with a loud reason only if binaries are missing)
- Verified recipe: `unshare --user --map-root-user --net` helper waits on a pipe; `slirp4netns --configure --disable-host-loopback --ready-fd --exit-fd <pid> tap0`; helper adds `ip route add unreachable` for `10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10` plus the host's own global IPv4 addresses, then execs `bwrap --unshare-user --uid U --gid G --unshare-pid --die-with-parent ...` without `--unshare-net`. DNS is `10.0.2.3` in a private resolv.conf. Profile `git` uses `--unshare-net` and no slirp.
- [ ] Tests, each from inside a real sandbox: a file in a fake home is unreadable; X abstract socket, a `127.0.0.1` listener and a `0.0.0.0` listener via the host LAN IP all refuse; writing `.git/config` fails; `setsid sleep` is gone after `terminate`, after normal exit, and after `kill -9` of the parent; host env secrets absent from `env` and `/proc/*/environ`; route deletion is denied; slirp killed mid-run ends without orphans.

### Task 2.3: everything through the sandbox; `run_as` removed
- [ ] `ClaudeCodeRunner(config, sandbox)`, `Workspace(config, sandbox)`, checks use `Sandbox`; bundles pass through `ro_binds`/`rw_binds`; `CLAUDE_CONFIG_DIR` is an empty dir in the sandbox home; `claude` path resolved per run; `DISABLE_AUTOUPDATER=1`.
- [ ] Remove `run_as`, sudo paths, `deploy/install.sh`, the unit file, socket group. Old config key gives a Russian hint. Remotes: `https://github.com/` or an absolute path only.
- [ ] Tests: diff for review uses `--text --no-textconv` (`*.py -diff` in `.gitattributes` does not hide a change); a nested repo or new submodule crashes the DEV attempt; symlink out of the clone leaks nothing; global/system git config ignored.

### Task 2.4: secrets
**Files:** `security/redact.py`, `security/secrets.py`
- `Redactor(values).redact(text) -> str`, applied to logs, events, prompts, errors, diffs before storage/publish. `scan_diff(diff, known, exceptions) -> list[SecretHit(file, line, kind)]`: known tokens (never excepted), GitHub, Anthropic, AWS, Google, Slack, Telegram bot tokens, private key blocks.
- [ ] Tests: hit in added lines only; the hit never carries the value; DEV attempt crashes before a commit exists; exception works for a pattern but not for a known token. Build fake keys at runtime by concatenation so no scanner flags the repo.

### Task 2.5: background service and setup
**Files:** `launcher.py`, `service/__main__.py`, `cli/service_cmds.py`, `deploy/README.md`, `README.md`
- [ ] `env` file parsed by the service (refuse if group/world readable); flock; log file; exits when its socket file disappears; stop semantics from the spec; `AO_SOCKET` disables autostart.
- [ ] `ao setup`, `ao doctor`, `ao service status|stop`. Tests: 8 concurrent `ensure_running` give one pid; stale socket after `kill -9`; launch failure returns the log tail; setup overwrites nothing.

### Task 2.6: SECURITY step
**Files:** `security/prompt.py`, `service/executors.py`, `docs/examples/project.toml`
- [ ] `SecurityExecutor`: fixed scope prompt in code from spec section 5 + project prompt appended; own findings schema with required `category` (one value is `secret`); reviewer findings are not shown to it.
- [ ] Tests: high returns to DEV; `secret` is forced to critical, sets `tainted`, blocks, notifies, never publishes; retry starts from base with no earlier commit in the published branch; security medium/low appear in the PR body only as a count; missing agent stops with a clear reason.
- [ ] e2e suite uses the real sandbox with fake claude.

## Stream 3: History (owner of `history/`, `db/history.py`, `cli/history_cmds.py`)

### Task 3.1: storage
- [ ] `HistoryStore` mixed into `Database`: `record_prompt`, `append_event`, commit insert inside `finish_step`, reads for every contract method. Limits: diff 2 MB, event 256 KB, 20 MB per attempt, always marked; purge at 30 days for HUMAN/BLOCKED only; prompt, commits and findings stay.
- [ ] `parse_events(stream_json_line) -> list[AttemptEventIn]` (`history/events.py`): file from Read/Edit/Write/MultiEdit/NotebookEdit input, repo-relative; malformed lines give `[]`, never raise.

### Task 3.2: queries and CLI
- [ ] `list_history` keyset cursor: stable while rows are inserted. `checked_commit` findings do not match the agent filter. `error_context` for an error introduced in DEV round 2 returns round 2's commit, diff, prompt and events touching that file; works with the clone deleted; preexisting/unknown give no culprit.
- [ ] `Service` methods; `ao history`, `ao commit show <sha>`, `ao errors show <id>`.

### Task 3.3: wiring (after the core merge)
- [ ] Runner emits events, executors record prompt and input finding ids, DEV returns `StepResult.commit`; redaction applied. e2e: the two-round scenario through the real service.

## Stream 4: App (owner of `app/`, `cli/app_cmd.py`, the `app` extra in `pyproject.toml`)

Runs against `FakeService`; `ensure_running` is injected.

### Task 4.1: connection and main window
- [ ] Bridge between asyncio client and Qt that never blocks the UI thread; reconnect resumes the log without gaps or duplicates; offline keeps data read-only; service restart at most 3 times in 5 minutes; version mismatch offers a restart.
- [ ] Three columns per the spec; BLOCKED and HUMAN first; live updates.

### Task 4.2: task card and editors
- [ ] Card with attempts, live log, errors, commits, block reason; stop/resume/retry enabled by state; new task requires a criterion; project editor (steps with mandatory ones locked, checks, protected paths with a warning when empty, sandbox paths, exceptions); agent editor; ready-made `security` agent prompt offered.

### Task 4.3: history, error context, service screen
- [ ] History with filters and paging; error view walks error -> commit/diff -> attempt/prompt -> actions, with explicit "виновник не установлен" and "не записано"; security badge and filter; service screen with missing tokens and stop.
- [ ] All agent text rendered as plain text; PR link opens only for `https://github.com/`; a 2 MB diff and 50k log lines keep the window responsive.
- [ ] Tests with `QT_QPA_PLATFORM=offscreen`; screenshots of every screen in both themes to the scratch path given by the orchestrator.

## Task 5: Integration and acceptance

- [ ] Merge core, history, app; Task 3.3; app against the real service.
- [ ] Two fresh checkers per stream and on the whole: spec reviewer and security reviewer. Critical/important findings go back to the stream owner; a Critical that survives two rounds goes to the human.
- [ ] Every line of the spec's acceptance section is demonstrated. The real-Claude run waits for the author's token.
- [ ] Update `docs/design.md` where the new spec replaces it.
