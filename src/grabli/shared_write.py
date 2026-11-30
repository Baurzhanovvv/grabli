"""Shared mode, writing: in-place and atomic writes, moves, unlink and the locks.

Same rules as `shared_fs`: descriptors relative to checked directories, `fchmod` on checked
descriptors only. Plain mode: each function is the plain call it replaces.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import secrets
import stat
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from .shared_base import RECORD_MODE, SHARED_FILE_MODE, LockBusy, UnsafeFile, enabled
from .shared_fs import _SAFE, fix_mode, open_dir, open_file

LOCK_WAIT = 10.0  # seconds a shared lock is waited for


def write_text(path: Path, text: str, mode: int = SHARED_FILE_MODE) -> None:
    """Write a small file in place (the daemon's state file)."""
    if not enabled():
        path.write_text(text, encoding="utf-8")
        return
    fd = open_file(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    fix_mode(fd, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def replace_text(path: Path, text: str) -> None:
    """Write a small shared file (`mode`, `.gitignore`): shared mode replaces it atomically."""
    if not enabled():
        path.write_text(text, encoding="utf-8")
        return
    atomic_write(path, text, prefix=f".{path.name}.")


def append_text(path: Path, text: str) -> None:
    if not enabled():
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)
        return
    fd = open_file(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    fix_mode(fd, SHARED_FILE_MODE)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(text)


def atomic_write(
    path: Path, text: str, prefix: str, sync: bool = False, mode: int = RECORD_MODE
) -> None:
    """Temporary file next to `path`, then rename: a reader never sees half a file.

    Plain mode: `mkstemp` (0600). Shared: a new file (`O_EXCL`) made `mode` before it replaces
    the old one, so the account that writes last owns the file, and an account that may only
    write the directory can still update a record of another by replacing it.
    """
    if not enabled():
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=".tmp")
        try:
            _write_fd(fd, text, sync)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return
    parent = open_dir(path.parent)
    tmp = f"{prefix}{secrets.token_hex(6)}.tmp"
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(tmp, flags, 0o600, dir_fd=parent)
        try:
            _write_fd(fd, text, sync, mode)  # owns `fd` from here: closed on any failure
            os.rename(tmp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=parent)
            raise
    finally:
        os.close(parent)


def _write_fd(fd: int, text: str, sync: bool, mode: int | None = None) -> None:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        if mode is not None:
            os.fchmod(handle.fileno(), mode)
        handle.write(text)
        if sync:
            handle.flush()
            os.fsync(handle.fileno())


def move(source: Path, target: Path, mode: int = RECORD_MODE) -> None:
    """Rename a file into another directory of the store (retract, the trash).

    Shared: the file is first made `mode` if it is ours; one of another account is moved
    as it is. Nothing is followed; a link is moved as a link.
    """
    if not enabled():
        os.replace(source, target)
        return
    src = open_dir(source.parent)
    try:
        dst = open_dir(target.parent)
    except BaseException:
        os.close(src)
        raise
    try:
        with contextlib.suppress(OSError):  # a link, a FIFO, not ours: nothing to tighten
            fd = os.open(source.name, os.O_RDONLY | _SAFE, dir_fd=src)
            try:
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    fix_mode(fd, mode)
            finally:
                os.close(fd)
        os.rename(source.name, target.name, src_dir_fd=src, dst_dir_fd=dst)
    finally:
        os.close(src)
        os.close(dst)


def unlink(path: Path, missing_ok: bool = False, quiet: bool = False) -> None:
    """Remove a file. Shared: through the checked parent; `quiet` ignores what cannot be removed
    (a sticky directory, another account's file)."""
    if not enabled():
        path.unlink(missing_ok=missing_ok)
        return
    if quiet:
        with contextlib.suppress(OSError):
            unlink(path, missing_ok=True)
        return
    try:
        parent = open_dir(path.parent)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    try:
        os.unlink(path.name, dir_fd=parent)
    except FileNotFoundError:
        if not missing_ok:
            raise
    finally:
        os.close(parent)


@contextlib.contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """`flock(LOCK_EX)` on a lock file, released on exit.

    Shared: opened read-write, or read-only when this account may not write it (`flock` does
    not need write access); taken with `LOCK_NB` and retried for `LOCK_WAIT` seconds, then
    `LockBusy`: another account's lock held for good must not hang this one.
    """
    if not enabled():
        with path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        return
    try:
        fd = open_file(path, os.O_RDWR | os.O_CREAT)
    except UnsafeFile as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM):
            raise
        fd = open_file(path, os.O_RDONLY)
    else:
        fix_mode(fd, SHARED_FILE_MODE)
    try:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockBusy(errno.EAGAIN, "блокировку держит другая учётка") from None
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)  # closing releases the lock
