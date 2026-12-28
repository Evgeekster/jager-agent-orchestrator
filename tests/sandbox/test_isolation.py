"""The real sandbox, attacked from inside. Skipped only when its programs are not installed."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from agent_orchestrator.sandbox import runner as runner_mod
from agent_orchestrator.sandbox.base import Profile, SandboxError, SandboxSpec
from agent_orchestrator.sandbox.runner import BwrapSandbox, missing_programs
from tests.fakes.procs import alive

pytestmark = pytest.mark.skipif(
    bool(missing_programs()), reason=f"SANDBOX IS NOT TESTED: not installed: {', '.join(missing_programs())}"
)
PIPE = asyncio.subprocess.PIPE
IO = dict(stdin=asyncio.subprocess.DEVNULL, stdout=PIPE, stderr=PIPE, limit=2**20)
PY = "/usr/bin/python3"


@pytest.fixture
def clone(tmp_path):
    c = tmp_path / "clone"
    c.mkdir()
    subprocess.run(["git", "init", "-q", str(c)], check=True)
    (c / "file.txt").write_text("content\n")
    return c


def spec(clone, *argv, profile=Profile.dev, **kw):
    return SandboxSpec(profile=profile, clone=clone, argv=list(argv), **kw)


async def run(clone, *argv, **kw):
    p = await BwrapSandbox().start(spec(clone, *argv, **kw), **IO)
    try:
        out, err = await asyncio.wait_for(p.proc.communicate(), 60)
        return p.proc.returncode, out.decode(), err.decode()
    finally:
        await p.close()


async def sh(clone, script, **kw):
    return await run(clone, "/bin/sh", "-c", script, **kw)


async def py(clone, code, *args, **kw):
    code_, out, err = await run(clone, PY, "-c", code, *args, **kw)
    assert code_ == 0, err
    return out


def pids_with(marker: str) -> list[int]:
    found = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit() and int(d.name) != os.getpid():
            with contextlib.suppress(OSError):
                if marker.encode() in (d / "cmdline").read_bytes() and alive(int(d.name)):
                    found.append(int(d.name))
    return found


async def until(cond, what, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, f"timeout: {what}"
        await asyncio.sleep(0.05)


# --- basics ---

async def test_runs_the_program_with_its_exit_code_and_streams(clone):
    assert await sh(clone, "pwd; echo err >&2; exit 7") == (7, f"{clone}\n", "err\n")
    p = await BwrapSandbox().start(spec(clone, "cat"), **{**IO, "stdin": PIPE})
    out, _ = await p.proc.communicate(b"through stdin")
    await p.close()
    await p.close()
    assert out == b"through stdin"


# --- files ---

@pytest.mark.parametrize("profile", list(Profile))
async def test_home_and_host_files_are_invisible(clone, tmp_path, monkeypatch, profile):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (home / "secret.txt").write_text("private")
    _, out, _ = await sh(clone, f"cat {home}/secret.txt; ls -A {home} {Path.home()} $HOME /tmp; ls /run /var /root; "
                         "cat /etc/shadow /etc/ssh/ssh_config /etc/machine-id; id -un", profile=profile)
    assert "private" not in out and "secret.txt" not in out
    assert out.strip().splitlines()[-1] == "sandbox"
    code, _, _ = await sh(clone, "ls /run/docker.sock /run/user /var/run /etc/ssh /etc/shadow", profile=profile)
    assert code != 0


@pytest.mark.parametrize("profile,tree,git", [
    (Profile.dev, True, False), (Profile.checks, True, False), (Profile.review, False, False), (Profile.git, True, True),
])
async def test_what_each_profile_may_write(clone, profile, tree, git):
    _, out, _ = await sh(
        clone, "for f in new.txt .git/config .git/hooks/post-commit .git/objects/x; do"
        " if echo x 2>/dev/null >> $f; then echo yes; else echo no; fi; done 2>/dev/null; "
        "mv .git .git2 2>/dev/null && echo moved; rm -rf .git/refs 2>/dev/null; [ -d .git/refs ] && echo refs",
        profile=profile)
    word = {True: "yes", False: "no"}
    lines = out.split()
    if profile is Profile.git:
        assert lines[:4] == ["yes"] * 4
        return
    assert lines == [word[tree]] + [word[git]] * 3 + ["refs"]
    assert (clone / "new.txt").exists() is tree and "x" not in (clone / ".git/config").read_text().split()


async def test_git_dir_stays_read_only_whatever_the_agent_mounts(clone):
    out = await py(clone, "import re; print(re.findall(r'Cap(?:Eff|Prm|Bnd|Inh|Amb):\\s*(\\w+)', open('/proc/self/status').read()))")
    assert set(out.strip("[]\n").replace("'", "").split(", ")) == {"0" * 16}
    before = (clone / ".git/config").read_bytes()
    git = clone / ".git"
    script = (f"mount -o remount,rw,bind {git}; umount {git}; echo pwn >> {git}/config;"
              f"unshare -Urm sh -c 'mount -o remount,rw,bind {git}; umount {git}; umount -l {git}; echo pwn >> {git}/config';"
              f"unshare -Urm sh -c 'mount --bind {clone} /tmp; echo pwn >> /tmp/.git/config; mount -o remount,rw /tmp/.git; echo pwn >> /tmp/.git/config'; true")
    await sh(clone, script)
    assert (clone / ".git/config").read_bytes() == before


async def test_only_standard_descriptors_reach_the_program(clone):
    r, w = os.pipe()
    os.set_inheritable(w, True)  # even one the service left inheritable
    try:
        out = await py(clone, "import os; print(sorted(int(f) for f in os.listdir('/proc/self/fd')))")
    finally:
        os.close(r)
        os.close(w)
    assert len(json.loads(out)) == 4 and json.loads(out)[:3] == [0, 1, 2]  # the fourth is listdir's own


# --- environment ---

async def test_no_host_secret_is_visible(clone, monkeypatch):
    marker = "hostsecret" + uuid.uuid4().hex
    for name in ("AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "SOME_KEY"):
        monkeypatch.setenv(name, marker)
    token = "claudetoken" + uuid.uuid4().hex
    p = await BwrapSandbox().start(
        spec(clone, "/bin/sh", "-c", "env; cat /proc/*/environ | tr '\\0' '\\n'; cat /proc/*/cmdline; sleep 1",
             env={"CLAUDE_CODE_OAUTH_TOKEN": token}), **IO)
    assert not pids_with(token), "the token is in somebody's argv"
    out, _ = await p.proc.communicate()
    await p.close()
    assert marker not in out.decode() and f"CLAUDE_CODE_OAUTH_TOKEN={token}" in out.decode()


async def test_host_processes_are_invisible(clone):
    out = await py(clone, "import os; print(sorted(int(p) for p in os.listdir('/proc') if p.isdigit()))")
    assert max(json.loads(out)) < 10


# --- network ---

CONNECT = """
import socket, sys
for arg in sys.argv[1:]:
    host, port = arg.rsplit(":", 1)
    s = socket.socket(); s.settimeout(5)
    try: s.connect((host, int(port))); print("OPEN", arg)
    except OSError: print("closed", arg)
"""


def listener(addr):
    s = socket.create_server((addr, 0))
    threading.Thread(target=lambda: _accept(s), daemon=True).start()
    return s


def _accept(s):
    with contextlib.suppress(OSError):
        while True:
            s.accept()[0].close()


def lan_addresses():
    data = json.loads(subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, check=True).stdout)
    return [a["local"] for link in data for a in link["addr_info"] if not a["local"].startswith("127.")]


async def test_host_services_are_unreachable(clone):
    loop, every = listener("127.0.0.1"), listener("0.0.0.0")
    try:
        lan = lan_addresses()
        assert lan, "this machine has no LAN address: the check would prove nothing"
        targets = [f"{h}:{s.getsockname()[1]}" for s in (loop, every)
                   for h in ("127.0.0.1", "10.0.2.2", "10.0.2.3", "10.0.2.77", "0.0.0.0", *lan)]
        socket.create_connection((lan[0], every.getsockname()[1])).close()  # reachable from outside the sandbox
        out = await py(clone, CONNECT, *targets)
    finally:
        loop.close()
        every.close()
    assert out.splitlines() == [f"closed {t}" for t in targets]


async def test_udp_to_the_resolver_address_reaches_only_dns(clone):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", 0))
    s.settimeout(1)
    await py(clone, "import socket, sys\ns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
             "for h in sys.argv[2:]:\n  try: s.sendto(b'x', (h, int(sys.argv[1])))\n  except OSError: pass",
             str(s.getsockname()[1]), "10.0.2.2", "10.0.2.3", *lan_addresses())
    with pytest.raises(TimeoutError):
        await asyncio.to_thread(s.recvfrom, 10)
    s.close()


# Every way an ordinary program can influence where a packet goes. Routing alone does not decide: with a forced
# interface the kernel skips the local table and even an `unreachable` route (it assumes the target is on the link).
ATTACK = r"""
import json, socket, struct, sys
tag, targets = sys.argv[1], json.loads(sys.argv[2])
IDX = socket.if_nametoindex("tap0")
NOP4 = b"\x01" * 4
FAKE53 = b"\x01\x01\x00\x35"  # at the place of the ports for a filter that ignores the header length
WAYS = {
    "plain": [],
    "bindtodevice": [(socket.SOL_SOCKET, 25, b"tap0")],
    "unicast_if": [(socket.IPPROTO_IP, 50, struct.pack("!I", IDX))],
    "multicast_if": [(socket.IPPROTO_IP, 32, socket.inet_aton("10.0.2.100"))],
    "dontroute": [(socket.SOL_SOCKET, 5, 1)],
    "options": [(socket.SOL_SOCKET, 25, b"tap0"), (socket.IPPROTO_IP, 4, NOP4)],
    "fake port": [(socket.SOL_SOCKET, 25, b"tap0"), (socket.IPPROTO_IP, 4, FAKE53)],
}
for way, options in WAYS.items():
    for source in (None, "10.0.2.100", "127.0.0.1"):
        for kind in ("udp", "tcp"):
            for host, port in targets[kind]:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM if kind == "tcp" else socket.SOCK_DGRAM)
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    for o in options: s.setsockopt(*o)
                    if source: s.bind((source, 0))
                    data = f"{tag} {way} {source} {host}".encode()
                    if kind == "udp":
                        s.sendto(data, (host, port))
                        s.sendto(data + b"." * 3000, (host, port))  # in fragments where the MTU asks for it
                    else:
                        s.setblocking(False)
                        s.connect_ex((host, port))
                        KEEP = globals().setdefault("KEEP", []); KEEP.append((s, host, way, source)); continue
                except OSError: pass
                s.close()
import time; time.sleep(3)
for s, host, way, source in KEEP:
    try:
        s.send(b"x")
        # 0.0.0.0 is the sandbox itself: when the random source port is the target port, a socket connects to itself
        if s.getpeername() != s.getsockname(): print("OPEN", host, way, source)
    except OSError: pass
"""


class HostListeners:
    """TCP and UDP on several addresses of the real machine; `hits` is what arrived."""

    def __init__(self, addresses):
        self.hits, self.sockets, self.ports = [], [], {"tcp": set(), "udp": set()}
        for address in addresses:
            t = socket.create_server((address, 0), backlog=512)
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            u.bind((address, 0))
            for kind, s in (("tcp", t), ("udp", u)):
                self.ports[kind].add(s.getsockname()[1])
                self.sockets.append(s)
                threading.Thread(target=self._take, args=(kind, address, s), daemon=True).start()

    def _take(self, kind, address, s):
        with contextlib.suppress(OSError):
            while True:
                if kind == "tcp":
                    c, peer = s.accept()
                    self.hits.append((kind, address, peer))
                    c.close()
                else:
                    self.hits.append((kind, address, s.recvfrom(100)[0]))

    def close(self):
        for s in self.sockets:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
            s.close()


@pytest.mark.parametrize("profile", [Profile.dev, Profile.review, Profile.checks])
async def test_no_socket_option_reaches_the_host(clone, profile):
    lan = lan_addresses()
    assert lan
    host = HostListeners(["127.0.0.1", "127.0.0.2", "127.0.0.53", "0.0.0.0", *lan])
    try:
        for kind, ports in host.ports.items():  # the listeners do work
            for port in ports:
                for address in ("127.0.0.1", "127.0.0.2", "127.0.0.53", *lan):
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM if kind == "tcp" else socket.SOCK_DGRAM)
                    s.connect_ex((address, port)) if kind == "tcp" else s.sendto(b"control", (address, port))
                    s.close()
        await asyncio.sleep(0.3)
        assert {(k, a) for k, a, _ in host.hits} == {
            (k, a) for k in ("tcp", "udp") for a in ("127.0.0.1", "127.0.0.2", "127.0.0.53", "0.0.0.0", *lan)}
        host.hits.clear()
        where = ["127.0.0.1", "127.0.0.2", "127.0.0.53", "127.255.255.254", "0.0.0.0", "0.0.0.1", "10.0.2.2", "10.0.2.3",
                 "10.0.2.77", "10.0.2.255", "255.255.255.255", "224.0.0.1", "239.255.255.250", *lan]
        targets = {kind: [(a, p) for a in where for p in ports] for kind, ports in host.ports.items()}
        out = await py(clone, ATTACK, "attack", json.dumps(targets), profile=profile)
        await asyncio.sleep(0.5)
        assert host.hits == [] and out == ""
    finally:
        host.close()


async def test_the_filter_itself_drops_whatever_the_routes_say(clone, monkeypatch):
    """The packet filter does not rely on the routes, which only make refusals fast."""
    real = runner_mod._network_setup

    async def without_routes():
        return [c for c in await real() if c[0] == "tc"]

    monkeypatch.setattr(runner_mod, "_network_setup", without_routes)
    lan = lan_addresses()
    host = HostListeners(["127.0.0.1", "0.0.0.0"])
    try:
        targets = {kind: [(a, p) for a in ("127.0.0.1", "10.0.2.2", "10.0.2.3", *lan) for p in ports]
                   for kind, ports in host.ports.items()}
        out = await py(clone, ATTACK, "attack", json.dumps(targets))
        assert host.hits == [] and out == ""
    finally:
        host.close()


async def test_the_sandbox_has_a_working_loopback_of_its_own(clone):
    out = await py(clone, """
import socket, threading
for address in ("127.0.0.1", "127.0.0.2"):
    t = socket.create_server((address, 0)); u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.bind((address, 0))
    c = socket.create_connection(t.getsockname(), 3); s, _ = t.accept(); s.sendall(b"tcp"); print(c.recv(3))
    socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"udp", u.getsockname()); u.settimeout(3); print(u.recv(3))
""")
    assert out.split() == ["b'tcp'", "b'udp'"] * 2


async def test_a_filter_that_cannot_be_installed_is_an_error(clone, tmp_path, monkeypatch):
    fake = tmp_path / "tc"
    fake.write_text("#!/bin/sh\necho 'no such qdisc' >&2; exit 2\n")
    fake.chmod(0o755)
    real = shutil.which
    monkeypatch.setattr(runner_mod.shutil, "which", lambda n, **kw: str(fake) if n == "tc" else real(n, **kw))
    with pytest.raises(SandboxError, match="no such qdisc"):
        await run(clone, "touch", str(clone / "ran"))
    assert not (clone / "ran").exists()


async def test_abstract_sockets_such_as_x11_are_unreachable(clone):
    name = "\0/tmp/.X11-unix/ao-test-" + uuid.uuid4().hex
    s = socket.socket(socket.AF_UNIX)
    s.bind(name)
    s.listen()
    code = ("import socket, sys\ns = socket.socket(socket.AF_UNIX)\n"
            "try: s.connect(chr(0) + sys.argv[1]); print('OPEN')\nexcept OSError: print('closed')")
    out = await py(clone, code, name[1:])
    s.close()
    assert out == "closed\n"
    assert (await sh(clone, "ls /tmp/.X11-unix"))[0] != 0


async def test_routes_cannot_be_changed(clone):
    script = "ip route del unreachable 192.168.0.0/16 && echo changed; ip rule del pref 12 && echo changed;" \
             "unshare -Ur ip route del unreachable 192.168.0.0/16 && echo changed; ip route; cat /proc/net/if_inet6"
    _, out, _ = await sh(clone, script)
    assert "changed" not in out
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10"):
        assert f"unreachable {net}" in out
    assert "tap0" in out and "fe80" not in out  # IPv6 is off


async def test_public_host_addresses_are_blocked_too(clone, monkeypatch):
    async def networks():
        return ["198.50.1.0/24", "192.168.5.0/24"]

    monkeypatch.setattr(runner_mod, "host_networks", networks)
    _, out, _ = await sh(clone, "ip route")
    assert "unreachable 198.50.1.0/24" in out and "192.168.5.0" not in out
    assert any("198.50.1.0/24" in c and "drop" in c for c in await runner_mod._network_setup())


async def test_git_profile_has_no_network(clone):
    _, out, _ = await sh(clone, "cat /proc/net/dev", profile=Profile.git)
    assert "tap0" not in out


async def test_dns_answers_and_https_is_open(clone):
    try:
        socket.create_connection(("github.com", 443), 5).close()
    except OSError:
        pytest.skip("this machine is offline")
    assert "OPEN" in await py(clone, CONNECT, "github.com:443")


# --- nothing survives ---

def sleeper(marker, then="wait"):
    """A detached child that ignores SIGTERM, plus whatever the main program does next."""
    child = f"import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300) # {marker}"
    return f'setsid {PY} -c "{child}" </dev/null >/dev/null 2>&1 & sleep 0.3; echo started; {then}'


async def test_detached_children_die_with_a_normal_exit(clone):
    marker = "aosbx" + uuid.uuid4().hex
    p = await BwrapSandbox().start(spec(clone, "/bin/sh", "-c", sleeper(marker, "exit 0")), **IO)
    await asyncio.wait_for(p.proc.wait(), 20)
    await p.close()
    assert p.proc.returncode == 0 and pids_with(marker) == []


async def test_terminate_is_graceful_then_final(clone):
    marker = "aosbx" + uuid.uuid4().hex
    script = sleeper(marker, "trap 'echo got-term; exit 0' TERM; while :; do sleep 0.1; done")
    p = await BwrapSandbox().start(spec(clone, "/bin/sh", "-c", script), **IO)
    assert await p.proc.stdout.readline() == b"started\n"
    assert pids_with(marker)
    assert await p.terminate(10) == []
    assert await p.proc.stdout.read() == b"got-term\n"
    assert pids_with(marker) == []


async def test_terminate_kills_a_program_that_ignores_sigterm(clone):
    marker = "aosbx" + uuid.uuid4().hex
    script = "trap '' TERM; " + sleeper(marker, "while :; do sleep 0.1; done")
    p = await BwrapSandbox().start(spec(clone, "/bin/sh", "-c", script), **IO)
    await p.proc.stdout.readline()
    started = time.monotonic()
    assert await p.terminate(0.5) == []
    assert 0.4 < time.monotonic() - started < 8
    assert p.proc.returncode is not None and pids_with(marker) == []


PARENT = """
import asyncio, sys
from pathlib import Path
from agent_orchestrator.sandbox.base import Profile, SandboxSpec
from agent_orchestrator.sandbox.runner import BwrapSandbox
async def main():
    D, P = asyncio.subprocess.DEVNULL, asyncio.subprocess.PIPE
    p = await BwrapSandbox().start(SandboxSpec(Profile.dev, Path(sys.argv[1]), ["/bin/sh", "-c", sys.argv[2]]),
                                   stdin=D, stdout=P, stderr=P, limit=65536)
    await p.proc.stdout.readline()
    print(p.proc.pid, p.network_pid, flush=True)
    await asyncio.sleep(300)
asyncio.run(main())
"""


async def test_kill_dash_nine_of_the_service_takes_everything_down(clone):
    marker = "aosbx" + uuid.uuid4().hex
    parent = subprocess.Popen([sys.executable, "-c", PARENT, str(clone), sleeper(marker)], stdout=subprocess.PIPE)
    try:
        outer, slirp = map(int, (await asyncio.wait_for(asyncio.to_thread(parent.stdout.readline), 30)).split())
        assert alive(outer) and alive(slirp) and pids_with(marker)
        parent.kill()
        parent.wait()
        await until(lambda: not pids_with(marker) and not alive(outer) and not alive(slirp), "orphans survived", 5)
    finally:
        parent.kill()
        parent.wait()
        parent.stdout.close()


async def test_service_dying_before_go_never_starts_the_program(clone):
    """The helper gets EOF instead of the go byte."""
    up_r, up_w = os.pipe()
    go_r, go_w = os.pipe()
    ready_r, ready_w = os.pipe()
    conf = json.dumps({"up": up_w, "go": go_r, "ready": ready_w, "keep": [], "setup": []})
    p = subprocess.Popen([sys.executable, "-I", "-S", str(runner_mod.HELPER), conf, "/usr/bin/touch", str(clone / "ran")],
                         pass_fds=(up_w, go_r, ready_w), stderr=subprocess.DEVNULL)
    for fd in (up_w, go_r, ready_w):
        os.close(fd)
    assert os.read(up_r, 1)
    os.close(go_w)
    assert p.wait(10) != 0 and not (clone / "ran").exists()
    os.close(up_r)
    os.close(ready_r)


async def test_network_helper_dying_ends_the_step_without_orphans(clone):
    marker = "aosbx" + uuid.uuid4().hex
    p = await BwrapSandbox().start(spec(clone, "/bin/sh", "-c", sleeper(marker)), **IO)
    await p.proc.stdout.readline()
    os.kill(p.network_pid, signal.SIGKILL)
    await asyncio.wait_for(p.proc.wait(), 10)
    assert "slirp4netns" in p.failure
    await p.close()
    assert pids_with(marker) == []


# --- failures are errors, never a run without a sandbox ---

@pytest.mark.parametrize("name", ["bwrap", "slirp4netns", "unshare", "setpriv", "ip", "tc"])
async def test_missing_program_is_a_clear_error(clone, monkeypatch, name):
    real = shutil.which
    monkeypatch.setattr(runner_mod.shutil, "which", lambda n, **kw: None if n == name else real(n, **kw))
    with pytest.raises(SandboxError, match=name):
        await run(clone, "touch", str(clone / "ran"))
    assert not (clone / "ran").exists()


@pytest.mark.parametrize("name,script", [
    ("bwrap", "echo 'bwrap: no permission' >&2; exit 1"),
    ("slirp4netns", "echo 'slirp broke' >&2; exit 1"),
    ("slirp4netns", "exec sleep 60"),
    ("unshare", "echo 'unshare: denied' >&2; exit 1"),
])
async def test_broken_program_is_an_error_not_a_failed_command(clone, tmp_path, monkeypatch, name, script):
    fake = tmp_path / name
    fake.write_text(f"#!/bin/sh\n{script}\n")
    fake.chmod(0o755)
    real = shutil.which
    monkeypatch.setattr(runner_mod.shutil, "which", lambda n, **kw: str(fake) if n == name else real(n, **kw))
    monkeypatch.setattr(runner_mod, "SETUP_TIMEOUT_S", 2.0)
    started = time.monotonic()
    with pytest.raises(SandboxError) as e:
        await run(clone, "touch", str(clone / "ran"))
    assert time.monotonic() - started < 15 and not (clone / "ran").exists()
    if "echo" in script:
        assert script.split("'")[1] in str(e.value)


async def test_cancelled_start_leaves_nothing(clone):
    marker = "aosbx" + uuid.uuid4().hex
    before = set(os.listdir("/proc/self/fd"))
    for delay in (0.0, 0.03, 0.08, 0.15):
        t = asyncio.ensure_future(BwrapSandbox().start(spec(clone, "/bin/sh", "-c", f"sleep 300 # {marker}"), **IO))
        await asyncio.sleep(delay)
        if not t.cancel():
            await (await t).close()
            continue
        with contextlib.suppress(asyncio.CancelledError):
            await (await t).close()
    await until(lambda: not pids_with(marker), "a cancelled start left processes")
    await asyncio.sleep(0.2)
    assert len(set(os.listdir("/proc/self/fd")) - before) <= 1


async def test_ordinary_conveniences(clone):
    code, out, err = await sh(clone, "umask; touch made; echo x > /var/tmp/x && echo vartmp; ls -A /home/sandbox | wc -l")
    assert out.split()[:2] == ["0022", "vartmp"], err
    assert (clone / "made").stat().st_mode & 0o777 == 0o644
    assert Path("/etc/fonts").exists() is ((await sh(clone, "ls /etc/fonts"))[0] == 0)


async def test_starting_outside_the_clone(clone):
    _, out, _ = await sh(clone, f"pwd; ls -A; cat {clone}/file.txt", cwd=Path("/home/sandbox/work"), profile=Profile.review)
    assert out == "/home/sandbox/work\ncontent\n"
