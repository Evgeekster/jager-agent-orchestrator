from __future__ import annotations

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
    )
    return path


def test_check_config_ok(cfg, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("AO_GITHUB_TOKEN", "ghp_should_not_print")
    assert main(["check-config", "--config", str(write_config(cfg, tmp_path / "c.toml"))]) == 0
    out = capsys.readouterr().out
    assert "OK" in out and "ghp_should_not_print" not in out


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
