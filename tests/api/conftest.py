import pytest

from agent_orchestrator.api.server import ApiServer
from agent_orchestrator.engine.events import EventBus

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
    srv = ApiServer(sock, facade, bus, client_queue_max=5)
    await srv.start()
    yield srv
    await srv.stop()
