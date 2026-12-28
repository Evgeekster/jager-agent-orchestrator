"""Stores the agent's actions of one attempt in batches, off the event loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from agent_orchestrator.db import Database
from agent_orchestrator.history import service_note
from agent_orchestrator.models import AttemptEventIn

log = logging.getLogger(__name__)

FLUSH_INTERVAL_S = 0.25  # what a killed service can lose
BATCH_MAX_CHARS = 4 * 1024 * 1024  # then the agent's output waits for the database
BATCH_MAX_EVENTS = 500


class EventRecorder:
    """`add` keeps an action in memory; one writer task stores what has gathered every `interval` seconds.
    A failure to store never fails the step: a note among the actions says that some are missing."""

    def __init__(self, db: Database, attempt_id: int, interval: float = FLUSH_INTERVAL_S) -> None:
        self._db = db
        self._attempt_id = attempt_id
        self._interval = interval
        self._pending: list[AttemptEventIn] = []
        self._chars = 0
        self._hurry = asyncio.Event()  # full or closing: do not wait for the interval
        self._closing = False
        self._room = asyncio.Event()
        self._room.set()
        self._writer: asyncio.Task[None] | None = None

    async def add(self, event: AttemptEventIn) -> None:
        self._pending.append(event)
        self._chars += len(event.payload)
        if self._writer is None:
            self._writer = asyncio.create_task(self._write(), name=f"events-{self._attempt_id}")
        if self._chars >= BATCH_MAX_CHARS or len(self._pending) >= BATCH_MAX_EVENTS:
            self._room.clear()
            self._hurry.set()
            await self._room.wait()

    async def _write(self) -> None:
        lost = 0
        while not self._closing or self._pending or lost:
            if not self._closing:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._hurry.wait(), self._interval)
            batch, self._pending, self._chars = self._pending, [], 0
            self._room.set()
            if not self._closing:
                self._hurry.clear()
                if not batch:
                    continue
            note = [service_note(f"не записано действий: {lost}, сбой базы данных")] if lost else []
            try:
                await asyncio.to_thread(self._db.append_events, self._attempt_id, [*note, *batch])
                lost = 0
            except Exception:
                log.exception("could not store %d actions of attempt %s", len(batch), self._attempt_id)
                if not batch:
                    return  # closing, and not even the note can be stored
                lost += len(batch)

    async def close(self) -> bool:
        """Store the rest. Not interrupted by a cancellation; returns whether there was one, for the caller to raise."""
        self._closing = True
        self._hurry.set()
        cancelled = False
        while self._writer is not None and not self._writer.done():
            try:
                await asyncio.wait({self._writer})
            except asyncio.CancelledError:
                cancelled = True
        return cancelled
