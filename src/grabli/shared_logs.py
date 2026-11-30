"""Shared mode, logs and untrusted lines: read the tail, drop what is too long, parse safely.

A log is appended to by every account and nobody owns its content, so a reader takes only the
last `LOG_TAIL_BYTES` and ignores lines over `LOG_LINE_MAX` (a sparse 600 MB file is a few
megabytes of one dropped line). Plain mode reads the whole file, as it always did.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .shared_base import LOG_LINE_MAX, LOG_TAIL_BYTES, enabled
from .shared_fs import open_file, read_fd


def log_lines(path: Path, errors: str = "replace") -> list[str]:
    """Lines of a log: all of them in plain mode, the tail's whole lines in shared mode."""
    if not enabled():
        return path.read_text(encoding="utf-8", errors=errors).splitlines()
    fd = open_file(path, os.O_RDONLY)
    try:
        start = max(0, os.fstat(fd).st_size - LOG_TAIL_BYTES)
        data = read_fd(fd, None, start)[:LOG_TAIL_BYTES]
    finally:
        os.close(fd)
    raw = data.split(b"\n")
    if start:
        raw = raw[1:]  # the first line was cut in the middle
    lines = []
    for chunk in raw:
        if len(chunk) > LOG_LINE_MAX:
            continue
        try:
            lines.append(chunk.decode("utf-8", errors))
        except UnicodeDecodeError:
            continue
    return lines


def json_line(line: str) -> dict[str, Any] | None:
    """A JSON object from a log line, or None for anything else (nesting bombs included)."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None
