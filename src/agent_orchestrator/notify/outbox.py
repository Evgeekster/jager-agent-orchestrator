from __future__ import annotations

import logging
from collections.abc import Callable

from ..db import Database
from ..models import OutboxMessage
from .base import Notifier

log = logging.getLogger(__name__)
BATCH = 50


class OutboxDispatcher:
    def __init__(self, db: Database, notifier_for: Callable[[OutboxMessage], Notifier | None]) -> None:
        self._db = db
        self._notifier_for = notifier_for

    async def run_once(self) -> int:
        sent = 0
        for msg in self._db.pending_outbox(BATCH):
            try:
                notifier = self._notifier_for(msg)
                if notifier is None:
                    continue
                await notifier.send(msg.text)
                self._db.mark_sent(msg.id)  # type: ignore[arg-type]
            except Exception as e:  # noqa: BLE001 - delivery must never crash the loop
                log.warning("outbox message %s not delivered: %s", msg.id, type(e).__name__)
                continue
            sent += 1
        return sent
