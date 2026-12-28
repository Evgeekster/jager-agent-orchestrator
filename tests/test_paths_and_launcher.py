import dataclasses
from pathlib import Path

import pytest

from agent_orchestrator.launcher import LaunchError, ensure_running
from agent_orchestrator.paths import Paths


def test_default_locations():
    got = Paths.from_env({"HOME": "/home/u", "XDG_RUNTIME_DIR": "/run/user/1000"})
    config, state = Path("/home/u/.config/agent-orchestrator"), Path("/home/u/.local/state/agent-orchestrator")
    assert got == Paths(
        config_file=config / "config.toml", env_file=config / "env", state_dir=state, db=state / "state.db",
        mirrors=state / "mirrors", clones=state / "clones", log_file=state / "service.log",
        lock_file=state / "service.lock", socket=Path("/run/user/1000/agent-orchestrator/api.sock"),
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        got.db = Path("/x")


def test_xdg_variables_win_and_relative_ones_are_ignored():
    got = Paths.from_env({"HOME": "/home/u", "XDG_CONFIG_HOME": "/c", "XDG_STATE_HOME": "/s", "XDG_RUNTIME_DIR": "/r"})
    assert got.env_file == Path("/c/agent-orchestrator/env") and got.db == Path("/s/agent-orchestrator/state.db")
    assert got.socket == Path("/r/agent-orchestrator/api.sock")
    got = Paths.from_env({"HOME": "/home/u", "XDG_CONFIG_HOME": "rel", "XDG_STATE_HOME": "", "XDG_RUNTIME_DIR": "rel"})
    assert got.config_file == Path("/home/u/.config/agent-orchestrator/config.toml")
    assert got.state_dir == Path("/home/u/.local/state/agent-orchestrator")


def test_without_a_runtime_dir_the_socket_is_private_in_the_state_dir():
    got = Paths.from_env({"HOME": "/home/u"})
    assert got.socket == got.state_dir / "run" / "api.sock"


def test_home_is_required():
    with pytest.raises(RuntimeError, match="HOME"):
        Paths.from_env({"XDG_RUNTIME_DIR": "/r"})


def test_from_env_reads_the_process_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert Paths.from_env().state_dir == tmp_path / "agent-orchestrator"


async def test_launcher_contract(tmp_path):
    err = LaunchError("не запустился", log_tail="last line")
    assert isinstance(err, RuntimeError) and str(err) == "не запустился" and err.log_tail == "last line"
    with pytest.raises(NotImplementedError):
        await ensure_running(Paths.from_env({"HOME": str(tmp_path)}))
