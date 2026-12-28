# Этап 1: передача автору

Ветка stage-1 (от main 2378922 до 46a0ec0). Набор тестов: 376 passed, 6 skipped, 10 прогонов из 10.

## Нерешённая критичная находка

Final residual (Critical, pre-existing, NOT fixed — no second wave per process): agent-writable clone .git (replace refs, grafts, smudge/clean filters, diff.external/textconv, hooks, fsmonitor, include.path, alternates) lets CHECKS/REVIEW see content different from what PUBLISH pushes. Proposed fix: diff/blame in service-owned mirror with GIT_NO_REPLACE_OBJECTS + hardened -c; sanitize clone .git before non-DEV steps; verify worktree vs mirror tree. Residual even then: setsid-detached agent processes (needs uid-wide sweep or cgroup). → surfaced to author.

## Решения оркестратора

- Ruling: streams of the design plan run sequentially, one implementer at a time — skill forbids parallel implementers; plan's "Решает автор" allows fewer streams — costs wall-clock only.
- Ruling: wave-0 contracts not held for author approval; flagged in final report — contracts are reversible — rework of later tasks if rejected.
- Ruling: PySide6 app waits for stage 1, as the spec says.
- Ruling: "second project without code change" verified with a local fixture repo (E2E 3); real second GitHub project is the author's step.
- Ruling: `fail` from non-returnable steps (TESTS/DEV/PUBLISH) is treated as crash — spec defines fail only via findings.
- Ruling: Task 5 may make ONE tiny real `claude -p --json-schema` call (haiku, budget 0.05) to observe structured_output — de-risks review parsing — costs cents.
- Ruling: Task 2 fix may make one more tiny real call with --json-schema (supersedes the Task 5 ruling above) — grounds parser in real output — cents.
- Ruling: split models — FindingBase (severity,title,scenario,file,line,detail; agent-facing), FindingIn(FindingBase)+attribution: Attribution|None, Finding(FindingBase)+id,task_id,attempt_id,status,attribution: Attribution (default kind unknown; holds commit, commit_subject, attempt_id, snippet). Flat introduced_* fields removed from Finding (DB columns stay; DB layer maps). Task 5 parse_findings validates FindingBase and drops agent-supplied attribution — spec says attribution comes from git blame, not the agent — costs a small rework if wrong.
- Ruling: finish_step must refuse non-running attempts (promoted from minor) — Task 4 stop/recovery relies on interrupted attempts never being finished — small extra work.
- Ruling: under run_as pass extra_env via `env K=V` prefix (sudo env_reset). → Task 8 sudoers must allow `kill` and `env` as agent besides claude/git/sh.
- Ruling: read-only roles use allowlist `--tools Read,Grep,Glob` + denylist Edit,Write,MultiEdit,NotebookEdit,Bash — spec: reviewers can't get write tools/Bash.
- Ruling: prompt always via stdin (E2BIG, /proc cmdline exposure); spawn OSError → RunResult.error.
- Task 6: implementer DONE_WITH_CONCERNS (2625157); auto mode flagged its report as [Deception]; controller verified: suite 231 passed/6 skipped (matches), no remote/push, repo git config untouched, token only via GIT_ASKPASS env. No RED run (tests written after code). Commits e8e0c37, 0199bd5, 2625157 carry `Co-Authored-By: Claude Sonnet 5.5` instead of the Opus line — Ruling: leave history as is (accurate authorship), note in final report.
- Ruling: follow_log subscribe-before-history accepted (improvement over brief order).
- Ruling: LogPage gains attempt_status (contract change) so follow_log / `ao log -f` end for finished attempts → Task 8 Service.read_log must fill it.
- Ruling: ApiServer loses client_queue_max; → Task 8 builds EventBus(queue_size=config.client_queue_max).
- Ruling: socket bound under umask 0o117; live-socket probe before unlink.
- Ruling: sudoers allows exactly claude, /usr/bin/git, /bin/sh, /usr/bin/env, /bin/kill, /bin/mkdir, /bin/rm, /bin/chmod as agent; code uses absolute paths; test cross-checks programs used vs install.sh list.
- Ruling: unit SupplementaryGroups=orchestrator-ui, RuntimeDirectoryMode=0755; /var/lib/agent-orchestrator & mirrors 0711, bundles 0755.
- Ruling: E2E 4 must show (a) a forced mid-stream client disconnect with ≥1 new line after reconnect, gapless seqs == DB, and (b) a service restart reconnect ending on interrupted — kill-only version proves nothing if lines were all delivered — cost if wrong: a slightly more complex test with a test hook in ApiClient.
- Ruling: preexisting finding keeps introduced_commit = blamed pre-task commit (not None) — useful provenance, DB layer designed so — cost if wrong: UI must not label it as an agent commit.
- Ruling: DB is the authority for base/head/attempt identity; checkpoint = symbolic-ref ao/task-N + reset --soft attempt base + commit; export pins ref to head_commit and verifies; blame maps sha→attempt via DB — why: closes C1/C2/I3 with one rule — cost if wrong: an agent's own intermediate commits are squashed into one per attempt (history detail lost).
- Ruling: GitHub token only for https://github.com/ remotes; remote_url validated, `--` before URLs — cost if wrong: GitHub Enterprise remotes need a config change later.
- Ruling: fix wave on opus (security-critical, cross-module) — cost: higher spend.
- Ruling: deferred past stage 1: interrupted attempts don't count to crash limit; diff fence injection; --strict-mcp-config; OnFailure= unit; E2E 2 on_recover vs DEV reset; task bundle symlink.

## Отложенные мелочи

- Task 1: minor (deferred): models/__init__ __all__ exports submodule names; Config lacks extra="forbid"; numeric fields lack ge bounds (max_returns); missing tests for QUEUED guard and retry_blocked with blocked_step=None.
- Task 2: minor (deferred): sequence scenario without state dir silently uses step 0; fake never reads prompt; no tests for hello_event/TaskDetail/LogPage; unused AgentRunner import; test_unknown_flags_ignored checks only rc.
- Task 2: minor (deferred): loose assertion `("user", None) in fake or scenario == "ok"` in test_fake_emits_same_line_types...; ok-scenario key comparison excludes thinking keys.
- Task 2b: minor (deferred): ErrorReport detail/snippet untruncated; weak hasattr test for task_errors; brittle annotation-equality test; _truncate no marker/annotation; README.md line 1 existence not asserted in fakes test; long test lines.
- Task 3: minor (deferred): save_project/update with missing id returns None behind type: ignore; telegram _scrub dead code and non-object JSON → AttributeError; outbox warning logs only class name; out-of-order delivery undocumented; test gaps (unknown attempt, list_tasks by project, mixed dispatcher run, pytest.raises(Exception) in test_telegram, unused helper param); star-import of db fixtures in tests/notify; _log_state unbounded; read_log from_seq inclusive (matches protocol).
- Task 4: minor (deferred): on_recover failure aborts remaining recovery; stop racing a finishing step applies the result (counters may advance) — consider running.stopped check / cancelling(); SubscriberOverflow raised only once then get() blocks (API must close on first overflow); executor-internal TimeoutError misreported as step timeout (use timeout.expired()); task_changed published twice on stop; test gaps (concurrent run_one_step serialization, stop of non-running task, log event on stop path), test uses private sub._queue and bus swap; __import__ hack in tests; untyped project, type: ignore at engine.py:133; no RED evidence in first round.
- Task 4: minor (deferred): persistent finish_step failure creates one interrupted attempt per poll (DB down); no test for _publish_* failure after finish_step.
- Task 5: minor (deferred): diff fence injection (use longer fence); secrets can be re-added via extra_env; render_line AttributeError on malformed lines / stream-limit ValueError escape run(); grandchildren left on normal exit; unused imports & cross-test imports in tests/review; test_claude expected-loading asserts only type; timing-dependent streaming test.
- Task 6: minor (deferred): checks suppress(BaseException) swallows outer cancel; proc not reaped if pump cancelled; extract_location absolute `..` path; ao.baseCommit agent-writable, not cross-checked; no per-task lock in prepare_clone; no transfer.fsckObjects on agent bundle fetch; base bundle not deleted; consider --force-with-lease; clean -fdx reinstall cost (accepted); git error text argv[:6] may expose URL userinfo; PR body length cap; vacuous os.environ assertion; star-import fixtures; token sent to any https remote (per ruling); checks cwd=clone from service process under sudo (same as runner).
- Task 6: minor (deferred): find_open_pr builds PullRequest for all items before branch filter (one malformed PR fails lookup); late import of build_env in workspace.py; duplicated snapshot helper in tests; blame git.run OSError still raises (missing git binary).
- Task 7: minor (deferred): server _dump doesn't recurse into dicts; CLI project save not atomic (say so in error); awkward kind check and `?` placeholders in errors table; EventBus_ helper in-function import; test gaps (double subscribe, ao log service unreachable, follow_log max_reconnects); MAX_LINE_BYTES should live in protocol.py; 50 ms overflow watcher (accepted).
- Task 8: minor (deferred): unused STOP_WAIT_S; no cleanup if api.start/recover raises (http client leak); clean -fdx cost → note in README; check-config doesn't check run_as/sudoers agreement; untested head==base attribution path.
- Task 8: minor (deferred): no test pins base bundle mode 0644 (UMask=0077 relies on explicit chmod); sudoers hardcodes /usr/bin/git (git_bin must match — document); sudoers test maps git/claude bins so can't catch bare names; stray import order in workspace.py.
- Task 9: minor (deferred): killpg after reaping leader in conftest; second-project test doesn't verify its different checks ran; in-function imports in test_config; FileGitHost not atomic (test double, ok). (Fixed in round 1: fake-host assert→check+warning, preexisting test asserts no attribution.)
- Task 9: minor (deferred): E2E 4 snapshot `before` after accepted>=2 (buffered lines could satisfy check); redundant mid-run sorted assert.
- Final minor (deferred): kill_group after reaping leader may hit a recycled pgid (check _group_exists first); service-side update-ref/symbolic-ref without core.hooksPath=/dev/null; generic error after missing-marker re-clone.

## Шаги автора

1. Решить судьбу нерешённой находки (до слияния или отдельным этапом).
2. sudo bash deploy/install.sh, положить AO_GITHUB_TOKEN/AO_TELEGRAM_TOKEN в /etc/agent-orchestrator/env (0600), agent-orchestrator check-config.
3. Прогнать настоящую задачу cloud-emulator до PR (приёмка этапа 1).
4. Коммит 41a29b1 подписан Opus по ошибке оркестратора, код писал Sonnet.
