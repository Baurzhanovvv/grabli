"""Shared mode (`GRABLI_SHARED=1`): one store for several unix accounts of one group.

The facade over `shared_base` (switch, errors, root, umask), `shared_fs` and `shared_write`
(descriptor-based file operations), `shared_logs` (bounded log reading), `shared_daemon` and
`shared_cache`. SPEC 5.2 has the rules; without the switch every function is the plain call
it replaces.
"""

from __future__ import annotations

from .shared_base import (
    DIR_MODE,
    ENTRY_MAX_BYTES,
    RECORD_MODE,
    RUN_MODE,
    SHARED_FILE_MODE,
    LockBusy,
    SharedError,
    UnsafeFile,
    check_root,
    enabled,
    enter,
    outside_store,
    reason,
    root,
    safe_name,
)
from .shared_cache import cache_dir_for, ensure_cache, remove_sqlite
from .shared_daemon import (
    daemon_unusable,
    lock_fd,
    prepare_run,
    run_error,
    socket_mode,
    trusted_peer,
)
from .shared_fs import (
    ensure_dir,
    exists,
    file_mtime,
    is_file,
    list_files,
    open_text,
    quiet_files,
    read_text,
    read_text_owner,
    real_dir,
    subdirs,
    subdirs_checked,
    writer_name,
)
from .shared_logs import json_line, log_lines
from .shared_write import (
    append_text,
    atomic_write,
    exclusive_lock,
    move,
    replace_text,
    unlink,
    write_text,
)

__all__ = [
    "DIR_MODE",
    "ENTRY_MAX_BYTES",
    "RECORD_MODE",
    "RUN_MODE",
    "SHARED_FILE_MODE",
    "LockBusy",
    "SharedError",
    "UnsafeFile",
    "append_text",
    "atomic_write",
    "cache_dir_for",
    "check_root",
    "enabled",
    "daemon_unusable",
    "ensure_cache",
    "ensure_dir",
    "enter",
    "exclusive_lock",
    "exists",
    "file_mtime",
    "is_file",
    "json_line",
    "list_files",
    "lock_fd",
    "log_lines",
    "move",
    "open_text",
    "outside_store",
    "prepare_run",
    "quiet_files",
    "read_text",
    "read_text_owner",
    "real_dir",
    "replace_text",
    "reason",
    "remove_sqlite",
    "root",
    "run_error",
    "safe_name",
    "socket_mode",
    "subdirs",
    "subdirs_checked",
    "trusted_peer",
    "unlink",
    "write_text",
    "writer_name",
]
