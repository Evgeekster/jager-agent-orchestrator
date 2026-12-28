"""The real sandbox for the e2e service. FAKE_CLAUDE_* and the call counter live outside it, so the scenario of
every fake `claude` run is chosen here and passed in explicitly. Test code only."""
from __future__ import annotations

import dataclasses
import os
from pathlib import Path

from agent_orchestrator.sandbox.base import SandboxSpec
from agent_orchestrator.sandbox.runner import BwrapProcess, BwrapSandbox
from tests.fakes.fake_claude import pick_sequence

FAKES = Path(__file__).parent


class ScriptedSandbox(BwrapSandbox):
    async def start(self, spec: SandboxSpec, **kw) -> BwrapProcess:
        if Path(spec.argv[0]).name == "fake_claude.py":
            scenario = os.environ.get("FAKE_CLAUDE_SCENARIO", "ok")
            if scenario == "sequence":
                state = Path(os.environ["FAKE_CLAUDE_STATE_DIR"])
                state.mkdir(parents=True, exist_ok=True)
                scenario = pick_sequence(state)
            env = {"FAKE_CLAUDE_SCENARIO": scenario, "FAKE_CLAUDE_SLEEP": os.environ.get("FAKE_CLAUDE_SLEEP", "30"),
                   "FAKE_CLAUDE_CONTENT": os.environ.get("FAKE_CLAUDE_CONTENT", "")}
            spec = dataclasses.replace(
                spec, env={**spec.env, **env}, ro_paths=[*spec.ro_paths, FAKES / "samples"]
            )
        return await super().start(spec, **kw)
