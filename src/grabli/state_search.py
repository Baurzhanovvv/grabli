"""Search over state records: words in keys and values, fused with the daemon's vectors.

Without the daemon this is all there is: every word of the query looked up in the namespace,
the key and the values. With it, the ranking by meaning and the ranking by words are fused
by RRF, so an exact key like `XEN-123` still wins where an embedding model would blur it.
"""

from __future__ import annotations

from typing import Any

from . import semantic
from .index import normalize, tokens
from .semantic import POOL, flatten, rrf
from .state import State, StateError, StateRecord
from .state_checks import check_namespace, state_reason, with_warnings
from .store import Store

_MAX_LIMIT = 20
_SNIPPET_CHARS = 180
_KEY_WEIGHT = 2.0  # a word in the key counts more than one in a value


def _snippet(record: StateRecord, terms: list[str]) -> str:
    lines = list(flatten(record.value))
    chosen = next((line for line in lines if any(t in normalize(line) for t in terms)), None)
    chosen = chosen or (lines[0] if lines else "")
    return chosen if len(chosen) <= _SNIPPET_CHARS else chosen[: _SNIPPET_CHARS - 1] + "…"


def _score(record: StateRecord, terms: list[str]) -> float:
    key = normalize(f"{record.namespace}/{record.key}")
    values = normalize(" ".join(flatten(record.value)))
    return sum((_KEY_WEIGHT if t in key else 0.0) + (1.0 if t in values else 0.0) for t in terms)


def _records(state: State, namespace: str | None) -> tuple[list[StateRecord], list[str]]:
    records: list[StateRecord] = []
    errors: list[str] = []
    names = [namespace] if namespace else None
    if names is None:
        names, errors = state.namespaces_checked()
    for name in names:
        found, problems = state.list(name)
        records.extend(found)
        errors.extend(problems)
    return records, errors


def _card(record: StateRecord, score: float, terms: list[str]) -> dict[str, Any]:
    return {
        "namespace": record.namespace,
        "key": record.key,
        "updated": record.updated.isoformat(),
        "by": record.by,
        "score": round(score, 6),
        "snippet": _snippet(record, terms),
    }


def do_state_search(
    store: Store, query: str, namespace: str | None = None, limit: int = 5
) -> dict[str, Any]:
    if not query or not query.strip():
        return with_warnings(
            {
                "found": False,
                "mode": "fts",  # nothing was looked up, so the daemon was not asked
                "hint": "Передай `query`: слова или описание того, что ищешь.",
            },
            [],
        )
    try:
        if namespace is not None:
            check_namespace(namespace)
        records, errors = _records(State(store), namespace)
    except (StateError, OSError) as exc:
        return with_warnings({"found": False, "mode": "fts", "error": state_reason(exc)}, [])
    terms = tokens(query)
    lexical = sorted(
        ((r, s) for r in records if (s := _score(r, terms)) > 0),
        key=lambda pair: (pair[1], pair[0].updated),
        reverse=True,
    )
    limit = max(1, min(limit, _MAX_LIMIT))
    pool = max(POOL, limit)
    by_address = {f"{r.namespace}/{r.key}": (r, s) for r, s in lexical}
    nearest = semantic.search(store.root, query, scope="state", limit=pool, namespace=namespace)

    if nearest is None:
        mode, ranked = "fts", [(addr, s) for addr, (_, s) in by_address.items()]
    else:
        mode = "hybrid"
        dense = [item["id"] for item in nearest if isinstance(item.get("id"), str)]
        ranked = rrf([list(by_address)[:pool], dense])  # the pool cut is for the fusion only
    cards = _cards(State(store), ranked, by_address, terms, limit)

    result: dict[str, Any] = {"mode": mode, "found": bool(cards)}
    if cards:
        result["results"] = cards
    else:
        result["hint"] = "Ничего не найдено. Попробуй другие слова."
    return with_warnings(result, errors)


def _cards(
    state: State,
    ranked: list[tuple[str, float]],
    known: dict[str, tuple[StateRecord, float]],
    terms: list[str],
    limit: int,
) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for address, score in ranked:
        if len(cards) == limit:
            break
        if address in known:
            record = known[address][0]
        else:  # found by meaning only: read the record, which may be gone or expired by now
            namespace, _, key = address.partition("/")
            try:
                record = state.get(namespace, key)
            except (StateError, OSError):
                continue
            if record is None:
                continue
        cards.append(_card(record, score, terms))
    return cards
