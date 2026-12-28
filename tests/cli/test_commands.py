"""How command modules plug into `ao`."""
import argparse

import pytest

from agent_orchestrator.api import protocol as p
from agent_orchestrator.cli import app_cmd, common, history_cmds, main as cli, service_cmds


def run(*argv):
    with pytest.raises(SystemExit) as e:
        cli.main(list(argv))
    return e.value.code


@pytest.mark.parametrize("module", [service_cmds, history_cmds, app_cmd])
def test_registered_commands_get_their_handler_called(module, monkeypatch, capsys):
    seen = []

    def handler(args: argparse.Namespace) -> int:
        seen.append((args.command, args.socket))
        return 5

    monkeypatch.setattr(module, "register", lambda sub: sub.add_parser("probe").set_defaults(handler=handler))
    assert run("--socket", "/no/such.sock", "probe") == 5  # no connection was attempted
    assert seen == [("probe", "/no/such.sock")]


@pytest.mark.parametrize("error,text", [
    (common.CliError("плохо"), "ошибка: плохо"), (p.ApiError(p.NOT_FOUND, "нет"), "ошибка: нет (not_found)"),
])
def test_handler_errors_are_reported_like_any_other(monkeypatch, capsys, error, text):
    def handler(args):
        raise error

    monkeypatch.setattr(service_cmds, "register", lambda sub: sub.add_parser("probe").set_defaults(handler=handler))
    assert run("probe") == 1 and text in capsys.readouterr().err


async def test_call_service_connects_for_a_handler(server, sock, monkeypatch, capsys):
    import asyncio

    def handler(args):
        async def body(client):
            common.emit(args, r := await client.call(p.PROJECT_LIST), f"{len(r['projects'])} project")
            return 0

        return common.call_service(args, body)

    monkeypatch.setattr(history_cmds, "register", lambda sub: sub.add_parser("probe").set_defaults(handler=handler))
    assert await asyncio.to_thread(run, "--socket", str(sock), "probe") == 0
    assert capsys.readouterr().out == "1 project\n"
    assert await asyncio.to_thread(run, "--socket", str(sock) + ".none", "probe") == 1
    assert "служба недоступна" in capsys.readouterr().err
