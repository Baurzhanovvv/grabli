"""Semantic search, the light side: the client of the embedding daemon and the pure helpers.

The model lives in one separate process (`grabli semantic serve`, see `semantic_server`); the
MCP server and the CLI only talk to it through a unix socket. This module imports nothing
heavy, and every failure of the daemon reads as "there is no semantic search": the caller
falls back to the lexical one.

Protocol: one JSON object per line, in both directions. Requests carry `op`:
`search {query, limit, scope, namespace?}`, `neighbors {kind, id, k}`,
`neighbors_all {k, threshold, offset, limit, members?}` (the nearest documents of every
document, one page of documents per request; needs numpy in the daemon), `members {token,
add, reset?}` (collects, in chunks, the set of documents `neighbors_all` is confined to),
`status`.
A reply is `{"ok": true, ...}` or `{"ok": false, "error": <code>}`.
"""

from __future__ import annotations

import fcntl
import json
import os
import socket
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import shared

CONNECT_TIMEOUT = 0.2  # seconds: a live daemon accepts at once
REPLY_TIMEOUT = 2.0  # seconds for the whole reply
MAX_REQUEST = 64 * 1024  # bytes of one request line, without the newline
MAX_REPLY = 4 * 1024 * 1024
REQUEST_DEADLINE = 1.0  # seconds a connection has, in all, to deliver one request line
MAX_CONNECTIONS = 64  # open at once; more are closed at once
MAX_QUERY_CHARS = 2000  # the model reads about 512 tokens anyway
LIMIT_MAX = 50
POOL = 10  # candidates from each side before fusing: wider pools measured worse
SCOPES = ("journal", "state", "all")
KINDS = ("journal", "state")
RRF_K = 60

_VALUE_CHARS = 300  # a long value is cut before it is embedded
_TEXT_CHARS = 2000


class SemanticError(RuntimeError):
    """The daemon cannot start: a live one is running, the path is unusable, no model."""


def socket_path(root: Path) -> Path:
    return root / "run" / "semantic.sock"


def lock_path(root: Path) -> Path:
    """Held with `flock` for the whole life of the daemon: who has it, is the daemon."""
    return root / "run" / "semantic.lock"


def state_path(root: Path) -> Path:
    return root / "run" / "semantic.state"


def daemon_state(root: Path) -> str:
    """Why there is no answer: `down` (no daemon), `loading` (it holds the lock, no socket
    yet) or `busy` (it holds the lock and has not said what it is doing)."""
    try:
        fd = shared.lock_fd(lock_path(root))
    except OSError:
        return "down"
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            said = shared.read_text(state_path(root), 64).strip()
        except (OSError, UnicodeDecodeError):
            said = ""
        return "loading" if said == "loading" else "busy"
    except OSError:
        return "down"
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return "down"
    finally:
        os.close(fd)


def _lines(sock: socket.socket, deadline: float) -> bytes | None:
    """Everything up to the first newline, or None when the time or the size runs out."""
    buffer = b""
    while b"\n" not in buffer:
        left = deadline - time.monotonic()
        if left <= 0 or len(buffer) > MAX_REPLY:
            return None
        sock.settimeout(left)
        chunk = sock.recv(65536)
        if not chunk:
            return buffer or None  # closed: a reply without a newline still counts
        buffer += chunk
    return buffer.split(b"\n", 1)[0]


def request(
    root: Path,
    payload: dict[str, Any],
    *,
    connect_timeout: float = CONNECT_TIMEOUT,
    reply_timeout: float = REPLY_TIMEOUT,
) -> dict[str, Any] | None:
    """The daemon's reply (also an `ok: false` one), or None on any failure at all."""
    try:
        line = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(connect_timeout)
            sock.connect(str(socket_path(root)))
            if not shared.trusted_peer(sock):
                return None  # not the account that runs the daemon: as if there were none
            deadline = time.monotonic() + reply_timeout
            sock.settimeout(reply_timeout)
            sock.sendall(line)
            raw = _lines(sock, deadline)
        reply = json.loads(raw) if raw else None
    except (OSError, ValueError, RecursionError, TypeError):
        return None
    return reply if isinstance(reply, dict) else None


def _results(reply: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    if reply is None or reply.get("ok") is not True:
        return None
    found = reply.get("results")
    if not isinstance(found, list) or not all(isinstance(item, dict) for item in found):
        return None
    return found


def search(
    root: Path,
    query: str,
    *,
    scope: str,
    limit: int = POOL,
    namespace: str | None = None,
    **timeouts: float,
) -> list[dict[str, Any]] | None:
    """Documents nearest in meaning, best first; None when there is no semantic search."""
    payload: dict[str, Any] = {
        "op": "search",
        "query": query[:MAX_QUERY_CHARS],
        "limit": limit,
        "scope": scope,
    }
    if namespace:
        payload["namespace"] = namespace
    return _results(request(root, payload, **timeouts))


def neighbors(
    root: Path, kind: str, doc_id: str, k: int = 5, **timeouts: float
) -> list[dict[str, Any]] | None:
    """The k documents closest in meaning to an indexed one (itself excluded)."""
    payload = {"op": "neighbors", "kind": kind, "id": doc_id, "k": k}
    return _results(request(root, payload, **timeouts))


def rrf(rankings: list[list[str]], k: int = RRF_K) -> list[tuple[str, float]]:
    """Reciprocal rank fusion: best first, ties in order of first appearance."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for place, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1 / (k + place)
    return sorted(scores.items(), key=lambda pair: pair[1], reverse=True)


def flatten(value: dict[str, Any], max_value_chars: int | None = None) -> Iterator[str]:
    """`path: value` for every scalar of a state value, in document order. Not recursive."""
    stack: list[tuple[str, Any]] = [("", value)]
    while stack:
        path, node = stack.pop()
        if isinstance(node, dict):
            children = [
                (f"{path}.{name}" if path else str(name), child) for name, child in node.items()
            ]
        elif isinstance(node, list):
            children = [(f"{path}[{i}]", child) for i, child in enumerate(node)]
        else:
            if node is None:
                continue
            text = str(node).strip()
            if max_value_chars is not None and len(text) > max_value_chars:
                text = text[:max_value_chars] + "…"
            yield f"{path}: {text}"
            continue
        stack.extend(reversed(children))


def state_text(namespace: str, key: str, value: dict[str, Any]) -> str:
    """What a state record is embedded as: its address, then `path: value` lines."""
    lines = [f"{namespace}/{key}", *flatten(value, _VALUE_CHARS)]
    return "\n".join(lines)[:_TEXT_CHARS]
