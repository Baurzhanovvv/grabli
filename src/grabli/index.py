"""Lexical search over entries: SQLite FTS5 with BM25.

The index is a disposable cache. Every open re-syncs it against the entry
files by content fingerprint, so manual edits and `git pull` are picked up.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, dataclass, replace

import snowballstemmer

from . import semantic
from .models import Entry, dump
from .semantic import POOL, rrf
from .store import Store

SCHEMA_VERSION = 2
_MAX_TOKENS = 24
_PREFIX_MIN = 4
_SNIPPET_CHARS = 180
_CYRILLIC = re.compile(r"[а-я]")
_RUSSIAN = snowballstemmer.stemmer("russian")

_SCHEMA = """
CREATE TABLE meta (
    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
    project TEXT, stack TEXT NOT NULL, superseded INTEGER NOT NULL, body TEXT NOT NULL,
    reviewed INTEGER NOT NULL
);
CREATE VIRTUAL TABLE fts USING fts5(
    id UNINDEXED, title, tags, body, tokenize = 'unicode61 remove_diacritics 2'
);
"""


@dataclass(frozen=True)
class Hit:
    id: str
    kind: str
    title: str
    project: str | None
    stack: list[str]
    score: float
    snippet: str
    reviewed: bool = True  # False: written without a human, see Entry.reviewed

    def card(self) -> dict:
        return asdict(self)


def normalize(text: str) -> str:
    """Fold case and ё/е, which unicode61 keeps apart."""
    return text.lower().replace("ё", "е")


def tokens(query: str) -> list[str]:
    """Query terms. Russian words are reduced to stems so inflected forms match by prefix."""
    found = []
    for token in re.findall(r"\w+", normalize(query)):
        if _CYRILLIC.search(token):
            token = _RUSSIAN.stemWord(token)
        if len(token) >= 2:
            found.append(token)
    return list(dict.fromkeys(found))[:_MAX_TOKENS]


def _match_expression(terms: list[str]) -> str:
    # Stems always match as prefixes. Latin terms do so only when long enough,
    # which keeps short identifiers like "ytd" exact.
    return " OR ".join(
        f'"{t}"*' if _CYRILLIC.search(t) or len(t) >= _PREFIX_MIN else f'"{t}"' for t in terms
    )


def _snippet(body: str, terms: list[str]) -> str:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    prose = [line for line in lines if not line.startswith("#")] or lines
    chosen = next((line for line in prose if any(t in normalize(line) for t in terms)), None)
    chosen = chosen or (prose[0] if prose else "")
    return chosen if len(chosen) <= _SNIPPET_CHARS else chosen[: _SNIPPET_CHARS - 1] + "…"


def _fingerprint(entry: Entry) -> str:
    return hashlib.sha256(dump(entry).encode("utf-8")).hexdigest()


class Index:
    busy_timeout = 5.0  # seconds to wait for another process's write lock

    def __init__(self, store: Store) -> None:
        self.store = store
        self.path = store.cache_dir / "index.sqlite"
        self.errors: list[str] = []
        try:
            self._open()
            self._sync_unless_busy()
        except sqlite3.OperationalError:
            raise  # busy or unusable, but not proof of damage: never delete on this
        except sqlite3.DatabaseError:
            # A damaged cache is rebuilt from the files, which are the source of truth.
            self.close()
            for suffix in ("", "-journal", "-wal", "-shm"):
                self.path.with_name(self.path.name + suffix).unlink(missing_ok=True)
            self._open()
            self._sync_unless_busy()

    def _sync_unless_busy(self) -> None:
        """If another process holds the write lock it is syncing the same files: search as is."""
        try:
            self.sync()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            self.errors.append("index is being updated by another process; results may be stale")

    def _open(self) -> None:
        self.store.cache_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=self.busy_timeout, isolation_level=None)
        if self.db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            self.db.executescript(
                "DROP TABLE IF EXISTS meta; DROP TABLE IF EXISTS fts;"
                + _SCHEMA
                + f"PRAGMA user_version = {SCHEMA_VERSION};"
            )

    def close(self) -> None:
        db = getattr(self, "db", None)
        if db is not None:
            db.close()
            self.db = None

    def __enter__(self) -> Index:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def sync(self) -> None:
        entries, self.errors = self.store.load()
        current = {entry.id: (_fingerprint(entry), entry) for entry in entries}
        self.db.execute("BEGIN IMMEDIATE")
        try:
            indexed = dict(self.db.execute("SELECT id, fingerprint FROM meta").fetchall())
            stale = [i for i, fp in indexed.items() if i not in current or current[i][0] != fp]
            for entry_id in stale:
                self.db.execute("DELETE FROM meta WHERE id = ?", (entry_id,))
                self.db.execute("DELETE FROM fts WHERE id = ?", (entry_id,))
            for entry_id, (fingerprint, entry) in current.items():
                if indexed.get(entry_id) == fingerprint:
                    continue
                self._insert(entry, fingerprint)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _insert(self, entry: Entry, fingerprint: str) -> None:
        self.db.execute(
            "INSERT INTO meta VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entry.id,
                fingerprint,
                entry.kind,
                entry.title,
                entry.project,
                json.dumps(entry.stack),
                int(entry.superseded_by is not None),
                entry.body,
                int(entry.reviewed),
            ),
        )
        tags = " ".join([entry.kind, entry.project or "", *entry.stack])
        self.db.execute(
            "INSERT INTO fts VALUES (?, ?, ?, ?)",
            (entry.id, normalize(entry.title), normalize(tags), normalize(entry.body)),
        )

    def search(
        self,
        query: str,
        *,
        kind: str | None = None,
        project: str | None = None,
        stack: list[str] | None = None,
        limit: int = 5,
        semantic: list[str] | None = None,
    ) -> list[Hit]:
        """Lexical hits; with `semantic` (entry ids nearest in meaning) the two are fused by RRF."""
        terms = tokens(query)
        if semantic is None:
            return self._lexical(terms, kind, project, stack, max(1, limit))
        pool = max(POOL, limit)  # a pool smaller than `limit` could never fill it
        lexical = self._lexical(terms, kind, project, stack, pool)
        dense = self._by_ids(semantic, terms, kind, project, stack)[:pool]
        known = {hit.id: hit for hit in [*dense, *lexical]}
        fused = rrf([[h.id for h in lexical], [h.id for h in dense]])
        return [replace(known[i], score=score) for i, score in fused[: max(1, limit)]]

    def find(
        self,
        query: str,
        *,
        kind: str | None = None,
        project: str | None = None,
        stack: list[str] | None = None,
        limit: int = 5,
    ) -> tuple[list[Hit], str]:
        """`search` through the daemon when one answers: (hits, "hybrid"), else (hits, "fts")."""
        # With filters the daemon cannot know which of its documents pass them: ask for the most
        # it gives and let `search` filter, or the meaning side is lost to other projects' entries.
        wanted = (
            semantic.LIMIT_MAX
            if any((kind, project, stack))
            else min(max(POOL, limit), semantic.LIMIT_MAX)
        )
        nearest = semantic.search(self.store.root, query, scope="journal", limit=wanted)
        ids = [item["id"] for item in nearest or [] if isinstance(item.get("id"), str)]
        hits = self.search(
            query,
            kind=kind,
            project=project,
            stack=stack,
            limit=limit,
            semantic=None if nearest is None else ids,
        )
        return hits, "fts" if nearest is None else "hybrid"

    def _where(
        self, kind: str | None, project: str | None, stack: list[str] | None
    ) -> tuple[str, list[object]]:
        sql, params = "", []
        if kind:
            sql += " AND m.kind = ?"
            params.append(kind)
        if project:
            sql += " AND m.project = ?"
            params.append(project)
        wanted = sorted({tag.strip().lower() for tag in stack or [] if tag.strip()})
        if wanted:
            # Filter before LIMIT, or a rare stack is cut off by better-ranked foreign entries.
            marks = ", ".join("?" for _ in wanted)
            sql += f" AND EXISTS (SELECT 1 FROM json_each(m.stack) WHERE value IN ({marks}))"
            params.extend(wanted)
        return sql, params

    def _lexical(
        self,
        terms: list[str],
        kind: str | None,
        project: str | None,
        stack: list[str] | None,
        limit: int,
    ) -> list[Hit]:
        if not terms:
            return []
        sql = (
            "SELECT m.id, m.kind, m.title, m.project, m.stack, m.body, m.reviewed, "
            "bm25(fts, 0.0, 3.0, 2.0, 1.0) AS rank "
            "FROM fts JOIN meta m ON m.id = fts.id WHERE fts MATCH ? AND m.superseded = 0"
        )
        where, params = self._where(kind, project, stack)
        rows = self.db.execute(
            sql + where + " ORDER BY rank LIMIT ?", [_match_expression(terms), *params, limit]
        )
        return [_hit(row[:7], terms, -row[7]) for row in rows]

    def _by_ids(
        self,
        ids: list[str],
        terms: list[str],
        kind: str | None,
        project: str | None,
        stack: list[str] | None,
    ) -> list[Hit]:
        """Cards for the ids the daemon named, in its order, minus what filters drop."""
        if not ids:
            return []
        marks = ", ".join("?" for _ in ids)
        sql = (
            "SELECT m.id, m.kind, m.title, m.project, m.stack, m.body, m.reviewed "
            f"FROM meta m WHERE m.id IN ({marks}) AND m.superseded = 0"
        )
        where, params = self._where(kind, project, stack)
        rows = {row[0]: row for row in self.db.execute(sql + where, [*ids, *params])}
        return [_hit(rows[i], terms, 0.0) for i in ids if i in rows]


def _hit(row: tuple, terms: list[str], score: float) -> Hit:
    entry_id, kind, title, project, stack_json, body, reviewed = row
    return Hit(
        id=entry_id,
        kind=kind,
        title=title,
        project=project,
        stack=json.loads(stack_json),
        score=score,
        snippet=_snippet(body, terms),
        reviewed=bool(reviewed),
    )
