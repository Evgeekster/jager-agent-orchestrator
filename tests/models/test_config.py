from pathlib import Path

from agent_orchestrator.models import Config


def test_load_toml(tmp_path, monkeypatch):
    f = tmp_path / "c.toml"
    f.write_text('db_path = "/a/s.db"\nsocket_path = "/a/s"\nclone_root = "/c"\nmirror_root = "/m"\n')
    c = Config.load(f)
    assert c.db_path == Path("/a/s.db") and c.git_bin == "git" and c.run_as == []


def test_production_defaults_and_tokens(monkeypatch):
    c = Config.production_defaults()
    assert c.run_as == ["sudo", "-n", "-u", "agent"]
    assert c.socket_path == Path("/run/agent-orchestrator/api.sock")
    monkeypatch.delenv("AO_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("AO_TELEGRAM_TOKEN", raising=False)
    assert c.github_token() is None and c.telegram_token() is None
    monkeypatch.setenv("AO_GITHUB_TOKEN", "x")
    monkeypatch.setenv("AO_TELEGRAM_TOKEN", "y")
    assert c.github_token() == "x" and c.telegram_token() == "y"
