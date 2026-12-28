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
        after = 0
        while batch := self._db.pending_outbox(BATCH, after):
            sent += await self._send_batch(batch)
            after = batch[-1].id  # type: ignore[assignment]
        return sent

    async def _send_batch(self, batch: list[OutboxMessage]) -> int:
        sent = 0
        for msg in batch:
            try:
                notifier = self._notifier_for(msg)
                if notifier is None:  # no channel or token: retire it instead of rescanning it forever
                    self._db.mark_sent(msg.id)  # type: ignore[arg-type]
                    log.info("outbox message %s skipped: no channel or token to deliver it", msg.id)
                    continue
                await notifier.send(msg.text)
                self._db.mark_sent(msg.id)  # type: ignore[arg-type]
            except Exception as e:  # noqa: BLE001 - delivery must never crash the loop
                log.warning("outbox message %s not delivered: %s", msg.id, type(e).__name__)
                continue
            sent += 1
        return sent
