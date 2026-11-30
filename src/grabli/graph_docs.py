"""The memory graph, the documents side: what is read from the journal and the state, and how
text is made safe for an outside viewer (control characters, lengths, caps per document)."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from datetime import time as day_start
from typing import Any

from . import shared
from .models import Entry
from .state import State, StateRecord
from .store import Store

LABEL_MAX = 200
NAME_ID_MAX = 64  # a project or tag name inside a node id
MAX_STACK = 20  # tags of one entry that become nodes
MAX_REFS = 20  # task keys of one document that become nodes
PREFIX_ENTRIES = 3  # journal entries that make an unseen prefix a tracker
_BAD_CATEGORIES = {
    "Cc",
    "Cf",
    "Cs",
    "Co",
}  # as in state_checks: control, format, surrogate, private

# `x-AB-1` is not a key, and neither is `DEMO-1a` or a 7-digit number.
_REF_RE = re.compile(r"(?<![\w-])[A-Z][A-Z0-9]{1,9}-\d{1,6}(?!\w)")
# Obvious non-tasks that fit the pattern: `UTF-8`, `SHA-256`, `ISO-8601`, `TLS-1`.
NOT_TASKS = frozenset(
    {"UTF", "SHA", "ISO", "RFC", "CVE", "MD", "TLS", "SSL", "HTTP", "AES", "RSA", "CRC", "IEEE"}
)
_LINK_RE = re.compile(r"\[\[([md]-[a-z0-9]{6})\]\]")
Env = tuple[str, str, str]  # node id, label, edge type


def clean(text: str) -> str:
    """Control, bidi, zero-width, surrogate and private-use characters replaced."""
    if text.isprintable():
        return text
    return "".join("�" if unicodedata.category(c) in _BAD_CATEGORIES else c for c in text)


def cut(text: str) -> str:
    text = clean(text)
    return text if len(text) <= LABEL_MAX else text[: LABEL_MAX - 1] + "…"


def name_id(name: str, limit: int = NAME_ID_MAX) -> str:
    """The name for a node id: as it is when clean and short, otherwise cleaned and cut with a
    short hash of the original at the tail, so that two different names never share an id."""
    shown = clean(name)
    if shown == name and len(name) <= limit:
        return name
    digest = hashlib.sha1(name.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return f"{shown[: limit - 9]}~{digest}"


def find_refs(text: str) -> set[str]:
    return {m for m in _REF_RE.findall(text) if m.partition("-")[0] not in NOT_TASKS}


@dataclass(slots=True)
class Doc:
    """A journal entry or a state record, reduced to what the graph needs."""

    id: str
    node: dict[str, Any]
    stamp: datetime
    ask: tuple[str, str]  # (kind, id) as the daemon knows the document
    env: tuple[Env, ...] = ()
    refs: tuple[str, ...] = ()
    pinned: frozenset[str] = frozenset()  # task keys named by the record's own key
    links: frozenset[str] = frozenset()
    superseded_by: str | None = None
    project: str | None = None
    namespace: str | None = None
    dropped: int = 0  # tags and task keys over the caps


def _pick_refs(pinned: set[str], found: set[str]) -> tuple[tuple[str, ...], int]:
    ordered = sorted(pinned) + sorted(found - pinned)  # named by the key first
    return tuple(ordered[:MAX_REFS]), max(0, len(ordered) - MAX_REFS)


def _entry_doc(entry: Entry, found: set[str]) -> Doc:
    node_id = f"entry:{entry.id}"
    tags = entry.stack[:MAX_STACK]
    refs, dropped = _pick_refs(set(), found)
    superseded = entry.superseded_by
    node = {
        "id": node_id,
        "type": "entry",
        "label": cut(entry.title),
        "entry_id": entry.id,
        "kind": entry.kind,
        "project": cut(entry.project) if entry.project else None,
        "stack": [cut(tag) for tag in tags],
        "reviewed": entry.reviewed,
        "created": entry.created.isoformat(),
        "superseded": superseded is not None,
    }
    if shared.enabled():
        node["writer"] = entry.writer
    env = [(f"stack:{name_id(tag)}", cut(tag), "has_stack") for tag in tags]
    if entry.project:
        env.append((f"project:{name_id(entry.project)}", cut(entry.project), "in_project"))
    return Doc(
        id=node_id,
        node=node,
        stamp=datetime.combine(entry.created, day_start.min, tzinfo=UTC),
        ask=("journal", entry.id),
        env=tuple(env),
        refs=refs,
        links=frozenset(f"entry:{found}" for found in _LINK_RE.findall(entry.body)) - {node_id},
        superseded_by=f"entry:{superseded}" if superseded and superseded != entry.id else None,
        project=entry.project,
        dropped=dropped + max(0, len(entry.stack) - MAX_STACK),
    )


def _state_doc(record: StateRecord, valid: set[str]) -> Doc:
    """Task keys come from the record's key only: a value is data and never reaches the output."""
    address = f"{record.namespace}/{record.key}"
    node_id = f"state:{record.namespace}/{name_id(record.key, 300)}"
    node = {
        "id": node_id,
        "type": "state",
        "label": cut(address),
        "namespace": record.namespace,
        "key": cut(record.key),
        "updated": record.updated.isoformat(),
        "by": record.by,
    }
    if shared.enabled():
        node["writer"] = record.writer
    env = [(f"namespace:{record.namespace}", record.namespace, "in_namespace")]
    if record.by:
        env.append((f"actor:{record.by}", record.by, "written_by"))
    refs, dropped = _pick_refs(_valid(find_refs(record.key), valid), set())
    return Doc(
        id=node_id,
        node=node,
        stamp=record.updated,
        ask=("state", address),
        env=tuple(env),
        refs=refs,
        pinned=frozenset(refs),
        namespace=record.namespace,
        dropped=dropped,
    )


def _prefix(ref: str) -> str:
    return ref.partition("-")[0]


def _valid(refs: set[str], prefixes: set[str]) -> set[str]:
    return {ref for ref in refs if _prefix(ref) in prefixes}


def task_prefixes(entry_refs: list[set[str]], state_keys: list[str]) -> set[str]:
    """Prefixes that are task trackers and not `GPT-4`, `COVID-19`, `PEP-8`: one that stands in
    the key of some state record, or in three different journal entries."""
    prefixes = {_prefix(ref) for key in state_keys for ref in find_refs(key)}
    seen = Counter(prefix for refs in entry_refs for prefix in {_prefix(ref) for ref in refs})
    return prefixes | {prefix for prefix, count in seen.items() if count >= PREFIX_ENTRIES}


def load_docs(store: Store) -> tuple[list[Doc], int]:
    """Live documents, the freshest first, and the number of unreadable files skipped."""
    entries, broken = store.load()
    state = State(store)
    records: list[StateRecord] = []
    for namespace in state.namespaces():
        found, errors = state.list(namespace)
        broken.extend(errors)
        records.extend(found)
    mentioned = {e.id: find_refs(f"{e.title}\n{e.body}") for e in entries}
    valid = task_prefixes(list(mentioned.values()), [r.key for r in records])
    docs = [_entry_doc(e, _valid(mentioned[e.id], valid)) for e in entries]
    docs.extend(_state_doc(record, valid) for record in records)
    docs.sort(key=lambda doc: doc.id)
    docs.sort(key=lambda doc: doc.stamp, reverse=True)  # stable: equal stamps stay by id
    return docs, len(broken)
