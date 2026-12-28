from __future__ import annotations

from typing import Protocol


class Notifier(Protocol):
    async def send(self, text: str) -> None:
        """Deliver a message; raises on failure."""
        ...
