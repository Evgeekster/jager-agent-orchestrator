import json

import httpx
import pytest

from agent_orchestrator.notify.telegram import TelegramNotifier

TOKEN = "123456:SECRET-token"


async def test_sends_message():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await TelegramNotifier(TOKEN, "42", c).send("привет")
    assert seen["url"] == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert seen["body"] == {"chat_id": "42", "text": "привет"}


@pytest.mark.parametrize("kind", ["status", "transport", "not_ok"])
async def test_errors_do_not_leak_token(kind):
    def handler(request: httpx.Request) -> httpx.Response:
        if kind == "transport":
            raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)
        if kind == "not_ok":
            return httpx.Response(200, json={"ok": False, "description": f"bad {TOKEN}"})
        return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(Exception) as ei:
            await TelegramNotifier(TOKEN, "42", c).send("x")
    err = ei.value
    seen = [err]
    while seen[-1].__cause__ or seen[-1].__context__:
        seen.append(seen[-1].__cause__ or seen[-1].__context__)
    for e in seen:
        assert "SECRET" not in str(e) and "SECRET" not in repr(e)
