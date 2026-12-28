"""Unix-socket JSON-lines API server: dispatches requests to the service facade, streams bus events."""

from __future__ import annotations

import asyncio
import logging
import os
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from agent_orchestrator import package_version
from agent_orchestrator.api import protocol as p
from agent_orchestrator.engine.events import EventBus, SubscriberOverflow, Subscription
from agent_orchestrator.models import Agent, Check, HistoryKind, Project, TaskState

log = logging.getLogger(__name__)

SOCKET_MODE = 0o600
FLUSH_TIMEOUT_S = 1.0  # a client that does not read cannot delay the shutdown longer
OVERFLOW_POLL_S = 0.05  # how often a connection stuck in a blocked write checks for overflow


class _NoParams(BaseModel):
    pass


class _ProjectId(BaseModel):
    project_id: int


class _TaskId(BaseModel):
    task_id: int


class _SaveProject(BaseModel):
    project: Project
    checks: list[Check] = Field(default_factory=list)


class _SaveAgent(BaseModel):
    agent: Agent


class _ListTasks(BaseModel):
    project_id: int | None = None
    state: TaskState | None = None


class _AddTask(BaseModel):
    project_id: int
    title: str
    description: str
    acceptance_criteria: list[str]


class _ReadLog(BaseModel):
    attempt_id: int
    from_seq: int = Field(default=0, ge=0)
    limit: int = Field(default=p.LOG_READ_DEFAULT_LIMIT, ge=1, le=p.LOG_READ_MAX_LIMIT)


class _AttemptId(BaseModel):
    attempt_id: int


class _ReadEvents(BaseModel):
    attempt_id: int
    from_seq: int = Field(default=0, ge=0)
    limit: int = Field(default=p.EVENTS_READ_DEFAULT_LIMIT, ge=1, le=p.EVENTS_READ_MAX_LIMIT)
    file: str | None = None


class _Sha(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{7,64}$")


class _ListHistory(BaseModel):
    project_id: int | None = None
    task_id: int | None = None
    agent: str | None = None
    kind: HistoryKind | None = None
    security: bool | None = None
    cursor: str | None = None
    limit: int = Field(default=p.HISTORY_DEFAULT_LIMIT, ge=1, le=p.HISTORY_MAX_LIMIT)


class _FindingId(BaseModel):
    finding_id: int


class _StopService(BaseModel):
    force: bool = False


SUBSCRIBABLE = (p.TASK_CHANGED, p.ATTEMPT_CHANGED, p.LOG, p.SERVICE_STOPPING)


class _Subscribe(BaseModel):
    events: list[Literal["task_changed", "attempt_changed", "log", "service_stopping"]] | None = None  # None: all of them


def _dump(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, list):
        return [_dump(o) for o in obj]
    return obj


class ApiServer:
    def __init__(
        self,
        socket_path: Path,
        facade: p.ServiceFacade,
        bus: EventBus,
        service_version: str | None = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.facade = facade
        self.bus = bus
        self.service_version = package_version() if service_version is None else service_version  # as of our start
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._subs: dict[asyncio.StreamWriter, Subscription] = {}
        self._closing = False
        self._stopping = False
        self._handlers: dict[str, tuple[type[BaseModel], Callable[[Any], Awaitable[Any]]]] = {
            p.PROJECT_LIST: (_NoParams, self._project_list),
            p.PROJECT_SAVE: (_SaveProject, self._project_save),
            p.PROJECT_ARCHIVE: (_ProjectId, self._project_archive),
            p.CHECK_LIST: (_ProjectId, self._check_list),
            p.AGENT_LIST: (_ProjectId, self._agent_list),
            p.AGENT_SAVE: (_SaveAgent, self._agent_save),
            p.TASK_LIST: (_ListTasks, self._task_list),
            p.TASK_GET: (_TaskId, self._task_get),
            p.TASK_ADD: (_AddTask, self._task_add),
            p.TASK_STOP: (_TaskId, self._task_stop),
            p.TASK_RESUME: (_TaskId, self._task_resume),
            p.TASK_RETRY: (_TaskId, self._task_retry),
            p.TASK_ERRORS: (_TaskId, self._task_errors),
            p.LOG_READ: (_ReadLog, self._log_read),
            p.ATTEMPT_GET: (_AttemptId, self._attempt_get),
            p.ATTEMPT_EVENTS: (_ReadEvents, self._attempt_events),
            p.COMMIT_LIST: (_TaskId, self._commit_list),
            p.COMMIT_GET: (_Sha, self._commit_get),
            p.HISTORY_LIST: (_ListHistory, self._history_list),
            p.ERROR_CONTEXT: (_FindingId, self._error_context),
            p.SERVICE_STATUS: (_NoParams, self._service_status),
            p.SERVICE_STOP: (_StopService, self._service_stop),
        }

    async def start(self) -> None:
        self._closing = self._stopping = False
        await self._remove_stale_socket()
        old_umask = os.umask(0o177)  # the socket is never even briefly wider than 0o600
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_connection, path=str(self.socket_path), limit=p.MAX_REQUEST_BYTES
            )
        finally:
            os.umask(old_umask)
        os.chmod(self.socket_path, SOCKET_MODE)

    async def announce_stop(self) -> None:
        """Tell every subscriber that the service goes down on purpose, and give the words time to leave."""
        self._stopping = True  # whoever subscribes from now on hears it at once
        self.bus.publish(p.SERVICE_STOPPING, {})
        deadline = asyncio.get_running_loop().time() + FLUSH_TIMEOUT_S
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
            if all(sub.empty and w.transport.get_write_buffer_size() == 0 for w, sub in list(self._subs.items())):
                return

    async def stop(self) -> None:
        self._closing = True  # a connection accepted but not handled yet is not in _writers: its handler must quit
        if self._server is not None:
            self._server.close()
        for w in list(self._writers):
            w.transport.abort()
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None
        self.socket_path.unlink(missing_ok=True)

    async def _remove_stale_socket(self) -> None:
        try:
            mode = self.socket_path.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(mode):
            raise RuntimeError(f"{self.socket_path} exists and is not a socket")
        try:
            _, w = await asyncio.open_unix_connection(str(self.socket_path))
        except (ConnectionRefusedError, FileNotFoundError):
            self.socket_path.unlink(missing_ok=True)  # nobody listens: stale
            return
        w.close()
        await w.wait_closed()
        raise RuntimeError(f"сервис уже запущен (сокет {self.socket_path} занят)")

    # --- connection handling -------------------------------------------------

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing:
            writer.transport.abort()
            return
        self._writers.add(writer)
        sub = None
        pump: asyncio.Task[None] | None = None
        wanted: set[str] = set()  # this connection's event filter; a later subscribe replaces it
        try:
            writer.write(p.encode(p.hello_event(self.service_version)))
            while True:
                try:
                    line = await reader.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    writer.write(p.encode(p.Response(
                        id=None, error=p.ErrorBody(code=p.BAD_REQUEST, message="line too long"))))
                    await writer.drain()
                    break  # cannot resync after an oversized line
                if not line:
                    break
                if not line.strip():
                    continue
                request, response = await self._dispatch(line)
                wants_events = request is not None and request.method == p.SUBSCRIBE and response.error is None
                if wants_events:
                    wanted.clear()
                    wanted.update(response.result["subscribed"])
                if wants_events and pump is None:
                    sub = self._subs[writer] = self.bus.subscribe()
                    pump = asyncio.create_task(self._pump(sub, writer, wanted))
                writer.write(self._encode_reply(response))
                if wants_events and self._stopping and p.SERVICE_STOPPING in wanted:
                    writer.write(p.encode(p.Event(event=p.SERVICE_STOPPING)))
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        except Exception:
            log.exception("connection handler failed")
        finally:
            if pump is not None:
                pump.cancel()
            if sub is not None:
                self.bus.unsubscribe(sub)
                self._subs.pop(writer, None)
            self._writers.discard(writer)
            writer.transport.abort()

    @staticmethod
    def _encode_reply(response: p.Response) -> bytes:
        """A line the client could not read would cost it the connection: answer with an error instead."""
        data = p.encode(response)
        if len(data) <= p.MAX_REPLY_BYTES:
            return data
        log.error("reply of %d bytes is over the limit", len(data))
        return p.encode(p.Response(id=response.id, error=p.ErrorBody(code=p.INTERNAL, message="ответ слишком большой")))

    async def _pump(self, sub: Any, writer: asyncio.StreamWriter, wanted: set[str]) -> None:
        """Forward bus events; drop the connection as soon as the subscription overflows."""

        async def forward() -> None:
            while True:
                try:
                    name, data = await sub.get()
                except SubscriberOverflow:
                    log.warning("api client too slow, disconnecting")
                    return
                if name not in wanted:
                    continue
                payload = data.model_dump(mode="json") if isinstance(data, BaseModel) else dict(data)
                writer.write(p.encode(p.Event(event=name, data=payload)))
                await writer.drain()

        async def watch() -> None:  # a blocked drain() would otherwise never notice the overflow
            while not sub.overflowed:
                await asyncio.sleep(OVERFLOW_POLL_S)
            log.warning("api client too slow, disconnecting")

        tasks = [asyncio.create_task(forward()), asyncio.create_task(watch())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            raise
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        writer.transport.abort()

    async def _dispatch(self, line: bytes) -> tuple[p.Request | None, p.Response]:
        try:
            msg = p.decode(line)
        except p.ProtocolError as exc:
            return None, p.Response(id=None, error=p.ErrorBody(code=p.BAD_REQUEST, message=str(exc)[:500]))
        if not isinstance(msg, p.Request):
            return None, p.Response(id=None, error=p.ErrorBody(code=p.BAD_REQUEST, message="expected a request"))
        return msg, await self._respond(msg)

    async def _respond(self, msg: p.Request) -> p.Response:
        try:
            if msg.method == p.SUBSCRIBE:
                try:
                    events = _Subscribe.model_validate(msg.params).events
                except ValidationError as exc:
                    raise p.ApiError(p.VALIDATION_ERROR, _validation_message(exc)) from exc
                subscribed = sorted(set(SUBSCRIBABLE if events is None else events))
                return p.Response(id=msg.id, result={"subscribed": subscribed})
            entry = self._handlers.get(msg.method)
            if entry is None:
                raise p.ApiError(p.UNKNOWN_METHOD, f"unknown method {msg.method!r}")
            model, handler = entry
            try:
                params = model.model_validate(msg.params)
            except ValidationError as exc:
                raise p.ApiError(p.VALIDATION_ERROR, _validation_message(exc)) from exc
            return p.Response(id=msg.id, result=_dump(await handler(params)))
        except p.ApiError as exc:
            return p.Response(id=msg.id, error=p.ErrorBody(code=exc.code, message=exc.message))
        except ValidationError as exc:  # raised by the facade while building a model
            return p.Response(
                id=msg.id, error=p.ErrorBody(code=p.VALIDATION_ERROR, message=_validation_message(exc)))
        except Exception:
            log.exception("internal error in %s", msg.method)
            return p.Response(id=msg.id, error=p.ErrorBody(code=p.INTERNAL, message="internal error"))

    # --- method handlers -----------------------------------------------------

    async def _project_list(self, _: _NoParams) -> Any:
        return {"projects": await self.facade.list_projects()}

    async def _project_save(self, a: _SaveProject) -> Any:
        return {"project": await self.facade.save_project(a.project, a.checks)}

    async def _project_archive(self, a: _ProjectId) -> Any:
        await self.facade.archive_project(a.project_id)
        return {}

    async def _agent_list(self, a: _ProjectId) -> Any:
        return {"agents": await self.facade.list_agents(a.project_id)}

    async def _check_list(self, a: _ProjectId) -> Any:
        return {"checks": await self.facade.list_checks(a.project_id)}

    async def _agent_save(self, a: _SaveAgent) -> Any:
        return {"agent": await self.facade.save_agent(a.agent)}

    async def _task_list(self, a: _ListTasks) -> Any:
        return {"tasks": await self.facade.list_tasks(a.project_id, a.state)}

    async def _task_get(self, a: _TaskId) -> Any:
        return await self.facade.get_task(a.task_id)

    async def _task_add(self, a: _AddTask) -> Any:
        task = await self.facade.add_task(a.project_id, a.title, a.description, a.acceptance_criteria)
        return {"task": task}

    async def _task_stop(self, a: _TaskId) -> Any:
        return {"task": await self.facade.stop_task(a.task_id)}

    async def _task_resume(self, a: _TaskId) -> Any:
        return {"task": await self.facade.resume_task(a.task_id)}

    async def _task_retry(self, a: _TaskId) -> Any:
        return {"task": await self.facade.retry_task(a.task_id)}

    async def _task_errors(self, a: _TaskId) -> Any:
        errors = await self.facade.task_errors(a.task_id)
        return {"errors": errors, "omitted": getattr(errors, "omitted", 0)}

    async def _log_read(self, a: _ReadLog) -> Any:
        return await self.facade.read_log(a.attempt_id, a.from_seq, a.limit)

    async def _attempt_get(self, a: _AttemptId) -> Any:
        return await self.facade.get_attempt(a.attempt_id)

    async def _attempt_events(self, a: _ReadEvents) -> Any:
        return await self.facade.read_events(a.attempt_id, a.from_seq, a.limit, a.file)

    async def _commit_list(self, a: _TaskId) -> Any:
        return {"commits": await self.facade.list_commits(a.task_id)}

    async def _commit_get(self, a: _Sha) -> Any:
        return await self.facade.get_commit(a.sha)

    async def _history_list(self, a: _ListHistory) -> Any:
        return await self.facade.list_history(
            project_id=a.project_id, task_id=a.task_id, agent=a.agent, kind=a.kind, security=a.security,
            cursor=a.cursor, limit=a.limit,
        )

    async def _error_context(self, a: _FindingId) -> Any:
        return await self.facade.error_context(a.finding_id)

    async def _service_status(self, _: _NoParams) -> Any:
        return await self.facade.service_status()

    async def _service_stop(self, a: _StopService) -> Any:
        await self.facade.stop_service(a.force)
        return {}


def _validation_message(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:5]:
        loc = ".".join(str(x) for x in err["loc"]) or "params"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)
