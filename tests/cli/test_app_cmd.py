"""`ao app`: which socket it uses and what it says when there is no window to open."""
import argparse
from pathlib import Path

import pytest

from agent_orchestrator.cli import app_cmd
from agent_orchestrator.cli.common import CliError
from agent_orchestrator.cli.main import default_socket


def test_default_socket_lets_the_app_start_the_service(monkeypatch):
    monkeypatch.delenv("AO_SOCKET", raising=False)
    assert app_cmd.explicit_socket(default_socket()) is None
    assert app_cmd.explicit_socket("/x.sock") == Path("/x.sock")


def test_ao_socket_disables_starting_the_service(monkeypatch):
    monkeypatch.setenv("AO_SOCKET", "/y.sock")
    assert app_cmd.explicit_socket(default_socket()) == Path("/y.sock")


def test_no_graphical_session(monkeypatch):
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(app_cmd.sys, "platform", "linux")
    with pytest.raises(CliError, match="графического сеанса"):
        app_cmd.open_app(argparse.Namespace(socket="/x.sock"))
