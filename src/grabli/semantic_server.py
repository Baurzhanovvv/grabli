"""The embedding daemon: one process holds the model, every MCP server asks it over a socket.

`grabli semantic serve` runs it. `GRABLI_HOME/run/semantic.lock` is held with `flock` for the
whole life of the process: whoever holds it is the daemon, and the socket
(`run/semantic.sock`, directory 0700, socket 0600) is only touched under it. The socket is
bound after the model and the index are ready, so until then a client is refused at once
instead of waiting. Connections are read without blocking and requests are answered one at
a time. The protocol is in `semantic.py`. A bad request gets an `ok: false` reply.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import resource
import selectors
import socket
import stat
import sys
import threading
import time
import traceback
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .semantic import (
    KINDS,
    LIMIT_MAX,
    MAX_CONNECTIONS,
    MAX_QUERY_CHARS,
    MAX_REQUEST,
    REQUEST_DEADLINE,
    SCOPES,
    SemanticError,
    lock_path,
    socket_path,
    state_path,
)
from .semantic_index import Embedder, Interrupted, VectorIndex
from .semantic_pairs import PAGE_MAX, Pairs
from .state_checks import NAMESPACE_RE
from .store import Store

_BACKLOG = 64
LOCK_WAIT = 1.0  # seconds `acquire` keeps trying: a `status` probe holds the lock for a moment
_PATH_MAX = 103  # sun_path is 104 bytes on macOS, 108 on Linux; stay under both
_SEND_TIMEOUT = 0.5
_LOCK_RETRY = 0.05
_POLL = 0.2  # how often the loop looks at the stop flag and at the deadlines


_TOKEN_RE = re.compile(r"^[a-z0-9]{1,64}$")
MEMBERS_MAX = 20000  # documents of one set; one request carries at most as many
MEMBER_SETS = 4  # sets kept at once
_WAITING_PASSES = 8


class _Bad(Exception):
    """A request the daemon refuses; `code` goes into the reply."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _error(code: str) -> dict[str, Any]:
    return {"ok": False, "error": code}


def _limit(request: dict[str, Any], name: str, default: int) -> int:
    value = request.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= LIMIT_MAX:
        raise _Bad(f"bad_{name}")
    return value


def _item(kind: str, ident: str, namespace: str | None, score: float) -> dict[str, Any]:
    item: dict[str, Any] = {"kind": kind, "id": ident, "score": round(score, 6)}
    if namespace is not None:
        item["namespace"] = namespace
        item["key"] = ident[len(namespace) + 1 :]
    return item


def _peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS, KB on Linux
    return round(peak / 1e6 if sys.platform == "darwin" else peak / 1024, 1)


@dataclass
class _Conn:
    """A client connection that has not yet delivered its request line."""

    deadline: float
    buffer: bytearray = field(default_factory=bytearray)
    discard: bool = False  # answered `too_large`; the rest is read and dropped until it ends


class Daemon:
    def __init__(
        self,
        store: Store,
        make_embedder: Callable[[], Embedder],
        *,
        path: Path | None = None,
        request_deadline: float = REQUEST_DEADLINE,
        max_connections: int = MAX_CONNECTIONS,
        lock_wait: float = LOCK_WAIT,
    ) -> None:
        self.store = store
        self.make_embedder = make_embedder
        self.path = path or socket_path(store.root)
        self.lock = self.path.parent / lock_path(store.root).name
        self.state = self.path.parent / state_path(store.root).name
        self.request_deadline = request_deadline
        self.max_connections = max_connections
        self.lock_wait = lock_wait
        self.ready = threading.Event()  # set when the socket listens: model loaded, index built
        self._stop = threading.Event()
        self._lock_fd: int | None = None
        self._server: socket.socket | None = None
        self._inode: int | None = None
        self._index: VectorIndex | None = None
        self._pairs: Pairs | None = None
        self._members: OrderedDict[str, set[str]] = OrderedDict()
        self._embedder: Embedder | None = None
        self._started = time.monotonic()

    # --- lock and socket ---------------------------------------------------

    def acquire(self) -> None:
        """Become the daemon or raise. Never touches a socket that is not ours to touch."""
        if len(os.fsencode(self.path)) > _PATH_MAX:
            raise SemanticError(f"путь сокета длиннее {_PATH_MAX} байт: сократи GRABLI_HOME")
        run = self.path.parent
        try:
            run.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(run, 0o700)
            fd = os.open(self.lock, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise SemanticError(f"каталог {run.name}/ недоступен: {exc.strerror}") from exc
        if not self._take(fd):
            os.close(fd)
            raise SemanticError("демон уже запущен: второй не нужен")
        self._lock_fd = fd
        try:
            self._refuse_foreign_file()
            self.state.write_text("loading\n", encoding="utf-8")
        except BaseException:
            self.close()
            raise

    def _take(self, fd: int) -> bool:
        """The lock, or False after `lock_wait`: a status probe may hold it for a moment."""
        deadline = time.monotonic() + self.lock_wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(_LOCK_RETRY)

    def _refuse_foreign_file(self) -> None:
        try:
            mode = self.path.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(mode):
            raise SemanticError(f"{self.path.name} есть, но это не сокет: не трогаю")

    def _listen(self) -> None:
        """Bind the socket; under the lock any socket at the path is a dead daemon's."""
        self._refuse_foreign_file()
        self.path.unlink(missing_ok=True)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        previous = os.umask(0o177)
        try:
            server.bind(str(self.path))
        except OSError as exc:
            server.close()
            raise SemanticError(f"сокет не открыт: {exc.strerror}") from exc
        finally:
            os.umask(previous)
        self._inode = self.path.lstat().st_ino
        os.chmod(self.path, 0o600)
        server.listen(_BACKLOG)
        server.setblocking(False)
        self._server = server

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        """Release everything, the lock last: until then nobody else may start."""
        if self._server is not None:
            self._server.close()
            self._server = None
        try:
            if self._inode is not None and self.path.lstat().st_ino == self._inode:
                self.path.unlink()  # only our own socket, never one a successor has bound
        except OSError:
            pass
        self._inode = None
        if self._index is not None:
            self._index.close()
            self._index = None
        if self._lock_fd is not None:
            self.state.unlink(missing_ok=True)
            os.close(self._lock_fd)
            self._lock_fd = None

    # --- life --------------------------------------------------------------

    def serve_forever(self) -> None:
        if self._lock_fd is None:
            self.acquire()  # before the model: a second daemon must fail without the 1.5 GB
        try:
            self._embedder = self.make_embedder()
            if self._stop.is_set():
                return  # asked to stop while the model loaded: no socket, the lock goes in close()
            self._index = VectorIndex(self.store, self._embedder)
            self._sync()
            if self._stop.is_set():
                return
            self._listen()
            self.state.write_text("ready\n", encoding="utf-8")
            self.ready.set()
            self._loop()
        finally:
            self.close()

    def _loop(self) -> None:
        assert self._server is not None
        selector = selectors.DefaultSelector()
        selector.register(self._server, selectors.EVENT_READ, None)
        try:
            while not self._stop.is_set():
                for key, _ in selector.select(_POLL):
                    if key.data is None:
                        self._accept_all(selector)
                    else:
                        self._on_readable(selector, key.fileobj, key.data)
                self._read_waiting(selector)
                self._expire(selector)
        finally:
            for key in list(selector.get_map().values()):
                if key.data is not None:
                    key.fileobj.close()
            selector.close()

    def _accept_all(self, selector: selectors.BaseSelector) -> None:
        assert self._server is not None
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:  # nothing more to accept (or out of descriptors): next round
                return
            if len(selector.get_map()) > self.max_connections:  # the listener is one of them
                conn.close()
                continue
            conn.setblocking(False)
            deadline = time.monotonic() + self.request_deadline
            selector.register(conn, selectors.EVENT_READ, _Conn(deadline))

    @staticmethod
    def _drop(selector: selectors.BaseSelector, conn: socket.socket) -> None:
        selector.unregister(conn)
        conn.close()

    def _read_waiting(self, selector: selectors.BaseSelector) -> None:
        """Whatever a client has already sent is read before any deadline is looked at: a request
        that waited in a buffer while the daemon was busy with another one is not late."""
        for _ in range(
            _WAITING_PASSES
        ):  # bounded: a client that never stops sending is not waited on
            ready = [key for key, _ in selector.select(0) if key.data is not None]
            if not ready:
                return
            for key in ready:
                if key.fileobj.fileno() != -1 and key.fileobj in selector.get_map():
                    self._on_readable(selector, key.fileobj, key.data)

    def _expire(self, selector: selectors.BaseSelector) -> None:
        now = time.monotonic()
        for key in list(selector.get_map().values()):
            if key.data is not None and key.data.deadline <= now:
                self._drop(selector, key.fileobj)

    def _sync(self) -> bool:
        assert self._index is not None
        try:
            self._index.sync(self._stop.is_set)
        except Interrupted:
            return False
        except Exception:  # a failing disk or model must not take the daemon down
            traceback.print_exc(file=sys.stderr)
            return False
        return True

    # --- one connection ----------------------------------------------------

    def _on_readable(
        self, selector: selectors.BaseSelector, conn: socket.socket, state: _Conn
    ) -> None:
        try:
            chunk = conn.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._drop(selector, conn)
            return
        if not chunk:  # the client closed its side: what came is all there will be
            if not state.discard and state.buffer.strip():
                self._send(conn, self.handle(bytes(state.buffer)))
            self._drop(selector, conn)
            return
        if state.discard:
            return
        state.buffer += chunk
        newline = state.buffer.find(b"\n")
        line = bytes(state.buffer[:newline]) if newline >= 0 else None
        too_big = len(state.buffer) > MAX_REQUEST if line is None else len(line) > MAX_REQUEST
        if too_big:
            self._send(conn, _error("too_large"))
            state.discard, state.buffer = True, bytearray()  # keep reading so the reply survives
        elif line is not None:
            if line.strip():
                self._send(conn, self.handle(line))
            self._drop(selector, conn)

    @staticmethod
    def _send(conn: socket.socket, reply: dict[str, Any]) -> None:
        try:
            conn.settimeout(_SEND_TIMEOUT)  # a reply is small: it fits the socket buffer
            conn.sendall(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
            conn.setblocking(False)
        except OSError:
            pass  # the client left; nothing to tell it

    # --- requests ----------------------------------------------------------

    def handle(self, raw: bytes) -> dict[str, Any]:
        try:
            request = json.loads(raw)
        except (ValueError, RecursionError):
            return _error("bad_json")
        if not isinstance(request, dict):
            return _error("bad_request")
        operations = {
            "search": self._search,
            "neighbors": self._neighbors,
            "neighbors_all": self._neighbors_all,
            "members": self._members_op,
            "status": self._status,
        }
        name = request.get("op")
        operation = operations.get(name) if isinstance(name, str) else None
        if operation is None:
            return _error("unknown_op")
        try:
            return operation(request)
        except _Bad as exc:
            return _error(exc.code)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return _error("internal")

    def _search(self, request: dict[str, Any]) -> dict[str, Any]:
        query = request.get("query")
        if not isinstance(query, str) or not query.strip():
            raise _Bad("bad_query")
        scope = request.get("scope", "all")
        if scope not in SCOPES:
            raise _Bad("bad_scope")
        namespace = request.get("namespace")
        if namespace is not None and not (
            isinstance(namespace, str) and NAMESPACE_RE.fullmatch(namespace)
        ):
            raise _Bad("bad_namespace")
        limit = _limit(request, "limit", 10)
        assert self._index is not None and self._embedder is not None
        self._sync()
        vector = self._embedder.query(query.strip()[:MAX_QUERY_CHARS])
        found = self._index.search(vector, scope, namespace, limit)
        return {"ok": True, "results": [_item(*row) for row in found]}

    def _neighbors(self, request: dict[str, Any]) -> dict[str, Any]:
        kind, ident = request.get("kind"), request.get("id")
        if kind not in KINDS:
            raise _Bad("bad_kind")
        if not isinstance(ident, str) or not ident or len(ident) > 400:
            raise _Bad("bad_id")
        k = _limit(request, "k", 5)
        assert self._index is not None
        self._sync()
        found = self._index.neighbors(kind, ident, k)
        if found is None:
            return _error("unknown_document")
        return {"ok": True, "results": [_item(*row) for row in found]}

    def _members_op(self, request: dict[str, Any]) -> dict[str, Any]:
        """Collect a set of documents under a token, in chunks, for `neighbors_all`."""
        token, add = request.get("token"), request.get("add", [])
        if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
            raise _Bad("bad_token")
        if not isinstance(add, list) or len(add) > MEMBERS_MAX:
            raise _Bad("bad_add")
        keys: set[str] = set()
        for item in add:
            ok = isinstance(item, list) and len(item) == 2 and item[0] in KINDS
            if not ok or not isinstance(item[1], str) or not 0 < len(item[1]) <= 400:
                raise _Bad("bad_add")
            keys.add(f"{item[0]}:{item[1]}")
        if request.get("reset") is True or token not in self._members:
            self._members[token] = set()
        self._members.move_to_end(token)
        while len(self._members) > MEMBER_SETS:
            self._members.popitem(last=False)  # the oldest set goes
        have = self._members[token]
        if len(have | keys) > MEMBERS_MAX:
            del self._members[token]
            raise _Bad("too_many")
        have |= keys
        return {"ok": True, "count": len(have)}

    def _neighbors_all(self, request: dict[str, Any]) -> dict[str, Any]:
        k = _limit(request, "k", 3)
        threshold = request.get("threshold", 0.0)
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, int | float)
            or not -1.0 <= threshold <= 1.0
        ):
            raise _Bad("bad_threshold")
        offset = request.get("offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise _Bad("bad_offset")
        limit = request.get("limit", PAGE_MAX)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= PAGE_MAX:
            raise _Bad("bad_limit")
        token = request.get("members")
        members = None
        if token is not None:
            members = self._members.get(token) if isinstance(token, str) else None
            if members is None:
                return _error("unknown_members")  # never sent, or pushed out by newer sets
        assert self._index is not None
        self._sync()
        if self._pairs is None or self._pairs.index is not self._index:
            self._pairs = Pairs(self._index)
        try:
            pairs, following, total = self._pairs.page(k, float(threshold), offset, limit, members)
        except ImportError:
            return _error("no_numpy")
        return {
            "ok": True,
            "pairs": pairs,
            "next": following,
            "total": total,
            "version": self._index.generation,
        }

    def _status(self, _: dict[str, Any]) -> dict[str, Any]:
        assert self._index is not None and self._embedder is not None
        synced = self._index.synced_at
        return {
            "ok": True,
            "pid": os.getpid(),
            "model": self._embedder.name,
            "docs": self._index.counts(),
            "skipped": len(self._index.skipped),
            "uptime_s": round(time.monotonic() - self._started),
            "synced_at": datetime.fromtimestamp(synced, UTC).isoformat(timespec="seconds")
            if synced
            else None,
            "peak_rss_mb": _peak_rss_mb(),
        }
