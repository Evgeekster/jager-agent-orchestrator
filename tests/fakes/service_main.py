"""`python -m tests.fakes.service_main serve --config ...`: the real service entry point, stub SECURITY step."""
import sys

from agent_orchestrator.service import __main__ as entry
from tests.fakes.security import StubbedSecurityService

if __name__ == "__main__":
    entry.Service = StubbedSecurityService
    sys.exit(entry.main())
