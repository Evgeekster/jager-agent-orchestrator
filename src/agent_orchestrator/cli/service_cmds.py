"""`ao setup`, `ao doctor`, `ao service status|stop`."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_orchestrator.api import protocol as p
from agent_orchestrator.api.client import ApiClient, ConnectionLost, ProtocolMismatch
from agent_orchestrator.launcher import answers, config_problem, service_socket
from agent_orchestrator.models import Config
from agent_orchestrator.paths import Paths, socket_problem
from agent_orchestrator.runner.claude import CLAUDE_TOKEN, find_claude
from agent_orchestrator.sandbox.base import Profile, SandboxError, SandboxSpec, sandbox_failure
from agent_orchestrator.sandbox.runner import BwrapSandbox, userns_problem
from agent_orchestrator.service.env_file import TOKENS, EnvFileError, read_env_file

from .common import CliError, call_service, emit

STOP_WAIT_S = 40.0  # longer than the service allows its own shutdown
CHECK_TIMEOUT_S = 30.0
OPTIONAL_TOKENS = ("AO_TELEGRAM_TOKEN",)
# Run by bash inside the sandbox: a name is resolved and a TLS port answers. Nothing is sent.
NETWORK_PROBE = "exec 3<>/dev/tcp/api.anthropic.com/443"
CONFIG_TEMPLATE = '''\
# ~/.config/agent-orchestrator/config.toml
# Every key is optional. `ao setup` writes this file; the locations default to the XDG directories:
#   ~/.local/state/agent-orchestrator (database, mirrors, clones, log), $XDG_RUNTIME_DIR/agent-orchestrator (socket).
# db_path = "/abs/path/state.db"
# clone_root = "/abs/path/clones"
# mirror_root = "/abs/path/mirrors"
# socket_path = "/abs/path/api.sock"

claude_bin = "claude"  # looked up in PATH, then in ~/.local/bin
git_bin = "git"        # must exist inside the sandbox, i.e. under /usr

log_cap_bytes = 5242880
log_retention_days = 30
client_queue_max = 1000
poll_interval_s = 1.0
review_max_bytes = 300000  # a larger change is not reviewed: DEV has to make it smaller, or the task stops

# Tokens are NOT set here: they live in the `env` file next to this one (mode 0600).
'''
ENV_TEMPLATE = "# Токены сервиса. Файл читает только владелец (0600). После изменения: ao service stop\n" + "".join(
    f"{name}=\n" for name in TOKENS
)


# ---- setup ----


def desktop_entry(command: Path) -> str:
    quoted = str(command)
    for char in ("\\", '"', "`", "$"):
        quoted = quoted.replace(char, "\\" + char)
    quoted = quoted.replace("\\", "\\\\").replace("%", "%%")
    return (
        "[Desktop Entry]\nType=Application\nName=Agent Orchestrator\nComment=Агенты разработки\n"
        f'Exec="{quoted}" app\nTerminal=false\nCategories=Development;\n'
    )


def _create(path: Path, text: str) -> str:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return f"уже есть, не изменён: {path}"
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return f"создан: {path}"


def _own_command() -> Path:
    beside = Path(sys.executable).with_name("ao")
    return beside if beside.exists() else Path(shutil.which("ao") or beside)


def setup(args: argparse.Namespace) -> int:
    paths = Paths.from_env()
    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    applications = (data if data.is_absolute() else Path.home() / ".local/share") / "applications"
    try:
        applications.mkdir(parents=True, exist_ok=True)
        old = os.umask(0o077)
        try:
            for d in (paths.config_file.parent, paths.state_dir, paths.mirrors, paths.clones):
                d.mkdir(parents=True, exist_ok=True)
            done = [
                _create(paths.config_file, CONFIG_TEMPLATE),
                _create(paths.env_file, ENV_TEMPLATE),
                _create(applications / "agent-orchestrator.desktop", desktop_entry(_own_command())),
            ]
        finally:
            os.umask(old)
    except OSError as e:
        raise CliError(f"не удалось создать {e.filename}: {e.strerror}") from None
    try:
        read_env_file(paths.env_file)
    except EnvFileError as e:
        done.append(f"внимание: {e}")
    text = "\n".join([
        *done, "", "Дальше:", "  1. claude setup-token", f"  2. записать токены в {paths.env_file}", "  3. ao doctor",
    ])
    emit(args, {"result": done, "env_path": str(paths.env_file)}, text)
    return 0


# ---- doctor ----


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    optional: bool = False


async def _in_sandbox(clone: Path, profile: Profile, argv: list[str], tools: list[Path]) -> tuple[bool, str]:
    """(it exited with 0, its output or what went wrong)."""
    pipe = asyncio.subprocess.PIPE
    spec = SandboxSpec(profile=profile, clone=clone, argv=argv, ro_paths=tools,
                       env={"DISABLE_AUTOUPDATER": "1"} if tools else {})
    try:
        process = await BwrapSandbox().start(
            spec, stdin=asyncio.subprocess.DEVNULL, stdout=pipe, stderr=asyncio.subprocess.STDOUT, limit=2**16
        )
    except SandboxError as e:
        return False, str(e)
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            out, _ = await process.proc.communicate()
    except TimeoutError:
        return False, f"нет ответа за {CHECK_TIMEOUT_S:g} с"
    finally:
        await process.close()
    if (failure := sandbox_failure(process)) is not None:
        return False, failure
    return process.proc.returncode == 0, out.decode(errors="replace").strip()[-500:]


async def _sandbox_checks(config: Config) -> list[Check]:
    with tempfile.TemporaryDirectory(prefix="ao-doctor-") as tmp:
        clone = Path(tmp).resolve() / "clone"
        (clone / ".git").mkdir(parents=True)
        home = str(Path.home())
        works, detail = await _in_sandbox(
            clone, Profile.dev, ["/bin/sh", "-c", 'touch probe && [ ! -e "$1/.ssh" ] && [ ! -e "$1/.config" ]', "sh", home], []
        )
        checks = [Check("песочница", works, "" if works else detail or "домашняя папка видна или клон не записывается")]
        if not works and (hint := userns_problem()) is not None and hint not in checks[0].detail:
            checks[0].detail += f". {hint}"
        if not works:
            return checks  # the rest would only repeat it
        online, detail = await _in_sandbox(clone, Profile.dev, ["/bin/bash", "-c", NETWORK_PROBE], [])
        checks.append(Check("сеть из песочницы", online, "" if online else detail or "api.anthropic.com:443 недоступен"))
        ok, detail = await _in_sandbox(clone, Profile.git, [config.git_bin, "--version"], [])
        checks.append(Check("git в песочнице", ok, detail))
        claude = find_claude(config.claude_bin)
        if claude is None:
            checks.append(Check("claude в песочнице", False, f"не найден: {config.claude_bin}"))
        else:
            ok, detail = await _in_sandbox(clone, Profile.dev, [str(claude), "--version"], [claude])
            checks.append(Check("claude в песочнице", ok, detail))
        return checks


def _place_checks(config: Config) -> list[Check]:
    """Creates nothing: a directory that does not exist yet is judged by its nearest existing parent."""
    bad = []
    for path in dict.fromkeys([config.db_path.parent, config.mirror_root, config.clone_root, config.socket_path.parent]):
        there = next(p for p in (path, *path.parents) if p.exists())
        if not there.is_dir() or not os.access(there, os.W_OK | os.X_OK):
            bad.append(f"нет записи в {path}" if there == path else f"нельзя создать {path}: нет записи в {there}")
    checks = [Check("каталоги", not bad, "; ".join(bad))]
    if (problem := socket_problem(config.socket_path)) is not None:
        checks.append(Check("сокет", False, problem))
    return checks


def doctor(args: argparse.Namespace) -> int:
    """Looks and reports; creates nothing outside a temporary directory and starts no service."""
    paths = Paths.from_env()
    checks: list[Check] = []
    config = Config.with_defaults(paths)
    try:
        config = Config.load(paths.config_file, paths)
        checks.append(Check("конфиг", True, str(paths.config_file)))
    except FileNotFoundError:
        checks.append(Check("конфиг", True, "файла нет, действуют значения по умолчанию"))
    except (OSError, ValueError) as e:
        checks.append(Check("конфиг", False, f"{paths.config_file}: {config_problem(e)}"))
    checks += _place_checks(config)
    checks += asyncio.run(_sandbox_checks(config))
    try:
        values = read_env_file(paths.env_file)
        for name in TOKENS:
            present = bool(values.get(name) or os.environ.get(name))
            hint = "создайте: claude setup-token" if name == CLAUDE_TOKEN else f"впишите в {paths.env_file}"
            checks.append(Check(f"токен {name}", present, "" if present else hint, name in OPTIONAL_TOKENS))
    except EnvFileError as e:
        checks.append(Check("токены", False, str(e)))
    lines = []
    for c in checks:
        mark = "ОК " if c.ok else "---" if c.optional else "НЕТ"
        lines.append(f"{mark}  {c.name}" + (f": {c.detail}" if c.detail else "") + (" (необязательно)" if c.optional and not c.ok else ""))
    emit(args, {"checks": [asdict(c) for c in checks]}, "\n".join(lines))
    return 0 if all(c.ok or c.optional for c in checks) else 1


# ---- service status / stop ----


def ask(question: str) -> str | None:
    """None if there is nobody to answer."""
    if not sys.stdin.isatty():
        return None
    try:
        return input(question)
    except EOFError:
        return ""


def _without_start(
    args: argparse.Namespace, body: Callable[[ApiClient], Awaitable[int]], stopped_code: int
) -> int:
    """Like call_service, but a service that does not run is an answer, not something to fix."""
    if args.autostart:
        args.autostart = False
        args.socket = str(service_socket(Paths.from_env()))
    if not asyncio.run(answers(Path(args.socket))):
        emit(args, {"running": False}, "Сервис не запущен.")
        return stopped_code
    return call_service(args, body)


def status(args: argparse.Namespace) -> int:
    async def body(client: ApiClient) -> int:
        s = await client.call(p.SERVICE_STATUS)
        step = f"задача #{s['running_task_id']}, попытка {s['running_attempt_id']}" if s["running_task_id"] else "нет"
        lines = [
            f"Сервис работает: pid {s['pid']}, версия {s['version']}, с {s['started_at']}",
            f"Идёт шаг: {step}", f"Сокет: {args.socket}", f"Файл с токенами: {s['env_path']}",
        ]
        if s["missing_tokens"]:
            lines.append("Не заданы токены: " + ", ".join(s["missing_tokens"]))
        lines += [f"Проблема: {x}" for x in s["problems"]]
        emit(args, {"running": True, **s}, "\n".join(lines))
        return 0

    return _without_start(args, body, 1)


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] not in ("Z", "X")
    except (OSError, IndexError):
        return False


async def _stop_other_version(socket: Path, force: bool) -> None:
    """ApiClient does not talk to it, but `service.stop` is how one gets rid of it after an upgrade."""
    reader, writer = await asyncio.open_unix_connection(str(socket), limit=p.MAX_REPLY_BYTES)
    try:
        await reader.readline()  # hello
        writer.write(p.encode(p.Request(id=1, method=p.SERVICE_STOP, params={"force": force})))
        async with asyncio.timeout(STOP_WAIT_S):
            while line := await reader.readline():
                msg = p.decode(line)
                if isinstance(msg, p.Response) and msg.error is not None:
                    hint = "" if force else "; чтобы остановить всё равно, добавьте --force"
                    raise CliError(f"сервис другой версии не остановился: {msg.error.message}{hint}")
    except ConnectionError:
        pass  # it is gone
    except (TimeoutError, p.ProtocolError):
        raise CliError("сервис другой версии не ответил на просьбу остановиться, завершите его процесс вручную") from None
    finally:
        writer.transport.abort()


def stop(args: argparse.Namespace) -> int:
    async def request(client: ApiClient, force: bool) -> None:
        with contextlib.suppress(ConnectionLost):  # it went down before we read the reply
            await client.call(p.SERVICE_STOP, force=force)

    async def body(client: ApiClient) -> int:
        pid = (await client.call(p.SERVICE_STATUS))["pid"]
        try:
            await request(client, args.force)
        except p.ApiError as e:
            if e.code != p.INVALID_STATE or args.force:
                raise
            answer = ask(f"{e.message}. Остановить? [д/Н] ")
            if answer is None:
                raise CliError(f"{e.message}; чтобы остановить всё равно, добавьте --force") from None
            if answer.strip().lower() not in ("д", "да", "y", "yes"):
                emit(args, {"stopped": False}, "Сервис продолжает работать.")
                return 1
            await request(client, True)
        deadline = time.monotonic() + STOP_WAIT_S
        while _alive(pid):
            if time.monotonic() > deadline:
                raise CliError(f"сервис (pid {pid}) не завершился за {STOP_WAIT_S:g} с")
            await asyncio.sleep(0.05)
        emit(args, {"stopped": True}, "Сервис остановлен.")
        return 0

    try:
        return _without_start(args, body, 0)
    except CliError as e:
        if not isinstance(e.__cause__, ProtocolMismatch):
            raise
    asyncio.run(_stop_other_version(Path(args.socket), args.force))
    emit(args, {"stopped": True}, "Сервис остановлен.")
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add commands; each one calls `set_defaults(handler=...)` with `handler(args) -> exit code`."""
    subparsers.add_parser("setup", help="создать каталоги, конфиг, файл для токенов и ярлык").set_defaults(handler=setup)
    subparsers.add_parser("doctor", help="проверить песочницу, сеть, claude, git и токены").set_defaults(handler=doctor)
    service = subparsers.add_parser("service", help="фоновый сервис").add_subparsers(dest="sub", required=True)
    service.add_parser("status").set_defaults(handler=status)
    stopping = service.add_parser("stop")
    stopping.add_argument("--force", action="store_true", help="прервать идущий шаг без вопроса")
    stopping.set_defaults(handler=stop)
