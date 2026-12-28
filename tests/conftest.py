import subprocess
from pathlib import Path

import pytest

from agent_orchestrator.models import Config
from tests.fakes.direct_sandbox import DirectSandbox

FAKE_CLAUDE = Path(__file__).parent / "fakes" / "fake_claude.py"


@pytest.fixture(autouse=True)
def _private_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path_factory) -> None:
    """No test may reach the author's configuration, state, service or tokens."""
    root = tmp_path_factory.mktemp("xdg")
    for name in ("CONFIG_HOME", "STATE_HOME", "DATA_HOME", "RUNTIME_DIR"):
        monkeypatch.setenv(f"XDG_{name}", str(root / name.lower()))
    for name in ("AO_SOCKET", "AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "state.db",
        socket_path=tmp_path / "api.sock",
        clone_root=tmp_path / "clones",
        mirror_root=tmp_path / "mirrors",
        claude_bin=str(FAKE_CLAUDE.resolve()),
    )


@pytest.fixture
def sandbox() -> DirectSandbox:
    """No isolation: for tests of everything but the sandbox itself."""
    return DirectSandbox()


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=cwd, check=True, capture_output=True,
    )


@pytest.fixture
def git_remote(tmp_path: Path) -> Path:
    """Bare repo whose `main` has README.md and a Makefile with a passing `test` target."""
    bare = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    bare.mkdir()
    seed.mkdir()
    _git(bare, "init", "--bare", "-b", "main")
    _git(seed, "init", "-b", "main")
    (seed / "README.md").write_text("# test repo\n")
    (seed / "Makefile").write_text("test:\n\t@true\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", str(bare), "main")
    return bare


@pytest.fixture
def fake_claude_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Returns set(scenario, **extra_env) -> state dir; configures the fake claude via env."""

    def set_scenario(scenario: str = "ok", **extra: str) -> Path:
        state = tmp_path / "fake_claude_state"
        state.mkdir(exist_ok=True)
        monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", scenario)
        monkeypatch.setenv("FAKE_CLAUDE_STATE_DIR", str(state))
        for k, v in extra.items():
            monkeypatch.setenv(k, v)
        return state

    return set_scenario
