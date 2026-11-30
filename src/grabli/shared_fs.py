"""Shared mode, files: every operation walks from the root descriptor, one directory at a time.

`O_NOFOLLOW` protects the last name only, so a path is never handed to the kernel whole: each
directory is opened with `O_DIRECTORY|O_NOFOLLOW` relative to the previous one, and the file
operations (open, rename, unlink, stat, mkdir) take that `dir_fd`. A link at any level is an
error, and there is no window between a check and the use. Modes are set with `fchmod` on a
descriptor that was checked (ours, a regular file with one link), never with `chmod` on a path.

Plain mode: each function is the plain call it replaces.
"""

from __future__ import annotations

import contextlib
import errno
import os
import pwd
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import IO

from .shared_base import (
    DIR_MODE,
    SHARED_FILE_MODE,
    UnsafeFile,
    check_root,
    enabled,
    reason,
    root,
)

_CHUNK = 65536
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_SAFE = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_NOT_DIR = "вместо каталога ссылка или файл"


def fix_mode(fd: int, mode: int, regular: bool = True) -> None:
    """`fchmod` a descriptor that is ours (and, for files, has no other hard link)."""
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or (regular and info.st_nlink != 1):
        return
    if stat.S_IMODE(info.st_mode) != mode:
        with contextlib.suppress(OSError):
            os.fchmod(fd, mode)


def _parts(path: Path) -> tuple[str, ...]:
    try:
        return path.relative_to(root()).parts
    except ValueError:
        raise UnsafeFile(errno.EINVAL, "путь вне хранилища") from None


def open_dir(path: Path, create: bool = False, mode: int = DIR_MODE, fix_last: bool = False) -> int:
    """A descriptor of a directory below the root. `create` makes missing ones (new ones get
    `mode` on the last, 2770 on the others; `fix_last` also sets it on an existing last one);
    the root itself is never created. A link on the way raises UnsafeFile."""
    parts = _parts(path)
    check_root(root())
    fd = os.open(root(), _DIR)
    try:
        for index, name in enumerate(parts):
            last = index == len(parts) - 1
            made = False
            try:
                nxt = os.open(name, _DIR, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o770, dir_fd=fd)
                made = True
                nxt = os.open(name, _DIR, dir_fd=fd)
            except OSError as exc:
                raise UnsafeFile(exc.errno or 0, _NOT_DIR) from None
            os.close(fd)
            fd = nxt
            if create and (made or (last and fix_last)):
                fix_mode(fd, mode if last else DIR_MODE, regular=False)
        return fd
    except BaseException:
        os.close(fd)
        raise


def ensure_dir(path: Path, mode: int = DIR_MODE) -> None:
    """`mkdir -p` below the root, 2770 by default; plain mode: `mkdir(parents=True)`."""
    if not enabled():
        path.mkdir(parents=True, exist_ok=True)
        return
    os.close(open_dir(path, create=True, mode=mode, fix_last=True))


def real_dir(path: Path) -> bool:
    """A directory, and in shared mode one reached without a link."""
    if not enabled():
        return path.is_dir()
    try:
        os.close(open_dir(path))
    except OSError:
        return False
    return True


def _stat_in(path: Path) -> os.stat_result:
    fd = open_dir(path.parent)
    try:
        return os.stat(path.name, dir_fd=fd, follow_symlinks=False)
    finally:
        os.close(fd)


def exists(path: Path) -> bool:
    """Anything at the path; shared: not through a link."""
    if not enabled():
        return path.exists()
    try:
        _stat_in(path)
    except OSError:
        return False
    return True


def is_file(path: Path) -> bool:
    if not enabled():
        return path.is_file()
    try:
        return stat.S_ISREG(_stat_in(path).st_mode)
    except OSError:
        return False


def file_mtime(path: Path) -> float | None:
    try:
        return _stat_in(path).st_mtime if enabled() else path.stat().st_mtime
    except OSError:
        return None


def subdirs(directory: Path) -> list[Path]:
    """Real subdirectories (a link to a directory is not one in shared mode)."""
    if not enabled():
        return [p for p in directory.iterdir() if p.is_dir()] if directory.is_dir() else []
    try:
        fd = open_dir(directory)
    except OSError:
        return []
    try:
        found = []
        for name in os.listdir(fd):
            with contextlib.suppress(OSError):
                if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    found.append(directory / name)
        return found
    finally:
        os.close(fd)


def subdirs_checked(directory: Path) -> tuple[list[Path], str | None]:
    """`subdirs`, but telling "there is no directory" (empty, no problem) from a directory that
    cannot be listed (empty and the reason: no access, a link in shared mode)."""
    try:
        if not enabled():
            return [p for p in directory.iterdir() if p.is_dir()], None
        fd = open_dir(directory)
    except FileNotFoundError:
        return [], None
    except OSError as exc:
        return [], reason(exc)
    try:
        found = []
        for name in os.listdir(fd):
            with contextlib.suppress(OSError):
                if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    found.append(directory / name)
        return found, None
    except OSError as exc:
        return [], reason(exc)
    finally:
        os.close(fd)


def list_files(directory: Path, suffix: str) -> list[Path]:
    """Sorted `*<suffix>` of a directory. Shared: a link on the way raises UnsafeFile."""
    if not enabled():
        return sorted(directory.glob(f"*{suffix}")) if directory.is_dir() else []
    try:
        fd = open_dir(directory)
    except FileNotFoundError:
        return []
    try:
        return sorted(directory / n for n in os.listdir(fd) if n.endswith(suffix))
    finally:
        os.close(fd)


def quiet_files(directory: Path, suffix: str) -> list[Path]:
    """`list_files`, but a directory that cannot be listed is just empty (the index sync)."""
    try:
        return list_files(directory, suffix)
    except OSError:
        return []


# --- reading -----------------------------------------------------------------


def _explain(exc: OSError) -> str:
    if exc.errno == errno.ELOOP:
        return "ссылка вместо файла"
    if exc.errno in (errno.ENXIO, errno.EISDIR, errno.ENODEV):
        return "не обычный файл"
    if exc.errno in (errno.EACCES, errno.EPERM):
        return "нет доступа к файлу"
    return reason(exc)


def open_file(path: Path, flags: int, mode: int = SHARED_FILE_MODE) -> int:
    """A descriptor of a regular file below the root. A missing file stays FileNotFoundError."""
    parent = open_dir(path.parent, create=bool(flags & os.O_CREAT))
    try:
        fd = os.open(path.name, flags | _SAFE, mode, dir_fd=parent)
    except FileNotFoundError:
        raise FileNotFoundError(errno.ENOENT, "нет файла", path.name) from None
    except OSError as exc:
        raise UnsafeFile(exc.errno or 0, _explain(exc)) from None
    finally:
        os.close(parent)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafeFile(errno.EINVAL, "не обычный файл")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _size(limit: int) -> str:
    return f"{limit // 1024} КБ" if limit >= 1024 else f"{limit} Б"


def read_fd(fd: int, limit: int | None, offset: int = 0) -> bytes:
    """At most `limit` + 1 bytes are ever read: a sparse or growing file cannot eat the memory."""
    if limit is not None and os.fstat(fd).st_size - offset > limit:
        raise UnsafeFile(errno.EFBIG, f"файл больше {_size(limit)}")
    chunks: list[bytes] = []
    total = 0
    while True:
        want = _CHUNK if limit is None else min(_CHUNK, limit + 1 - total)
        chunk = os.pread(fd, want, offset + total) if want > 0 else b""
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if limit is not None and total > limit:
        raise UnsafeFile(errno.EFBIG, f"файл больше {_size(limit)}")
    return b"".join(chunks)


def writer_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        return str(uid)


def read_text_owner(
    path: Path, limit: int | None = None, errors: str = "strict"
) -> tuple[str, str | None]:
    """The text of a file and, in shared mode, the unix account that owns it (else None).

    Shared mode is the one reading path for records written by other accounts. The owner
    comes from the same descriptor that was read, so it cannot change in between.
    """
    if not enabled():
        return path.read_text(encoding="utf-8", errors=errors), None
    fd = open_file(path, os.O_RDONLY)
    try:
        owner = writer_name(os.fstat(fd).st_uid)
        return read_fd(fd, limit).decode("utf-8", errors), owner
    finally:
        os.close(fd)


def read_text(path: Path, limit: int | None = None, errors: str = "strict") -> str:
    return read_text_owner(path, limit, errors)[0]


@contextlib.contextmanager
def open_text(path: Path) -> Iterator[IO[str]]:
    """A text handle for line-by-line reading."""
    if not enabled():
        with path.open(encoding="utf-8") as handle:
            yield handle
        return
    with os.fdopen(open_file(path, os.O_RDONLY), encoding="utf-8") as handle:
        yield handle
