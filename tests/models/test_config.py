from pathlib import Path

from agent_orchestrator.models import Config


def test_load_toml(tmp_path, monkeypatch):
    f = tmp_path / "c.toml"
    f.write_text('db_path = "/a/s.db"\nsocket_path = "/a/s"\nclone_root = "/c"\nmirror_root = "/m"\n')
    c = Config.load(f)
    assert c.db_path == Path("/a/s.db") and c.git_bin == "git"


def test_fake_githost_option(tmp_path):
    import pytest
    from pydantic import ValidationError

    base = dict(db_path="/a/s.db", socket_path="/a/s", clone_root="/c", mirror_root="/m")
    assert Config(**base).githost == "github"
    assert Config(**base, githost="fake-file", fake_githost_path=tmp_path / "prs.json").githost == "fake-file"
    with pytest.raises(ValidationError):
        Config(**base, githost="fake-file")


def test_unknown_keys_are_rejected(tmp_path):
    import pytest
    from pydantic import ValidationError

    f = tmp_path / "c.toml"
    f.write_text('db_path = "/a"\nsocket_path = "/s"\nclone_root = "/c"\nmirror_root = "/m"\nclone_rot = "x"\n')
    with pytest.raises(ValidationError, match="clone_rot"):
        Config.load(f)


def test_run_as_gets_a_hint(tmp_path):
    import pytest

    f = tmp_path / "c.toml"
    f.write_text('run_as = ["x"]\n')
    with pytest.raises(ValueError, match="run_as больше не поддерживается.*db_path, socket_path, clone_root, mirror_root"):
        Config.load(f)


def test_locations_default_to_the_xdg_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    for var in ("XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(var, raising=False)
    f = tmp_path / "c.toml"
    f.write_text('mirror_root = "/m"\n')
    c, state = Config.load(f), tmp_path / ".local/state/agent-orchestrator"
    assert (c.db_path, c.clone_root, c.mirror_root) == (state / "state.db", state / "clones", Path("/m"))
    assert c.socket_path == tmp_path / "run/agent-orchestrator/api.sock"


def test_tokens_come_from_the_environment(monkeypatch):
    c = Config(db_path="/a", socket_path="/s", clone_root="/c", mirror_root="/m")
    names = ("AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
    for value, want in (("", None), ("x", "x")):
        for name in names:
            monkeypatch.setenv(name, value)
        assert (c.github_token(), c.telegram_token(), c.claude_token()) == (want,) * 3
