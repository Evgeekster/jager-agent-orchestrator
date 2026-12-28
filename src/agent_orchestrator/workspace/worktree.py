"""What the service itself does to an agent-written working tree. Symlinks are never followed."""

from __future__ import annotations

import errno
import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path

from .git import GitError


def _open_dir(path: str) -> None:
    mode = os.lstat(path).st_mode
    if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:  # an agent's chmod must not wedge the task
        os.chmod(path, stat.S_IMODE(mode) | 0o700)


def _is_special(mode: int) -> bool:
    return not (stat.S_ISREG(mode) or stat.S_ISLNK(mode) or stat.S_ISDIR(mode))


def _open_file(path: str) -> bool:
    """False: a special file."""
    mode = os.lstat(path).st_mode
    if stat.S_ISREG(mode) and not mode & stat.S_IRUSR:
        os.chmod(path, stat.S_IMODE(mode) | 0o600)
    return not _is_special(mode)


def _holds_repository(dirs: list[str], files: list[str]) -> bool:
    return ".git" in dirs or ".git" in files


@dataclass
class Tree:
    nested: list[str] = field(default_factory=list)  # directories below the clone that hold a `.git`
    special: list[str] = field(default_factory=list)  # FIFOs, sockets, devices: git or anybody else may hang on them


def scan(clone: Path) -> Tree:
    """What git must not meet in the working tree, relative to it; makes everything readable on the way."""

    def fail(error: OSError) -> None:
        raise GitError(f"не удалось прочитать рабочую папку: {error}")

    found = Tree()
    _open_dir(str(clone))
    for root, dirs, files in os.walk(clone, followlinks=False, onerror=fail):
        top = root == str(clone)
        if top and ".git" in dirs:
            dirs.remove(".git")
        elif _holds_repository(dirs, files):
            found.nested.append(os.path.relpath(root, clone))
        for name in dirs:
            _open_dir(os.path.join(root, name))
        for name in files:
            if not _open_file(path := os.path.join(root, name)):
                found.special.append(os.path.relpath(path, clone))
    found.nested.sort()
    found.special.sort()
    return found


def remove_special(clone: Path, special: list[str]) -> None:
    """What `scan` has found, unless it is something else by now: no symlink is followed on the way to it."""
    for name in special:
        *parents, last = Path(name).parts
        try:
            fd = os.open(clone, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                for part in parents:
                    inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                    os.close(fd)
                    fd = inner
                if _is_special(os.stat(last, dir_fd=fd, follow_symlinks=False).st_mode):
                    os.unlink(last, dir_fd=fd)
            finally:
                os.close(fd)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            if e.errno != errno.ELOOP:  # a symlink on the way
                raise GitError(f"не удалось удалить {name.encode(errors='backslashreplace').decode()}: {e.strerror}") from None


def remove_tree(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        scan(path)  # for its side effect: every directory becomes writable
        shutil.rmtree(path)


def relative_path(clone: Path, path: str | None) -> str | None:
    """A path as an agent wrote it, relative to the repository; None if it is not inside."""
    if not path or "\0" in path or len(path) > 4096:
        return None
    norm = os.path.normpath(path)
    if os.path.isabs(norm):
        norm = os.path.relpath(norm, clone)
    return None if norm in (".", "..") or norm.startswith("../") else norm


def is_plain_path(root: Path, rel: str) -> bool:
    """`rel` names something in `root` and no component on the way to it is a symlink."""
    path = root
    parts = Path(rel).parts
    if not parts or ".." in parts or Path(rel).is_absolute():
        return False
    try:
        for i, part in enumerate(parts):
            path = path / part
            mode = path.lstat().st_mode
            if i < len(parts) - 1 and not stat.S_ISDIR(mode):
                return False
        return not stat.S_ISLNK(mode)
    except (OSError, ValueError):
        return False
