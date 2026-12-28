"""In-process event fan-out with bounded per-subscriber queues."""

from __future__ import annotations

import asyncio
from typing import Any

DEFAULT_QUEUE_SIZE = 1000


class SubscriberOverflow(Exception):
    """Raised by Subscription.get() once the subscriber fell behind and was dropped."""


_OVERFLOW = object()


class Subscription:
    def __init__(self, maxsize: int) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=maxsize)
        self.overflowed = False

    async def get(self) -> tuple[str, Any]:
        item = await self._queue.get()
        if item is _OVERFLOW:
            raise SubscriberOverflow
        return item

    @property
    def empty(self) -> bool:
        return self._queue.empty()

    def _offer(self, item: tuple[str, Any]) -> bool:
        try:
            self._queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            self.overflowed = True
            while not self._queue.empty():  # drop the backlog; the consumer must resync anyway
                self._queue.get_nowait()
            self._queue.put_nowait(_OVERFLOW)
            return False


class EventBus:
    def __init__(self, queue_size: int = DEFAULT_QUEUE_SIZE) -> None:
        self._queue_size = queue_size
        self._subs: list[Subscription] = []

    def subscribe(self) -> Subscription:
        sub = Subscription(self._queue_size)
        self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        if sub in self._subs:
            self._subs.remove(sub)

    def publish(self, event: str, data: Any) -> None:
        """Non-blocking. A subscriber with a full queue is marked overflowed and dropped."""
        for sub in list(self._subs):
            if not sub._offer((event, data)):
                self._subs.remove(sub)
