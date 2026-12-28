from __future__ import annotations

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
    bad.write_text('db_path = "/x"\npoll = 1\n')
    assert main(["check-config", "--config", str(bad)]) == 1
    missing_bin = write_config(cfg.model_copy(update={"claude_bin": "/no/such/claude"}), tmp_path / "m.toml")
    assert main(["check-config", "--config", str(missing_bin)]) == 1
    assert capsys.readouterr().err


def test_example_config_parses():
    cfg = Config.load(DEPLOY / "config.example.toml")
    assert cfg.poll_interval_s == 1.0


def test_console_script_is_declared():
    toml = (Path(__file__).parents[2] / "pyproject.toml").read_text()
    assert 'agent-orchestrator = "agent_orchestrator.service.__main__:main"' in toml


def test_nothing_asks_for_root_any_more():
    root = Path(__file__).parents[2]
    files = [*root.glob("src/**/*.py"), *DEPLOY.iterdir(), root / "README.md", *root.glob("docs/examples/*")]
    for f in files:
        text = f.read_text()
        for word in ("sudo", "systemctl", "useradd"):
            assert word not in text, f"{word} in {f}"
