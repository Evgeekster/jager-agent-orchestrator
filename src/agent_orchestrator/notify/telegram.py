from __future__ import annotations

import httpx


class TelegramError(RuntimeError):
    """Delivery failure; the message never contains the bot token."""


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, client: httpx.AsyncClient) -> None:
        self._token = token
        self._chat_id = chat_id
        self._client = client

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "***")

    async def send(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        failure = None
        try:
            resp = await self._client.post(url, json={"chat_id": self._chat_id, "text": text})
        except httpx.HTTPError as e:
            failure = type(e).__name__
        if failure:  # raised outside `except` so the original (URL-bearing) error is not chained
            raise TelegramError(f"telegram request failed: {failure}")
        if resp.status_code >= 400:
            raise TelegramError(f"telegram sendMessage failed: HTTP {resp.status_code}")
        try:
            ok = resp.json().get("ok", False)
        except ValueError:
            ok = False
        if not ok:
            raise TelegramError("telegram sendMessage rejected the message")
