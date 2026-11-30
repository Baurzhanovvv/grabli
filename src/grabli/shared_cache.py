"""Shared mode, derived data: never in the shared root, always in the account's own cache.

The sqlite indexes, the model and the rest of `cache/` are rebuilt from the records, so they
need no sharing, and a database or a model file that another account could write would be
code and data this account trusts. In shared mode they live in
`$XDG_CACHE_HOME/grabli/<hash of the real root path>/` (default `~/.cache`), 0700, made by
the account itself.
"""

from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path

from .shared_base import UnsafeFile, enabled

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def cache_dir_for(root: Path) -> Path:
    """Where the derived data of the store at `root` is kept."""
    if not enabled():
        return root / "cache"
    base = os.environ.get("XDG_CACHE_HOME", "")
    base_dir = Path(base) if base and os.path.isabs(base) else Path.home() / ".cache"
    digest = hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:16]
    return base_dir / "grabli" / digest


def ensure_cache(path: Path) -> None:
    """Make the cache directory: `mkdir -p` in plain mode; shared: 0700, ours, no link."""
    if not enabled():
        path.mkdir(parents=True, exist_ok=True)
        return
    for directory in reversed([path, *path.parents[:2]]):
        os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, _DIR)
    except OSError:
        raise UnsafeFile(errno.ENOTDIR, "кеш: вместо каталога ссылка или файл") from None
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise UnsafeFile(errno.EACCES, "кеш принадлежит другой учётке")
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def remove_sqlite(path: Path) -> None:
    """Delete a damaged database with its side files, to be rebuilt from the records."""
    for suffix in ("", "-journal", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
