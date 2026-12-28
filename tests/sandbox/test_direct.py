import asyncio
import sys

import pytest

from agent_orchestrator.sandbox.base import Profile, SandboxError, SandboxSpec
from tests.fakes.direct_sandbox import DirectSandbox
from tests.fakes.procs import assert_gone

PIPE = asyncio.subprocess.PIPE
IO = dict(stdin=asyncio.subprocess.DEVNULL, stdout=PIPE, stderr=PIPE, limit=2**16)
STUBBORN = ("import signal, subprocess, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
            "p = subprocess.Popen([sys.executable, '-c', 'import signal, time;"
            " signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)']);"
            "time.sleep(0.3); print(p.pid, flush=True); time.sleep(120)")


def spec(tmp_path, *argv, **kw):
    return SandboxSpec(profile=Profile.dev, clone=tmp_path, argv=list(argv), **kw)


def test_spec_defaults_and_secret_free_repr(tmp_path):
    s = spec(tmp_path, "true", env={"CLAUDE_CODE_OAUTH_TOKEN": "secret-value"})
    assert (s.ro_paths, s.ro_binds, s.rw_binds) == ([], [], [])
    assert "secret-value" not in repr(s)
    assert {p.value for p in Profile} == {"dev", "review", "checks", "git"}


async def test_runs_argv_in_the_clone_with_the_spec_env(tmp_path, monkeypatch):
    for name in ("AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "host-secret")
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "from-host")
    p = await DirectSandbox().start(spec(tmp_path, "/bin/sh", "-c", "pwd; env; exit 3", env={"X": "1"}), **IO)
    out, _ = await p.proc.communicate()
    lines = out.decode().splitlines()
    assert lines[0] == str(tmp_path) and "X=1" in lines and "FAKE_CLAUDE_SCENARIO=from-host" in lines
    assert "host-secret" not in out.decode()
    assert p.proc.returncode == 3
    await p.close()


async def test_start_failure_is_a_sandbox_error(tmp_path):
    with pytest.raises(SandboxError):
        await DirectSandbox().start(spec(tmp_path, "/no/such/program"), **IO)


@pytest.mark.parametrize("how", ["terminate", "close"])
async def test_nothing_in_the_group_survives(tmp_path, how):
    p = await DirectSandbox().start(spec(tmp_path, sys.executable, "-c", STUBBORN), **IO)
    child = int(await asyncio.wait_for(p.proc.stdout.readline(), 10))
    if how == "terminate":
        assert await p.terminate(0.1) == []
    await p.close()
    await p.close()  # idempotent
    assert p.proc.returncode is not None
    await asyncio.to_thread(assert_gone, child, "time.sleep(120)")
