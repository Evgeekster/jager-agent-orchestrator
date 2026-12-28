from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agent_orchestrator.models import Config
from agent_orchestrator.service.__main__ import main

DEPLOY = Path(__file__).parents[2] / "deploy"


def write_config(cfg: Config, path: Path) -> Path:
    path.write_text(
        f'db_path = "{cfg.db_path}"\nsocket_path = "{cfg.socket_path}"\n'
        f'clone_root = "{cfg.clone_root}"\nmirror_root = "{cfg.mirror_root}"\n'
        f'claude_bin = "{cfg.claude_bin}"\n'
        + (f"run_as = {json.dumps(cfg.run_as)}\n" if cfg.run_as else "")
    )
    return path


def test_check_config_ok(cfg, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("AO_GITHUB_TOKEN", "ghp_should_not_print")
    assert main(["check-config", "--config", str(write_config(cfg, tmp_path / "c.toml"))]) == 0
    out = capsys.readouterr().out
    assert "OK" in out and "ghp_should_not_print" not in out


def test_check_config_warns_when_run_as_is_empty(cfg, tmp_path, capsys):
    assert cfg.run_as == []
    assert main(["check-config", "--config", str(write_config(cfg, tmp_path / "c.toml"))]) == 0
    err = capsys.readouterr().err
    assert "run_as" in err and "ВНИМАНИЕ" in err
    sudo = write_config(cfg.model_copy(update={"run_as": ["sudo", "-n", "-u", "agent"]}), tmp_path / "s.toml")
    assert main(["check-config", "--config", str(sudo)]) == 0
    assert "ВНИМАНИЕ" not in capsys.readouterr().err


def test_check_config_rejects_bad_files(cfg, tmp_path, capsys):
    assert main(["check-config", "--config", str(tmp_path / "missing.toml")]) == 1
    bad = tmp_path / "bad.toml"
    bad.write_text('db_path = "/x"\n')
    assert main(["check-config", "--config", str(bad)]) == 1
    missing_bin = write_config(cfg.model_copy(update={"claude_bin": "/no/such/claude"}), tmp_path / "m.toml")
    assert main(["check-config", "--config", str(missing_bin)]) == 1
    assert capsys.readouterr().err


def test_example_config_parses():
    cfg = Config.load(DEPLOY / "config.example.toml")
    assert cfg.run_as == ["sudo", "-n", "-u", "agent"]


@pytest.mark.parametrize("script", ["install.sh"])
def test_install_script_lints(script):
    path = DEPLOY / script
    subprocess.run(["bash", "-n", str(path)], check=True)
    text = path.read_text()
    assert "set -euo pipefail" in text
    assert "Defaults:orchestrator !use_pty" in text
    assert "orchestrator-ui" in text
    assert "/bin/sh" in text and "/usr/bin/env" in text and "/bin/kill" in text
    assert "NOPASSWD" in text
    assert "EUID" in text or "id -u" in text  # root check


def test_unit_file_has_the_required_directives():
    text = (DEPLOY / "agent-orchestrator.service").read_text()
    for needle in (
        "User=orchestrator", "RuntimeDirectory=agent-orchestrator",
        "EnvironmentFile=/etc/agent-orchestrator/env", "Restart=on-failure", "OnFailure=",
        "agent-orchestrator serve --config",
    ):
        assert needle in text


def test_console_script_is_declared():
    toml = (Path(__file__).parents[2] / "pyproject.toml").read_text()
    assert 'agent-orchestrator = "agent_orchestrator.service.__main__:main"' in toml


def _unit_lines():
    return [ln.strip() for ln in (DEPLOY / "agent-orchestrator.service").read_text().splitlines()]


def test_unit_lets_the_service_reach_the_ui_group():
    lines = _unit_lines()
    assert "SupplementaryGroups=orchestrator-ui" in lines
    assert "RuntimeDirectoryMode=0755" in lines
    assert not any("#" in ln and not ln.startswith("#") for ln in lines)  # systemd has no inline comments


def test_install_script_state_dirs_are_traversable_by_agent():
    text = (DEPLOY / "install.sh").read_text()
    assert "usermod -aG orchestrator-ui orchestrator" in text
    for spec in ("-m 0711 -o orchestrator -g orchestrator /var/lib/agent-orchestrator\n",
                 "-m 0711 -o orchestrator -g orchestrator /var/lib/agent-orchestrator/mirrors\n",
                 "-m 0755 -o orchestrator -g orchestrator /var/lib/agent-orchestrator/mirrors/bundles\n"):
        assert spec in text


def allowed_programs() -> set[str]:
    for ln in (DEPLOY / "install.sh").read_text().splitlines():
        if ln.startswith("orchestrator ALL=(agent) NOPASSWD:"):
            return {p.strip() for p in ln.split("NOPASSWD:")[1].split(",")}
    raise AssertionError("no sudoers rule")


async def test_every_run_as_program_is_in_the_sudoers_list(config, git_remote, fake_claude_env, tmp_path):
    from agent_orchestrator.checks import run_checks
    from agent_orchestrator.models import AgentSnapshot, Attempt, Check, Project, Role, Step, Task
    from agent_orchestrator.runner.base import RunRequest
    from agent_orchestrator.runner.claude import ClaudeCodeRunner
    from agent_orchestrator.workspace.workspace import Workspace

    fake_claude_env("slow", FAKE_CLAUDE_SLEEP="30", FAKE_CLAUDE_IGNORE_TERM="1")
    log = tmp_path / "wrap.log"
    wrapper = tmp_path / "wrap.sh"
    # records argv[0] of each wrapped command; stubs kill so only the service's own killpg acts
    wrapper.write_text(f'#!/bin/sh\necho "$1" >> {log}\n[ "$1" = /bin/kill ] && exit 0\nexec "$@"\n')
    wrapper.chmod(0o755)
    cfg = config.model_copy(update={"run_as": [str(wrapper)]})
    project = Project(name="demo", repo="o/d", remote_url=str(git_remote))
    task = Task(id=7, project_id=1, title="t", description="d", acceptance_criteria=["x"])
    ws = Workspace(cfg)
    info = await ws.prepare_clone(project, task)
    task.base_commit = info.base_commit
    snap = AgentSnapshot(name="dev-1", role=Role.dev, cli="claude", model="m", prompt="p",
                         allowed_tools=[], disallowed_tools=[], timeout_s=1)
    (info.path / "f.txt").write_text("x\n")
    task.head_commit = await ws.checkpoint(
        project, task, Attempt(id=1, task_id=7, step=Step.DEV, number=1), snap, info.base_commit
    )
    await ws.export_branch(project, task)
    await run_checks(ws, project, task, [Check(project_id=1, position=0, name="slow", command="sleep 300", timeout_s=1)])
    await ClaudeCodeRunner(cfg, kill_grace_s=0.3).run(
        RunRequest(snapshot=snap, prompt="p", cwd=info.path, extra_env={"AO_X": "1"}), _Sink()
    )

    used = set(log.read_text().split("\n")) - {""}
    prod = {cfg.claude_bin: "/usr/local/bin/claude", cfg.git_bin: "/usr/bin/git"}
    used = {prod.get(u, u) for u in used}
    allowed = allowed_programs() | {"/usr/local/bin/claude"}  # install.sh substitutes $CLAUDE_BIN
    allowed.discard("$CLAUDE_BIN")
    assert {"/bin/mkdir", "/bin/rm", "/bin/chmod", "/bin/kill", "/bin/sh", "/usr/bin/env"} <= used
    assert used <= allowed, sorted(used - allowed)


class _Sink:
    async def __call__(self, stream, text):
        pass
