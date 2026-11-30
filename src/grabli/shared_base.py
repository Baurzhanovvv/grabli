"""Shared mode, the base: the switch, the errors, the root and the process umask.

Shared mode (`GRABLI_SHARED=1`) is one store for several unix accounts of one group; see
SPEC 5.2. Without the switch every function of the `shared*` modules does what the plain call
it replaces did.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from collections.abc import Iterator
from pathlib import Path

DIR_MODE = 0o2770  # directories of records: setgid, group-writable, no sticky bit (SPEC 5.2)
RUN_MODE = 0o3770  # the daemon's directory: sticky, so one account cannot replace another's socket
RECORD_MODE = 0o640  # records: others read, only the owner writes in place; update is a replace
SHARED_FILE_MODE = 0o660  # logs, lock files: appended to or locked by every account
ENTRY_MAX_BYTES = 1024 * 1024  # one journal entry file
LOG_TAIL_BYTES = 8 * 1024 * 1024  # how much of a log is read: the tail
LOG_LINE_MAX = 64 * 1024  # a longer log line is dropped
_ORIGINAL_UMASK: list[int] = []


class SharedError(OSError):
    """The shared root is unusable. The message is for the operator who runs grabli."""

    def __str__(self) -> str:
        return self.strerror or "shared root"


class UnsafeFile(OSError):
    """A file that must not be read or written: a link, a FIFO, a device, too big, no access.

    The message names the kind of problem, never a path.
    """

    def __str__(self) -> str:
        return self.strerror or "unsafe file"


class LockBusy(OSError):
    """Another process holds a lock for longer than we wait."""

    def __str__(self) -> str:
        return self.strerror or "lock busy"


def enabled() -> bool:
    return os.environ.get("GRABLI_SHARED") == "1"


def safe_name(name: str) -> str:
    """A file name for a message: a name that is not UTF-8 (a surrogate) shows as `\\udcff`."""
    return name.encode("utf-8", "backslashreplace").decode("utf-8")


def reason(exc: OSError) -> str:
    """What may be reported about a failed file: no path."""
    return exc.strerror or type(exc).__name__


def root() -> Path:
    """The shared root: the same rule as `store.home()`."""
    return Path(os.environ.get("GRABLI_HOME") or "~/.grabli").expanduser()


def check_root(path: Path) -> None:
    """Refuse a root that is missing, not a directory, a link, or without group rwx."""
    if not enabled():
        return
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise SharedError(
            errno.ENOENT, f"{path} не существует: каталог общего хранилища создаёт установщик"
        ) from None
    except OSError as exc:
        raise SharedError(exc.errno or 0, f"{path}: {reason(exc)}") from None
    if stat.S_ISLNK(info.st_mode):
        raise SharedError(errno.ELOOP, f"{path} — ссылка: общий корень должен быть каталогом")
    if not stat.S_ISDIR(info.st_mode):
        raise SharedError(errno.ENOTDIR, f"{path} не каталог")
    if stat.S_IMODE(info.st_mode) & 0o070 != 0o070:
        raise SharedError(errno.EACCES, f"{path} без группового rwx (нужно 2770)")
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        raise SharedError(errno.EACCES, f"{path}: у этой учётки нет доступа (не в группе?)")


def enter(path: Path) -> None:
    """Once at the start of a process: umask 007 (the old one is kept), then the root check."""
    if enabled():
        _ORIGINAL_UMASK[:] = [os.umask(0o007)]
        check_root(path)


@contextlib.contextmanager
def outside_store() -> Iterator[None]:
    """Run with the umask the process was started with: for files that are not the store's."""
    if not (enabled() and _ORIGINAL_UMASK):
        yield
        return
    current = os.umask(_ORIGINAL_UMASK[0])
    try:
        yield
    finally:
        os.umask(current)
