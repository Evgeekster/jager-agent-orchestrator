"""`ao setup`, `ao doctor`, `ao service ...` and starting the service on demand."""
import asyncio
import contextlib
import json
import os
import stat
from pathlib import Path

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.cli import common, main as cli, service_cmds
from agent_orchestrator.launcher import LaunchError
from agent_orchestrator.models import AttributionKind, ServiceStatus, utcnow
from agent_orchestrator.paths import Paths
from tests.api.fakes import log_line, make_error
from tests.fakes.procs import alive


@pytest.fixture
def paths(monkeypatch, tmp_path_factory):
    root = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(root))
    for name in ("CONFIG_HOME", "STATE_HOME", "DATA_HOME"):
        monkeypatch.delenv(f"XDG_{name}", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root / "run"))
    return Paths.from_env()


def run(*argv) -> int:
    with pytest.raises(SystemExit) as e:
        cli.main(list(argv))
    return e.value.code


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ---- setup ----

def test_setup_creates_everything_private(paths, capsys):
    assert run("setup") == 0
    assert mode(paths.env_file) == 0o600 and mode(paths.config_file) == 0o600
    for d in (paths.config_file.parent, paths.state_dir, paths.mirrors, paths.clones):
        assert mode(d) == 0o700
    from agent_orchestrator.models import Config
    from agent_orchestrator.service.env_file import TOKENS, read_env_file

    assert Config.load(paths.config_file, paths).db_path == paths.db
    assert read_env_file(paths.env_file) == dict.fromkeys(TOKENS, "")
    desktop = Path.home() / ".local/share/applications/agent-orchestrator.desktop"
    text = desktop.read_text()
    assert "[Desktop Entry]" in text and text.count("Exec=") == 1 and "app" in text
    assert "claude setup-token" in capsys.readouterr().out


def test_setup_overwrites_nothing(paths, capsys):
    assert run("setup") == 0
    desktop = Path.home() / ".local/share/applications/agent-orchestrator.desktop"
    files = (paths.config_file, paths.env_file, desktop)
    for f in files:
        f.write_text("# mine\n")
    paths.env_file.chmod(0o640)
    capsys.readouterr()
    assert run("setup") == 0
    assert all(f.read_text() == "# mine\n" for f in files)
    assert mode(paths.env_file) == 0o640 and "chmod 600" in capsys.readouterr().out


def test_config_example_is_what_setup_writes():
    assert (Path(__file__).parents[2] / "deploy/config.example.toml").read_text() == service_cmds.CONFIG_TEMPLATE


def test_desktop_entry_quotes_the_command():
    line = next(x for x in service_cmds.desktop_entry(Path('/a b/100%/"q"/ao')).splitlines() if x.startswith("Exec="))
    assert line == r'Exec="/a b/100%%/\\"q\\"/ao" app'


# ---- doctor ----

@pytest.fixture
def claude(paths):
    script = Path.home() / "tools/claude"
    script.parent.mkdir()
    script.write_text('#!/bin/sh\necho "9.9.9 (fake)"\n')
    script.chmod(0o755)
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text(f'claude_bin = "{script}"\n')
    return script


def test_doctor_runs_the_real_sandbox(paths, claude, capsys, monkeypatch):
    monkeypatch.setattr(service_cmds, "NETWORK_PROBE", "true")  # the real one needs the Internet
    paths.env_file.write_text("CLAUDE_CODE_OAUTH_TOKEN=very-secret-value\nAO_GITHUB_TOKEN=\n")
    paths.env_file.chmod(0o600)
    code = run("doctor")
    out = capsys.readouterr().out
    assert code == 1, out  # the GitHub token is missing
    assert "9.9.9 (fake)" in out and "git version" in out and "very-secret" not in out
    bad = [x for x in out.splitlines() if x.startswith("НЕТ")]
    assert len(bad) == 1 and "AO_GITHUB_TOKEN" in bad[0]
    assert "AO_TELEGRAM_TOKEN" in out
    assert not paths.state_dir.exists()  # it only looks
    paths.env_file.write_text("CLAUDE_CODE_OAUTH_TOKEN=very-secret-value\nAO_GITHUB_TOKEN=another-value\n")
    assert run("--json", "doctor") == 0
    assert all(c["ok"] or c["optional"] for c in json.loads(capsys.readouterr().out)["checks"])


def test_doctor_reports_a_closed_network_and_a_missing_claude(paths, claude, capsys, monkeypatch):
    monkeypatch.setattr(service_cmds, "NETWORK_PROBE", "exit 1")
    claude.unlink()
    assert run("doctor") == 1
    bad = "\n".join(x for x in capsys.readouterr().out.splitlines() if x.startswith("НЕТ"))
    assert "сеть" in bad and "claude" in bad


def test_doctor_without_the_sandbox_programs(paths, claude, capsys, monkeypatch):
    monkeypatch.setattr("agent_orchestrator.sandbox.runner._which", lambda name: None)
    assert run("doctor") == 1
    assert "bubblewrap" in capsys.readouterr().out


def test_doctor_with_a_broken_config(paths, capsys):
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text("nonsense = 1\n")
    assert run("doctor") == 1 and "nonsense" in capsys.readouterr().out


def test_doctor_names_places_it_cannot_write_to(paths, claude, capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(service_cmds, "NETWORK_PROBE", "true")
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o500)
    with open(paths.config_file, "a") as f:
        f.write(f'clone_root = "{closed}/clones"\ndb_path = "/proc/x/state.db"\nsocket_path = "/tmp/{"x" * 120}/api.sock"\n')
    assert run("doctor") == 1
    out = capsys.readouterr().out
    assert f"{closed}/clones" in out and "/proc/x" in out and "слишком длинный" in out


def test_doctor_explains_the_switch_of_the_kernel(paths, claude, capsys, monkeypatch, tmp_path):
    from agent_orchestrator.sandbox import runner

    switch = tmp_path / "switch"
    switch.write_text("1\n")
    monkeypatch.setattr(runner, "USERNS_SWITCH", switch)
    monkeypatch.setattr(service_cmds, "NETWORK_PROBE", "true")
    run("doctor")
    assert "apparmor" not in capsys.readouterr().out  # it works all the same: nothing to explain
    real = runner._which
    monkeypatch.setattr(runner, "_which", lambda name: "/bin/false" if name == "unshare" else real(name))
    assert run("doctor") == 1
    out = capsys.readouterr().out
    assert out.count("kernel.apparmor_restrict_unprivileged_userns=1") == 1 and "администратор" in out


# ---- autostart ----

@pytest.fixture
def launches(monkeypatch, sock):
    calls = []

    async def ensure(paths, timeout_s=10):
        calls.append(paths)
        return sock

    monkeypatch.setattr(common, "ensure_running", ensure)
    return calls


async def test_a_command_starts_the_service_unless_a_socket_is_named(server, sock, paths, launches, monkeypatch, capsys):
    assert await asyncio.to_thread(run, "project", "list") == 0
    assert launches == [paths]
    assert await asyncio.to_thread(run, "--socket", str(sock), "project", "list") == 0
    monkeypatch.setenv("AO_SOCKET", str(sock))
    assert await asyncio.to_thread(run, "project", "list") == 0
    assert len(launches) == 1


async def test_following_a_log_uses_the_started_service(server, sock, facade, paths, launches, capsys):
    from agent_orchestrator.models import AttemptStatus

    facade.log_lines, facade.attempt_status = [log_line(0)], AttemptStatus.finished
    assert await asyncio.wait_for(asyncio.to_thread(run, "log", "7", "--follow"), 10) == 0
    assert capsys.readouterr().out == "[0] line 0\n"


def test_a_failed_start_shows_the_log(paths, monkeypatch, capsys):
    async def ensure(paths, timeout_s=10):
        raise LaunchError("сервис завершился с кодом 1", "last \x1b[31mline")

    monkeypatch.setattr(common, "ensure_running", ensure)
    assert run("project", "list") == 1
    err = capsys.readouterr().err
    assert "сервис завершился с кодом 1" in err and "last <U+001B>[31mline" in err


def test_help_and_errors_start_nothing(paths, launches):
    assert run("--help") == 0 and run("nonsense") == 2 and launches == []


# ---- service status / stop ----

def test_status_and_stop_do_not_start_it(paths, launches, capsys):
    assert run("service", "status") == 1 and "не запущен" in capsys.readouterr().out
    assert run("--json", "service", "status") == 1 and json.loads(capsys.readouterr().out) == {"running": False}
    assert run("service", "stop") == 0 and "не запущен" in capsys.readouterr().out
    assert launches == [] and not paths.state_dir.exists()


@pytest.fixture
def control(facade, server):
    """A facade with service control; `busy`: a step is running."""
    facade.busy, facade.stops = False, []

    async def status():
        return ServiceStatus(pid=2**22 + 1, version="1", protocol=p.PROTOCOL_VERSION, started_at=utcnow(),
                             running_task_id=4 if facade.busy else None, running_attempt_id=9 if facade.busy else None,
                             problems=["нет bwrap"], missing_tokens=["AO_GITHUB_TOKEN"], env_path="/x/env")

    async def stop(force):
        facade.stops.append(force)
        if facade.busy and not force:
            raise p.ApiError(p.INVALID_STATE, "идёт шаг задачи #4")

    facade.service_status, facade.stop_service = status, stop
    return facade


async def test_status_text(control, sock, capsys):
    assert await asyncio.to_thread(run, "--socket", str(sock), "service", "status") == 0
    out = capsys.readouterr().out
    assert "нет bwrap" in out and "AO_GITHUB_TOKEN" in out and "/x/env" in out


@pytest.mark.parametrize("answer,stops,code", [("д", [False, True], 0), ("y", [False, True], 0), ("", [False], 1)])
async def test_stop_asks_when_a_step_is_running(control, sock, monkeypatch, capsys, answer, stops, code):
    control.busy = True
    monkeypatch.setattr(service_cmds, "ask", lambda question: answer)
    assert await asyncio.to_thread(run, "--socket", str(sock), "service", "stop") == code
    assert control.stops == stops


async def test_stop_without_a_terminal_needs_force(control, sock, capsys):
    control.busy = True
    assert await asyncio.to_thread(run, "--socket", str(sock), "service", "stop") == 1
    assert "--force" in capsys.readouterr().err and control.stops == [False]
    assert await asyncio.to_thread(run, "--socket", str(sock), "service", "stop", "--force") == 0
    assert control.stops == [False, True]


async def test_real_service_started_and_stopped_by_the_cli(paths, capsys):
    paths.config_file.parent.mkdir(parents=True)
    assert await asyncio.to_thread(run, "--json", "project", "list") == 0
    assert json.loads(capsys.readouterr().out) == {"projects": []}
    pid = int(paths.lock_file.read_text())
    try:
        assert await asyncio.to_thread(run, "service", "status") == 0
        assert str(pid) in capsys.readouterr().out
        assert await asyncio.to_thread(run, "service", "stop") == 0
        assert not alive(pid) and not paths.socket.exists()
    finally:
        with contextlib.suppress(OSError):
            if b"agent_orchestrator.service" in Path(f"/proc/{pid}/cmdline").read_bytes():
                os.kill(pid, 9)


# ---- what agents wrote cannot drive the terminal ----

HOSTILE = "a\x1b[2J\x9b31m\u202eb\u200bc\u2028d\re"


async def test_human_output_is_plain_and_json_is_ascii(server, sock, facade, capsys):
    facade.errors = [make_error(title=HOSTILE + "\n[2] fake", snippet="x\ty\n" + HOSTILE)]
    facade.log_lines = [log_line(0).model_copy(update={"text": HOSTILE})]
    for argv in (("task", "errors", "1"), ("log", "7")):
        assert await asyncio.to_thread(run, "--socket", str(sock), *argv) == 0
        out = capsys.readouterr().out
        assert not any(c in out for c in "\x1b\x9b\u202e\u200b\u2028\r") and "<U+001B>" in out and "<U+202E>" in out
        assert not any(ln.startswith("[2] fake") for ln in out.splitlines())
        assert await asyncio.to_thread(run, "--socket", str(sock), "--json", *argv) == 0
        out = capsys.readouterr().out
        assert out.isascii() and "\x1b" not in out and "\x7f" not in out


def test_plain_keeps_text_newlines_and_tabs():
    assert common.plain("Привет\tмир\n👍") == "Привет\tмир\n👍"
    assert common.plain(common.plain("\x1b")) == "<U+001B>"


async def test_checked_commit_is_not_called_the_culprit(server, sock, facade, capsys):
    facade.errors = [make_error(attribution=AttributionKind.checked_commit)]
    assert await asyncio.to_thread(run, "--socket", str(sock), "task", "errors", "1") == 0
    out = capsys.readouterr().out
    assert "проверенный коммит, виновник не установлен" in out and "abcdef1" in out and "dev-1" not in out


async def test_stop_works_on_a_service_of_another_version(sock, capsys):
    asked = []

    async def handle(r, w):
        w.write(p.encode(p.Event(event=p.HELLO, data={"protocol": 999, "service_version": "9"})))
        if line := await r.readline():
            asked.append(p.decode(line))
            if not asked[-1].params["force"]:
                w.write(p.encode(p.Response(id=1, error=p.ErrorBody(code=p.INVALID_STATE, message="идёт шаг"))))
        w.close()

    server = await asyncio.start_unix_server(handle, path=str(sock))
    try:
        assert await asyncio.to_thread(run, "--socket", str(sock), "project", "list") == 1
        assert "ao service stop" in capsys.readouterr().err
        assert await asyncio.to_thread(run, "--socket", str(sock), "service", "stop") == 1
        assert "--force" in capsys.readouterr().err
        assert await asyncio.to_thread(run, "--socket", str(sock), "service", "stop", "--force") == 0
        assert [a.method for a in asked] == [p.SERVICE_STOP] * 2
    finally:
        server.close()
