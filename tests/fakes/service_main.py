"""`python -m tests.fakes.service_main serve --config ...`: the real service entry point and the real sandbox.
The SECURITY step is a stub unless E2E_REAL_SECURITY is set."""
import os
import sys

from agent_orchestrator.service import __main__ as entry
from agent_orchestrator.service.service import Service
from tests.fakes.scripted_sandbox import ScriptedSandbox
from tests.fakes.security import StubbedSecurityService

if __name__ == "__main__":
    base = Service if os.environ.get("E2E_REAL_SECURITY") else StubbedSecurityService
    entry.Service = lambda config, **kw: base(config, sandbox=ScriptedSandbox(), **kw)
    sys.exit(entry.main())
