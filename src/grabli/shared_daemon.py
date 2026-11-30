"""Shared mode, the daemon: its directory and lock, and whom a client may trust.

`run/` is sticky (3770): in it only the daemon's own files live, and an account cannot replace
the socket of another. A client also asks the kernel who is on the other end of the socket and
talks to it only when that is the account that owns `semantic.lock` (or `GRABLI_DAEMON_USER`).
Whoever starts the daemon first is the one the others trust: that is not prevented, see SPEC 5.2.
"""

from __future__ import annotations

import errno
import os
import pwd
import socket
import stat
import struct
import sys
from pathlib import Path

from .shared_base import RUN_MODE, SHARED_FILE_MODE, SharedError, enabled
from .shared_fs import ensure_dir, fix_mode, open_dir, open_file, writer_name

_SOL_LOCAL, _LOCAL_PEERCRED = 0, 1  # macOS: `struct xucred`, 76 bytes


def prepare_run(run: Path, lock: Path) -> int:
    """The daemon's `run/` directory and its lock file, as a descriptor.

    Plain: directory 0700, lock 0600. Shared: directory 3770, lock 0660.
    """
    if not enabled():
        run.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(run, 0o700)
        return os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    _check_account()
    ensure_dir(run, RUN_MODE)
    _check_run(run)
    fd = open_file(lock, os.O_RDWR | os.O_CREAT)
    fix_mode(fd, SHARED_FILE_MODE)
    return fd


def run_error(run: Path, exc: OSError) -> str:
    """What the daemon says when it cannot take `run/`: our own messages as they are."""
    if isinstance(exc, SharedError):
        return exc.strerror or "shared root"
    return f"каталог {run.name}/ недоступен: {exc.strerror}"


def socket_mode() -> int:
    """The mode the socket gets from the umask at `bind`: no `chmod` by path afterwards."""
    return SHARED_FILE_MODE if enabled() else 0o600


def lock_fd(lock: Path) -> int:
    """The lock file opened for reading, without blocking or following a link."""
    if not enabled():
        return os.open(lock, os.O_RDONLY)
    return open_file(lock, os.O_RDONLY)


def peer_uid(sock: socket.socket) -> int:
    """The effective uid of the process on the other end of a connected unix socket."""
    if sys.platform == "darwin":
        raw = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, 76)
        return struct.unpack_from("=II", raw)[1]
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    return struct.unpack("iII", raw)[1]  # pid, uid, gid: the ids are unsigned


def daemon_uid() -> int | None:
    """The uid of the account that runs the daemon: `GRABLI_DAEMON_USER`, nothing else.

    Anything inside the shared tree (the owner of `run/`, of the lock) can be swapped by a
    member of the group, so it is no anchor; without the variable no daemon is trusted.
    """
    user = os.environ.get("GRABLI_DAEMON_USER", "").strip()
    try:
        return pwd.getpwnam(user).pw_uid if user else None
    except KeyError:
        return None


def trusted_peer(sock: socket.socket) -> bool:
    """Plain mode trusts the socket (0600 in a 0700 directory); shared mode, only the account
    named by `GRABLI_DAEMON_USER`."""
    if not enabled():
        return True
    expected = daemon_uid()
    try:
        return expected is not None and peer_uid(sock) == expected
    except (OSError, struct.error, AttributeError):
        return False  # cannot tell who is there: no daemon


def daemon_unusable() -> str | None:
    """Why a shared-mode client does not use a daemon at all, or None."""
    if not enabled():
        return None
    if not os.environ.get("GRABLI_DAEMON_USER", "").strip():
        return "GRABLI_DAEMON_USER не задана: в общем режиме демону доверяют только по ней"
    if daemon_uid() is None:
        return "GRABLI_DAEMON_USER называет несуществующую учётку"
    return None


def _check_account() -> None:
    user = os.environ.get("GRABLI_DAEMON_USER", "").strip()
    if not user or daemon_uid() != os.geteuid():
        raise SharedError(
            errno.EPERM,
            "демон в общем режиме запускает только учётка из GRABLI_DAEMON_USER "
            f"(задана: {user or 'нет'}, эта учётка: {pwd.getpwuid(os.geteuid()).pw_name})",
        )


def _check_run(run: Path) -> None:
    """`run/` must be ours and sticky, and hold nothing of another account that a sticky
    directory would keep us from removing (a stale socket, a lock)."""
    fd = open_dir(run)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or not info.st_mode & stat.S_ISVTX:
            raise SharedError(
                errno.EPERM,
                f"{run.name}/ принадлежит {writer_name(info.st_uid)} или не sticky: "
                "каталог мог подменить участник группы; его убирает администратор",
            )
        for name in os.listdir(fd):
            owner = os.stat(name, dir_fd=fd, follow_symlinks=False).st_uid
            if owner != os.geteuid():
                raise SharedError(
                    errno.EPERM,
                    f"в {run.name}/ лежит {name} учётки {writer_name(owner)}: в sticky-каталоге "
                    "его убрать может только она, владелец каталога или root",
                )
    finally:
        os.close(fd)
