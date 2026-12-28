import pytest

from agent_orchestrator.api.server import ApiServer
from agent_orchestrator.engine.events import EventBus
from agent_orchestrator.service.service import Service

from .fakes import FakeFacade


@pytest.fixture
def sock(tmp_path_factory):
    return tmp_path_factory.mktemp("s") / "api.sock"  # short: AF_UNIX paths are limited to ~108 bytes


@pytest.fixture
def facade():
    return FakeFacade()


@pytest.fixture
def bus():
    return EventBus(queue_size=5)


@pytest.fixture
async def server(sock, facade, bus):
    srv = ApiServer(sock, facade, bus)
    await srv.start()
    yield srv
    await srv.stop()


@pytest.fixture
def svc(config):
    s = Service(config)
    s.db.migrate()
    yield s
    s.db.close()
