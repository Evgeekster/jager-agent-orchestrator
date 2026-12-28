"""The real sandbox: outer namespaces with filtered routes, slirp4netns for the network, bwrap inside.

    service -> setpriv -> unshare (user, net, pid) -> helper.py = pid 1 -> bwrap -> program
            -> slirp4netns, attached to the outer network namespace

Lifetime: everything lives in the outer pid namespace and dies with its pid 1. That process gets SIGKILL from the
kernel when `unshare` dies, and `unshare` when the service (its parent thread) does; slirp4netns quits when the
service's end of its exit pipe closes.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import ipaddress
import json
import os
import shutil
import signal
import sys
from collections.abc import Iterable
from pathlib import Path

from .base import SandboxError, SandboxSpec, without_noise
from .bwrap import DNS, SYSTEM_PATH, build

HELPER = Path(__file__).with_name("helper.py")
PROGRAMS = {"bwrap": "bubblewrap", "slirp4netns": "slirp4netns", "unshare": "util-linux", "setpriv": "util-linux",
            "ip": "iproute2", "tc": "iproute2"}  # program -> package
SETUP_TIMEOUT_S = 20.0  # for each stage of the setup
REAP_TIMEOUT_S = 10.0
ERROR_MAX = 2000
SLIRP_NET = "10.0.2.0/24"
# Everything that is not globally routable: the author's machine and network, and what could lead there.
USERNS_SWITCH = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
BLOCKED = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
    "224.0.0.0/4", "240.0.0.0/4",
)


def _which(name: str) -> str | None:
    return shutil.which(name, path=SYSTEM_PATH)


def missing_programs() -> list[str]:
    return [name for name in PROGRAMS if _which(name) is None]


def _programs() -> dict[str, str]:
    found = {name: _which(name) for name in PROGRAMS}
    missing = [f"{name} (пакет {PROGRAMS[name]})" for name, path in found.items() if path is None]
    if missing:
        raise SandboxError("песочница не может работать, не установлено: " + ", ".join(missing))
    return found  # type: ignore[return-value]


async def host_networks() -> list[str]:
    """The IPv4 networks this machine's own addresses belong to, loopback excluded: itself and its neighbours."""
    proc = await asyncio.create_subprocess_exec(
        _programs()["ip"], "-j", "-4", "addr", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env={"PATH": SYSTEM_PATH},
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), SETUP_TIMEOUT_S)
    except BaseException as e:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        if isinstance(e, TimeoutError):
            raise SandboxError(f"команда ip не ответила за {SETUP_TIMEOUT_S:g} с") from None
        raise
    try:
        found = [
            ipaddress.ip_interface(f"{a['local']}/{a['prefixlen'] if a['prefixlen'] >= 8 else 32}")
            for link in json.loads(out) for a in link.get("addr_info", [])
        ]
    except (ValueError, KeyError, TypeError):
        raise SandboxError("не удалось узнать адреса этой машины, без них их не закрыть") from None
    return [str(a.network) for a in found if not a.ip.is_loopback]


async def _network_setup() -> list[list[str]]:
    """`tc` and `ip` commands for the outer namespace, run after slirp4netns has made tap0.

    The filter on tap0 is what decides: it sees every packet, however the program made the kernel send it. Routes
    cannot do that: with SO_BINDTODEVICE or IP_UNICAST_IF the kernel skips the local table (127.0.0.1 then goes out
    through tap0, and slirp4netns connects to the real one) and takes an unreachable target for a neighbour.
    They are here only so that an ordinary attempt fails at once instead of timing out.
    """
    nets = [ipaddress.ip_network(n) for n in BLOCKED]
    own = sorted({n for n in await host_networks() if not any(ipaddress.ip_network(n).subnet_of(b) for b in nets)})
    commands = [["tc", "qdisc", "add", "dev", "tap0", "clsact"]]

    def rule(*match: str, action: str) -> None:
        pref = str(len(commands))
        commands.append(["tc", "filter", "add", "dev", "tap0", "egress", "pref", pref, *match, "action", action])

    rule("protocol", "arp", "matchall", action="ok")
    # IPv4 options would move the ports, and a later fragment has none: DNS needs neither
    plain = ("match", "u8", "0x45", "0xff", "at", "0")
    for proto in ("17", "6"):
        rule("protocol", "ip", "u32", *plain, "match", "u16", "0", "0x3fff", "at", "6", "match", "ip", "dst", DNS + "/32",
             "match", "ip", "protocol", proto, "0xff", "match", "ip", "dport", "53", "0xffff", action="ok")
    for net in (*BLOCKED, *own):
        rule("protocol", "ip", "u32", "match", "ip", "dst", net, action="drop")
    rule("protocol", "ip", "u32", *plain, action="ok")
    rule("protocol", "all", "matchall", action="drop")

    commands += [["ip", "route", "add", "unreachable", target] for target in (*BLOCKED, *own)]
    for i, proto in enumerate(("udp", "tcp")):
        commands.append(["ip", "rule", "add", "pref", str(10 + i), "to", DNS, "ipproto", proto, "dport", "53", "lookup", "main"])
    commands.append(["ip", "rule", "add", "pref", "12", "to", SLIRP_NET, "unreachable"])
    return commands


def userns_problem() -> str | None:
    """Ubuntu's switch that takes user namespaces from ordinary programs. Only an administrator can change it."""
    try:
        if USERNS_SWITCH.read_text().strip() != "1":
            return None
    except OSError:
        return None
    return ("Ядро запрещает обычным программам пространства имён (kernel.apparmor_restrict_unprivileged_userns=1, "
            "так настроена Ubuntu с версии 23.10), а песочница без них не работает. Изменить это может только "
            "администратор, см. «Если песочница не запускается» в deploy/README.md")


async def _readable(fd: int, timeout: float) -> bool:
    """Wait until `fd` has data or EOF; False on timeout."""
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    loop.add_reader(fd, lambda: ready.done() or ready.set_result(None))
    try:
        async with asyncio.timeout(timeout):
            await ready
        return True
    except TimeoutError:
        return False
    finally:
        loop.remove_reader(fd)


class _Fds:
    """Descriptors owned by one start(); whatever is left gets closed."""

    def __init__(self) -> None:
        self._open: set[int] = set()

    def pipe(self) -> tuple[int, int]:
        pair = os.pipe()
        self._open.update(pair)
        return pair

    def file(self, content: bytes) -> int:
        low = os.memfd_create("ao-sandbox")
        try:
            fd = fcntl.fcntl(low, fcntl.F_DUPFD_CLOEXEC, 64)  # clear of the helper's READY_FD
        finally:
            os.close(low)
        self._open.add(fd)
        os.write(fd, content)
        os.lseek(fd, 0, os.SEEK_SET)
        return fd

    def adopt(self, fd: int) -> int:
        self._open.add(fd)
        return fd

    def close(self, *fds: int) -> None:
        for fd in fds or tuple(self._open):
            if fd in self._open:
                self._open.discard(fd)
                os.close(fd)


class BwrapProcess:
    def __init__(self, proc: asyncio.subprocess.Process, fds: _Fds) -> None:
        self.proc = proc
        self.failure: str | None = None  # the sandbox itself broke: the exit code says nothing about the program
        self.network_pid: int | None = None
        self._fds = fds
        self._init: int | None = None  # pidfd of pid 1 of the outer namespace
        self._slirp: asyncio.subprocess.Process | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._closing = False
        self._problems: list[str] = []

    # --- setup, driven by BwrapSandbox.start ---
    def _hold_init(self) -> None:
        pid = self.proc.pid
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        if len(children) != 1:
            raise SandboxError("внешнее пространство песочницы не запустилось")
        self._init = self._fds.adopt(os.pidfd_open(int(children[0])))

    async def _attach_network(self, slirp: str) -> None:
        ready_r, ready_w = self._fds.pipe()
        exit_r, _exit_w = self._fds.pipe()  # our end closes with us, whatever kills us
        errors = self._fds.file(b"")
        self._slirp = await asyncio.create_subprocess_exec(
            slirp, "--configure", "--mtu=65520", "--disable-host-loopback", "--enable-sandbox", "--enable-seccomp",
            "--ready-fd", str(ready_w), "--exit-fd", str(exit_r), str(self.proc.pid), "tap0",
            pass_fds=(ready_w, exit_r), env={"PATH": SYSTEM_PATH}, cwd="/", start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=errors,
        )
        self.network_pid = self._slirp.pid
        self._fds.close(ready_w, exit_r)
        if not await _readable(ready_r, SETUP_TIMEOUT_S) or os.read(ready_r, 1) != b"1":
            text = os.pread(errors, ERROR_MAX, 0).decode(errors="replace").strip()
            raise SandboxError(f"сеть песочницы не поднялась (slirp4netns): {text or 'нет ответа'}")
        self._fds.close(ready_r, errors)

    def _watch_network(self) -> None:
        if self._slirp is not None:
            self._watcher = asyncio.create_task(self._watch(self._slirp))

    async def _watch(self, slirp: asyncio.subprocess.Process) -> None:
        await slirp.wait()
        if not self._closing and self.proc.returncode is None:
            self.failure = f"сеть песочницы пропала: slirp4netns завершился с кодом {slirp.returncode}"
            self._kill()

    # --- SandboxProcess ---
    def _kill(self) -> None:
        if self._init is not None:
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(self._init, signal.SIGKILL)
        elif self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()  # pid 1, if there is one already, gets SIGKILL from the kernel

    async def terminate(self, grace_s: float) -> list[str]:
        if self.proc.returncode is None and not self._closing:
            with contextlib.suppress(ProcessLookupError):
                # The program shares our process group. unshare blocks SIGTERM while it waits, and the kernel
                # drops it for the pid 1 of a namespace, so only what runs inside notices.
                os.killpg(self.proc.pid, signal.SIGTERM)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.proc.wait(), grace_s)
        await self.close()
        return list(self._problems)

    async def close(self) -> None:
        self._closing = True
        self._kill()  # all signals go out before the first await: a cancelled close() still kills
        if self._watcher is not None:
            self._watcher.cancel()
        if self._init is None:
            self._fds.close()  # closes slirp's exit pipe as well
        init, self._init = self._init, None
        try:
            if init is not None and not await _readable(init, REAP_TIMEOUT_S):
                self._problems.append("процессы песочницы не завершились после SIGKILL")
            await self._reap(self.proc, "unshare")
        finally:
            self._fds.close()
        if self._slirp is not None:
            await self._reap(self._slirp, "slirp4netns")

    async def _reap(self, proc: asyncio.subprocess.Process, name: str) -> None:
        try:
            await asyncio.wait_for(proc.wait(), REAP_TIMEOUT_S)
        except TimeoutError:
            self._problems.append(f"{name} не завершился сам")
            with contextlib.suppress(ProcessLookupError):
                proc.kill()


async def _error_text(proc: asyncio.subprocess.Process) -> str:
    stream = proc.stderr or proc.stdout
    if stream is None:
        return ""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(2):
            return without_noise((await stream.read(ERROR_MAX)).decode(errors="replace")).strip()
    return ""


class BwrapSandbox:
    def __init__(self, protected: Iterable[Path] = ()) -> None:
        """`protected`: the orchestrator's own directories, which no project may mount."""
        self._protected = tuple(protected)

    async def start(
        self, spec: SandboxSpec, *, stdin: int | None, stdout: int | None, stderr: int | None, limit: int
    ) -> BwrapProcess:
        programs = _programs()
        command = build(spec, protected=self._protected)
        setup = await _network_setup() if command.network else []
        fds = _Fds()
        process: BwrapProcess | None = None
        try:
            up_r, up_w = fds.pipe()
            go_r, go_w = fds.pipe()
            ready_r, ready_w = fds.pipe()
            files = [fds.file(content) for _, content in command.files]
            names = {f"{{fd:{i}}}": str(fd) for i, fd in enumerate(files)}
            split = command.argv.index("--")  # everything after it is the program's own argv
            argv = [names.get(a, a) for a in command.argv[1:split]] + command.argv[split:]
            conf = {"up": up_w, "go": go_r, "ready": ready_w, "keep": files, "setup": [[programs[c[0]], *c[1:]] for c in setup]}
            try:
                proc = await asyncio.create_subprocess_exec(
                    programs["setpriv"], "--pdeathsig", "KILL", "--",
                    programs["unshare"], "--user", "--map-root-user", "--net", "--pid", "--fork", "--kill-child=KILL", "--",
                    sys.executable, "-I", "-S", str(HELPER), json.dumps(conf), programs["bwrap"], *argv,
                    pass_fds=(up_w, go_r, ready_w, *files), env=command.env, cwd="/", start_new_session=True,
                    stdin=stdin, stdout=stdout, stderr=stderr, limit=limit,
                )
            except OSError as e:
                raise SandboxError(f"песочница не запустилась: {e}") from None
            process = BwrapProcess(proc, fds)
            fds.close(up_w, go_r, ready_w, *files)
            await self._stage(up_r, b"1", "внешнее пространство имён не создано")
            process._hold_init()
            if command.network:
                await process._attach_network(programs["slirp4netns"])
            with contextlib.suppress(BrokenPipeError):
                os.write(go_w, b"g")
            await self._stage(ready_r, b"r", "bwrap не запустил программу")
            fds.close(up_r, go_w, ready_r)
            process._watch_network()
            return process
        except SandboxError as e:
            detail = ""
            if process is not None:
                await process.close()
                detail = await _error_text(process.proc)
            hint = userns_problem()
            raise SandboxError(
                f"песочница не запустилась: {e}" + (f": {detail}" if detail else "") + (f". {hint}" if hint else "")
            ) from None
        except BaseException:
            if process is not None:
                await process.close()
            raise
        finally:
            if process is None:
                fds.close()

    @staticmethod
    async def _stage(fd: int, expected: bytes, problem: str) -> None:
        if not await _readable(fd, SETUP_TIMEOUT_S):
            raise SandboxError(f"{problem} за {SETUP_TIMEOUT_S:g} с")
        if os.read(fd, 1) != expected:
            raise SandboxError(problem)
