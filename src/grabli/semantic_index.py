"""Vector index of the journal and the state. Lives in the daemon process only.

Vectors and a `document -> fingerprint` table sit in `cache/semantic.sqlite`, a disposable
cache like the FTS one. `sync` keeps it equal to the files: a group of files (the journal,
one state namespace) is re-read only when its stat signature changed, and a document is
embedded again only when its fingerprint changed. No numpy here: a dot product over a few
thousand 384-float vectors is milliseconds, and the tests need no model or array library.
"""

from __future__ import annotations

import hashlib
import heapq
import math
import sqlite3
import time
from array import array
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from .semantic import state_text
from .state import State
from .store import Store

SCHEMA_VERSION = 2
BATCH = 16
_TEXT_CHARS = 8000  # past this the model only sees the cut-off anyway

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE docs (
    doc TEXT PRIMARY KEY, kind TEXT NOT NULL, ident TEXT NOT NULL, namespace TEXT,
    fingerprint TEXT NOT NULL, expires REAL, vector BLOB NOT NULL
);
CREATE TABLE groups (name TEXT PRIMARY KEY, signature TEXT NOT NULL);
CREATE TABLE skipped (doc TEXT PRIMARY KEY, fingerprint TEXT NOT NULL);
"""
_PROBE = "проверка модели"  # embedded to tell a document the model chokes on from a dead model


class Interrupted(Exception):
    """The daemon was asked to stop while the index was being built."""


class Embedder(Protocol):
    name: str  # identifies the model: a different one invalidates the whole index

    def passages(self, texts: list[str]) -> list[list[float]]: ...

    def query(self, text: str) -> list[float]: ...


@dataclass(frozen=True)
class Doc:
    kind: str  # "journal" | "state"
    ident: str  # entry id, or "namespace/key"
    namespace: str | None
    fingerprint: str
    expires: float | None
    vector: array


@dataclass(frozen=True)
class Source:
    """A document as found in the files, before it is embedded."""

    kind: str
    ident: str
    namespace: str | None
    text: str
    expires: float | None = None


def _unit(vector: Iterable[float]) -> array:
    values = array("f", vector)
    norm = math.sqrt(math.sumprod(values, values))
    return array("f", (v / norm for v in values)) if norm else values


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _signature(paths: Iterable[Path]) -> str:
    """Name, size, mtime, inode and ctime of every file: cheap to take, moves with every rewrite."""
    digest = hashlib.sha256()
    for path in sorted(paths):
        try:
            stat = path.stat()
        except OSError:
            continue
        # The inode and ctime catch a rewrite of the same length with the same mtime: every
        # atomic replace brings a new inode, and an in-place write moves ctime.
        digest.update(
            f"{path.name}\0{stat.st_size}\0{stat.st_mtime_ns}\0{stat.st_ino}\0{stat.st_ctime_ns}\n".encode()
        )
    return digest.hexdigest()


class VectorIndex:
    def __init__(self, store: Store, embedder: Embedder) -> None:
        self.store = store
        self.embedder = embedder
        self.path = store.cache_dir / "semantic.sqlite"
        self.memory: dict[str, Doc] = {}
        self.generation = 0  # grows with every change of `memory`; caches of it key on this
        self.skipped: dict[str, str] = {}  # document -> fingerprint the model failed on
        self.synced_at: float | None = None
        self._stop: Callable[[], bool] = lambda: False
        try:
            self._open()
        except (sqlite3.DatabaseError, ValueError):
            self.close()  # damaged, or a vector does not decode: rebuilt from the files
            for suffix in ("", "-journal", "-wal", "-shm"):
                self.path.with_name(self.path.name + suffix).unlink(missing_ok=True)
            self._open()

    # --- storage -----------------------------------------------------------

    def _open(self) -> None:
        self.store.cache_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        if self.db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            self.db.executescript(
                "DROP TABLE IF EXISTS meta; DROP TABLE IF EXISTS docs; DROP TABLE IF EXISTS groups;"
                "DROP TABLE IF EXISTS skipped;"
                + _SCHEMA
                + f"PRAGMA user_version = {SCHEMA_VERSION};"
            )
        stored = self.db.execute("SELECT value FROM meta WHERE key = 'model'").fetchone()
        if stored is None or stored[0] != self.embedder.name:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("DELETE FROM docs")
            self.db.execute("DELETE FROM groups")
            self.db.execute("DELETE FROM skipped")
            self.db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('model', ?)", (self.embedder.name,)
            )
            self.db.execute("COMMIT")
        self.memory = {}
        self.skipped = dict(self.db.execute("SELECT doc, fingerprint FROM skipped").fetchall())
        rows = self.db.execute(
            "SELECT doc, kind, ident, namespace, fingerprint, expires, vector FROM docs"
        )
        for doc, kind, ident, namespace, fingerprint, expires, blob in rows:
            vector = array("f")
            vector.frombytes(blob)  # ValueError when the length is not a multiple of 4
            if self.memory and len(vector) != len(next(iter(self.memory.values())).vector):
                raise ValueError("vectors of different sizes in the cache")
            self.memory[doc] = Doc(kind, ident, namespace, fingerprint, expires, vector)
        self.generation += 1

    def close(self) -> None:
        db = getattr(self, "db", None)
        if db is not None:
            db.close()
            self.db = None

    # --- sync --------------------------------------------------------------

    def sync(self, stop: Callable[[], bool] | None = None) -> None:
        """Bring the index level with the files. Raises on a failing embedder or disk.

        A failing group does not stop the others; the first failure is raised at the end.
        `stop` is looked at between batches: a true answer raises `Interrupted`.
        """
        self._stop = stop or (lambda: False)
        self._purge_expired()
        state = State(self.store)
        namespaces = state.namespaces()
        groups: list[tuple[str, Iterable[Path], Callable[[], list[Source]]]] = [
            ("journal", self.store.entries_dir.glob("*.md"), self._journal_sources)
        ]
        groups += [
            (
                f"state:{ns}",
                (state.root / ns).glob("*.json"),
                self._state_sources(state, ns),
            )
            for ns in namespaces
        ]
        errors: list[Exception] = []
        for name, files, load in groups:
            try:
                self._sync_group(name, files, load)
            except Interrupted:
                raise
            except Exception as exc:  # the other groups still get their turn
                errors.append(exc)
        known = {f"state:{name}" for name in namespaces}
        rows = self.db.execute("SELECT name FROM groups WHERE name LIKE 'state:%'").fetchall()
        for (name,) in rows:
            if name not in known:  # the namespace directory is gone
                self._write(self._gone(name.partition(":")[2]), {}, {}, name, None)
        self.synced_at = time.time()
        if errors:
            raise errors[0]

    def _purge_expired(self) -> None:
        now = time.time()
        dead = [doc for doc, d in self.memory.items() if d.expires is not None and d.expires <= now]
        if dead:
            self._write(dead, {}, {})

    def _journal_sources(self) -> list[Source]:
        entries, _ = self.store.load()
        return [
            Source("journal", e.id, None, f"{e.title}\n{e.body}"[:_TEXT_CHARS])
            for e in entries
            if e.superseded_by is None
        ]

    @staticmethod
    def _state_sources(state: State, namespace: str) -> Callable[[], list[Source]]:
        def load() -> list[Source]:
            records, _ = state.list(namespace)  # live records only; broken files are skipped
            return [
                Source(
                    "state",
                    f"{namespace}/{r.key}",
                    namespace,
                    state_text(namespace, r.key, r.value),
                    r.expires.timestamp() if r.expires else None,
                )
                for r in records
            ]

        return load

    def _gone(self, namespace: str) -> list[str]:
        return [doc for doc, d in self.memory.items() if d.namespace == namespace]

    def _sync_group(
        self, name: str, files: Iterable[Path], load: Callable[[], list[Source]]
    ) -> None:
        signature = _signature(files)  # before the read: a change during it is seen next time
        row = self.db.execute("SELECT signature FROM groups WHERE name = ?", (name,)).fetchone()
        if row is not None and row[0] == signature:
            return
        sources = {f"{s.kind}:{s.ident}": s for s in load()}
        prints = {doc: _fingerprint(s.text) for doc, s in sources.items()}
        kind, _, namespace = name.partition(":")
        prefix = "journal:" if kind == "journal" else f"state:{namespace}/"
        mine = {
            doc: d
            for doc, d in self.memory.items()
            if d.kind == kind and (kind == "journal" or d.namespace == namespace)
        }
        failed_before = {doc for doc, fp in prints.items() if self.skipped.get(doc) == fp}
        stale = [doc for doc in mine if doc not in sources or doc in failed_before]
        fresh = {
            doc: s
            for doc, s in sources.items()
            if doc not in failed_before
            and (doc not in mine or mine[doc].fingerprint != prints[doc])
        }
        moved = {
            doc: s.expires
            for doc, s in sources.items()
            if doc in mine
            and doc not in fresh
            and doc not in failed_before
            and mine[doc].expires != s.expires
        }
        forget = [
            doc
            for doc, fp in self.skipped.items()
            if doc.startswith(prefix) and prints.get(doc) != fp
        ]
        self._write(stale, {}, moved, forget=forget)
        self._embed(fresh)
        self._write([], {}, {}, name, signature)

    def _embed(self, fresh: dict[str, Source]) -> None:
        """Embed and store batch by batch, so progress survives a failure further on."""
        docs = list(fresh)
        for start in range(0, len(docs), BATCH):
            if self._stop():
                raise Interrupted
            batch = docs[start : start + BATCH]
            done, failed = self._embed_batch(batch, fresh)
            if failed and not self._model_alive():
                raise RuntimeError("the embedder is failing, not just on one document")
            self._write(
                [],
                {doc: (fresh[doc], vector) for doc, vector in done.items()},
                {},
                skip={doc: _fingerprint(fresh[doc].text) for doc in failed},
            )

    def _embed_batch(
        self, batch: list[str], fresh: dict[str, Source]
    ) -> tuple[dict[str, array], list[str]]:
        """(vectors, documents the model failed on). A failing batch is retried one by one."""
        try:
            return self._embed_texts(batch, fresh), []
        except Exception:
            if len(batch) == 1:
                return {}, batch
        done: dict[str, array] = {}
        failed: list[str] = []
        for doc in batch:
            try:
                done.update(self._embed_texts([doc], fresh))
            except Exception:
                failed.append(doc)
        return done, failed

    def _embed_texts(self, docs: list[str], fresh: dict[str, Source]) -> dict[str, array]:
        vectors = self.embedder.passages([fresh[doc].text for doc in docs])
        if len(vectors) != len(docs):
            raise RuntimeError("the embedder returned a wrong number of vectors")
        return {doc: _unit(vector) for doc, vector in zip(docs, vectors, strict=True)}

    def _model_alive(self) -> bool:
        try:
            self.embedder.passages([_PROBE])
        except Exception:
            return False
        return True

    def _write(
        self,
        stale: list[str],
        upserts: dict[str, tuple[Source, array]],
        moved: dict[str, float | None],
        group: str | None = None,
        signature: str | None = None,
        *,
        skip: dict[str, str] | None = None,
        forget: list[str] | None = None,
    ) -> None:
        """One transaction: drop, upsert, re-date, remember the group. Memory follows the commit.

        A group with no signature is forgotten. `generation` grows only if memory changed.
        """
        self._commit(stale, upserts, moved, group, signature, skip or {}, forget or [])
        changed = bool(upserts or moved) or any(doc in self.memory for doc in stale)
        for doc in stale:
            self.memory.pop(doc, None)
        for doc, (source, vector) in upserts.items():
            fingerprint = _fingerprint(source.text)
            self.memory[doc] = Doc(
                source.kind, source.ident, source.namespace, fingerprint, source.expires, vector
            )
        for doc, expires in moved.items():
            self.memory[doc] = replace(self.memory[doc], expires=expires)
        if changed:
            self.generation += 1
        for doc in forget or []:
            self.skipped.pop(doc, None)
        self.skipped.update(skip or {})

    def _commit(
        self,
        stale: list[str],
        upserts: dict[str, tuple[Source, array]],
        moved: dict[str, float | None],
        group: str | None,
        signature: str | None,
        skip: dict[str, str],
        forget: list[str],
    ) -> None:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for doc in stale:
                self.db.execute("DELETE FROM docs WHERE doc = ?", (doc,))
            for doc, (source, vector) in upserts.items():
                self.db.execute(
                    "INSERT OR REPLACE INTO docs VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        doc,
                        source.kind,
                        source.ident,
                        source.namespace,
                        _fingerprint(source.text),
                        source.expires,
                        vector.tobytes(),
                    ),
                )
            for doc, expires in moved.items():
                self.db.execute("UPDATE docs SET expires = ? WHERE doc = ?", (expires, doc))
            for doc in forget:
                self.db.execute("DELETE FROM skipped WHERE doc = ?", (doc,))
            for doc, fingerprint in skip.items():
                self.db.execute("INSERT OR REPLACE INTO skipped VALUES (?, ?)", (doc, fingerprint))
            if group is not None and signature is not None:
                self.db.execute("INSERT OR REPLACE INTO groups VALUES (?, ?)", (group, signature))
            elif group is not None:
                self.db.execute("DELETE FROM groups WHERE name = ?", (group,))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    # --- queries -----------------------------------------------------------

    def search(
        self, vector: list[float], scope: str, namespace: str | None, limit: int
    ) -> list[tuple[str, str, str | None, float]]:
        """(kind, ident, namespace, cosine) of the nearest documents, best first.

        `namespace` narrows the state documents only; journal documents have none.
        """
        query = _unit(vector)
        scored = (
            (math.sumprod(query, d.vector), doc)
            for doc, d in self.memory.items()
            if (scope == "all" or d.kind == scope)
            and not (namespace and d.kind == "state" and d.namespace != namespace)
        )
        return [self._row(doc, score) for score, doc in heapq.nlargest(limit, scored)]

    def neighbors(
        self, kind: str, ident: str, k: int
    ) -> list[tuple[str, str, str | None, float]] | None:
        """Nearest documents to an indexed one, any kind; None when it is not indexed."""
        base = self.memory.get(f"{kind}:{ident}")
        if base is None:
            return None
        scored = (
            (math.sumprod(base.vector, d.vector), doc)
            for doc, d in self.memory.items()
            if doc != f"{kind}:{ident}"
        )
        return [self._row(doc, score) for score, doc in heapq.nlargest(k, scored)]

    def _row(self, doc: str, score: float) -> tuple[str, str, str | None, float]:
        d = self.memory[doc]
        return d.kind, d.ident, d.namespace, score

    def counts(self) -> dict[str, int]:
        counts = {"journal": 0, "state": 0}
        for d in self.memory.values():
            counts[d.kind] += 1
        return counts
