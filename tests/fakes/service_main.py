"""`python -m tests.fakes.service_main serve --config ...`: the real service entry point and the real sandbox;
only `claude` and the git host are fake."""
import sys

from agent_orchestrator.service import __main__ as entry
from agent_orchestrator.service.service import Service
from tests.fakes.scripted_sandbox import ScriptedSandbox

if __name__ == "__main__":
    entry.Service = lambda config, **kw: Service(config, sandbox=ScriptedSandbox(), **kw)
    sys.exit(entry.main())
