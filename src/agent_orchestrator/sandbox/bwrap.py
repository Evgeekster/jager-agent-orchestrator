"""Pure part of the sandbox: turns a SandboxSpec into a bwrap command line. Nothing is launched here."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from agent_orchestrator.paths import Paths

from .base import Profile, SandboxError, SandboxSpec

BWRAP = "/usr/bin/bwrap"
SH = "/bin/sh"
HOME = "/home/sandbox"
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
READY_FD = 9  # one digit: dash understands no more
DNS = "10.0.2.3"  # slirp4netns forwards it to the host's resolver
NEVER_IN_ENV = ("AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "AO_GIT_TOKEN")

# Runs inside the finished sandbox: reports that setup succeeded, then becomes the program.
_READY_SHIM = f'echo ready >&{READY_FD}; exec {READY_FD}>&-; exec "$@"'

_ROOT_DIRS = ("bin", "sbin", "lib", "lib32", "lib64", "libx32")
_ETC = (
    "fonts",
    "alternatives", "ca-certificates", "ca-certificates.conf", "crypto-policies", "debian_version", "gai.conf",
    "host.conf", "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "locale.alias", "localtime", "magic", "magic.mime",
    "mime.types", "os-release", "pki", "protocols", "services", "ssl", "terminfo", "timezone",
)
_ETC_GLOBS = ("python3*", "java-*-openjdk")

# Never mounted for a project, nor anything inside or above them.
_HOME_FORBIDDEN = (
    ".ssh", ".gnupg", ".claude", ".claude.json", ".config",
    ".aws", ".azure", ".docker", ".kube", ".netrc", ".git-credentials", ".npmrc", ".pypirc", ".password-store",
    ".mozilla", ".local/share/keyrings",
)
_SYSTEM_FORBIDDEN = ("/run", "/var/run", "/proc", "/sys", "/dev", "/tmp/.X11-unix", "/tmp/.ICE-unix")


@dataclass(frozen=True)
class Command:
    argv: list[str]  # `{fd:N}` stands for the descriptor holding files[N]
    env: dict[str, str]
    files: list[tuple[str, bytes]]  # synthetic /etc files: (path inside, content)
    network: bool


def orchestrator_dirs() -> list[Path]:
    p = Paths.from_env()
    return [p.config_file.parent, p.state_dir, p.socket.parent]


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def resolve_ro_paths(paths: Iterable[Path], *, protected: Sequence[Path] = ()) -> list[Path]:
    """The real locations of the project's tool paths; raises SandboxError for one that must not be shown."""
    home = Path.home()
    forbidden = [home / name for name in _HOME_FORBIDDEN] + [Path(p) for p in _SYSTEM_FORBIDDEN]
    forbidden += [*orchestrator_dirs(), *protected]
    forbidden += [f.resolve() for f in forbidden]
    result = []
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise SandboxError(f"путь песочницы {raw} должен быть абсолютным")
        if ":" in str(path):
            raise SandboxError(f"путь песочницы {raw} не может содержать двоеточие")
        try:
            real = path.resolve(strict=True)
        except (OSError, RuntimeError) as e:
            raise SandboxError(f"путь песочницы {raw} недоступен: {e}") from None
        if _within(home, real) or _within(home.resolve(), real):
            raise SandboxError(f"путь песочницы {raw} открывает домашнюю папку")
        for f in forbidden:
            if _within(real, f) or _within(f, real):
                raise SandboxError(f"путь песочницы {raw} запрещён: он пересекается с {f}")
        result.append(real)
    return result


def _is_real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return False


def _system_mounts() -> list[str]:
    args = ["--ro-bind", "/usr", "/usr"]
    for name in _ROOT_DIRS:
        path = Path("/") / name
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), str(path)]
        elif path.is_dir():
            args += ["--ro-bind", str(path), str(path)]
    etc = [Path("/etc") / name for name in _ETC]
    for pattern in _ETC_GLOBS:
        etc += sorted(Path("/etc").glob(pattern))
    for path in etc:
        if path.exists():
            args += ["--ro-bind", str(path), str(path)]
    return args


def _etc_files() -> list[tuple[str, bytes]]:
    uid, gid = os.getuid(), os.getgid()
    files = {
        "/etc/passwd": f"root:x:0:0:root:/root:/usr/sbin/nologin\nsandbox:x:{uid}:{gid}::{HOME}:/bin/sh\n",
        "/etc/group": f"root:x:0:\nsandbox:x:{gid}:\n",
        "/etc/hosts": "127.0.0.1 localhost sandbox\n",
        "/etc/nsswitch.conf": "passwd: files\ngroup: files\nhosts: files dns\n",
        "/etc/resolv.conf": f"nameserver {DNS}\n",
    }
    return [(path, text.encode()) for path, text in files.items()]


def build(spec: SandboxSpec, *, protected: Sequence[Path] = ()) -> Command:
    clone = spec.clone
    if not clone.is_absolute() or not _is_real_dir(clone):
        raise SandboxError(f"рабочая папка {clone} не найдена")
    git_dir = clone / ".git"
    if spec.profile is not Profile.git and not _is_real_dir(git_dir):
        raise SandboxError(f"в рабочей папке {clone} нет каталога .git")
    for name in NEVER_IN_ENV:
        if name in spec.env:
            raise SandboxError(f"{name} нельзя передавать в песочницу")
    network = spec.profile is not Profile.git
    files = _etc_files()

    argv = [
        BWRAP, "--unshare-user", "--uid", str(os.getuid()), "--gid", str(os.getgid()), "--cap-drop", "ALL",
        "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try", "--hostname", "sandbox",
        "--die-with-parent",
    ]
    if not network:
        argv.append("--unshare-net")
    argv += _system_mounts()
    for i, (dest, _) in enumerate(files):
        argv += ["--perms", "0644", "--ro-bind-data", f"{{fd:{i}}}", dest]
    argv += ["--proc", "/proc", "--dev", "/dev", "--perms", "1777", "--tmpfs", "/tmp", "--perms", "1777", "--tmpfs", "/var/tmp",
             "--dir", HOME]

    path_dirs: list[str] = []
    mounted: list[Path] = [Path("/usr")]

    def show(source: Path, dest: Path) -> None:
        if not any(_within(dest, m) for m in mounted):
            argv.extend(["--ro-bind", str(source), str(dest)])
            mounted.append(dest)

    for raw, real in zip(spec.ro_paths, resolve_ro_paths(spec.ro_paths, protected=[clone, *protected])):
        path = Path(raw).expanduser()
        show(real, real)
        show(real, path)
        found = [path / "bin", path] if (real / "bin").is_dir() else [path if real.is_dir() else path.parent]
        path_dirs += [str(d) for d in found if str(d) not in path_dirs]
    for bind in spec.ro_binds:
        argv += ["--ro-bind", str(bind), str(bind)]
    for bind in spec.rw_binds:
        argv += ["--bind", str(bind), str(bind)]
    # last: nothing above can cover the clone, and .git comes after the tree that contains it
    argv += ["--ro-bind" if spec.profile is Profile.review else "--bind", str(clone), str(clone)]
    if spec.profile is not Profile.git:
        argv += ["--ro-bind", str(git_dir), str(git_dir)]
    if spec.cwd is not None:
        argv += ["--dir", str(spec.cwd)]
    argv += ["--chdir", str(spec.cwd or clone), "--", SH, "-c", _READY_SHIM, "sh", *spec.argv]

    env = {
        "PATH": ":".join([*path_dirs, SYSTEM_PATH]), "HOME": HOME, "USER": "sandbox", "LOGNAME": "sandbox",
        "SHELL": SH, "TMPDIR": "/tmp", "LANG": "C.UTF-8", "TERM": "dumb", **spec.env,
    }
    return Command(argv=argv, env=env, files=files, network=network)
