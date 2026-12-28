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


def test_fake_githost_option(tmp_path):
    import pytest
    from pydantic import ValidationError

    base = dict(db_path="/a/s.db", socket_path="/a/s", clone_root="/c", mirror_root="/m")
    assert Config(**base).githost == "github"
    assert Config(**base, githost="fake-file", fake_githost_path=tmp_path / "prs.json").githost == "fake-file"
    with pytest.raises(ValidationError):
        Config(**base, githost="fake-file")


def test_unknown_keys_are_rejected(tmp_path):
    """A misspelt `run_as` must not silently run agents as the orchestrator."""
    import pytest
    from pydantic import ValidationError

    f = tmp_path / "c.toml"
    f.write_text('db_path = "/a"\nsocket_path = "/s"\nclone_root = "/c"\nmirror_root = "/m"\nrun_ass = ["sudo"]\n')
    with pytest.raises(ValidationError, match="run_ass"):
        Config.load(f)
