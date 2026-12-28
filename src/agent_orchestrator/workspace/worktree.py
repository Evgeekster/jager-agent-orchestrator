"""What the service itself does to an agent-written working tree. Symlinks are never followed."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

from .git import GitError


def _open_dir(path: str) -> None:
    mode = os.lstat(path).st_mode
    if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:  # an agent's chmod must not wedge the task
        os.chmod(path, stat.S_IMODE(mode) | 0o700)


def _open_file(path: str) -> None:
    info = os.lstat(path)
    if stat.S_ISREG(info.st_mode) and not info.st_mode & stat.S_IRUSR:
        os.chmod(path, stat.S_IMODE(info.st_mode) | 0o600)


def nested_repositories(clone: Path) -> list[str]:
    """Directories below the clone that hold a `.git`, relative to it; makes everything readable on the way."""

    def fail(error: OSError) -> None:
        raise GitError(f"не удалось прочитать рабочую папку: {error}")

    found = []
    _open_dir(str(clone))
    for root, dirs, files in os.walk(clone, followlinks=False, onerror=fail):
        top = root == str(clone)
        if top and ".git" in dirs:
            dirs.remove(".git")
        elif ".git" in dirs or ".git" in files:
            found.append(os.path.relpath(root, clone))
        for name in dirs:
            _open_dir(os.path.join(root, name))
        for name in files:
            _open_file(os.path.join(root, name))
    return sorted(found)


def remove_tree(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        nested_repositories(path)  # for its side effect: every directory becomes writable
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
