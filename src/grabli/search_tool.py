"""The journal search shared by the MCP `search` tool and `grabli search --json`."""

from __future__ import annotations

import contextlib
import sqlite3
from typing import Any

from . import shared
from .index import Index
from .models import EntryError, Kind
from .state_checks import with_warnings
from .store import Store

_MAX_LIMIT = 20


def _failed(hint: str, error: str) -> dict[str, Any]:
    """The search could not run: `error` tells it from a search that found nothing (`hint`)."""
    return with_warnings({"found": False, "hint": hint, "error": error}, [])


def do_search(
    store: Store,
    query: str | None = None,
    id: str | None = None,  # noqa: A002 - public tool parameter name
    kind: Kind | None = None,
    project: str | None = None,
    stack: list[str] | None = None,
    limit: int = 5,
    log: bool = True,
) -> dict[str, Any]:
    """`log=False` makes it a pure read: the CLI must not write into a store it only reads."""
    if id:
        try:
            entry = store.get(id)
        except EntryError as exc:
            return _failed(f"Запись не прочитана: {exc}", f"запись не прочитана: {exc}"[:300])
        if entry is None:
            return with_warnings(
                {"found": False, "hint": f"Записи {id} нет. Найди id через `query`."}, []
            )
        return with_warnings({"found": True, "entry": entry.model_dump(mode="json")}, [])
    if not query or not query.strip():
        return with_warnings(
            {"found": False, "hint": "Передай `query` (описание задачи) или `id`."}, []
        )

    try:
        with Index(store) as index:
            hits, mode = index.find(
                query,
                kind=kind,
                project=project,
                stack=stack,
                limit=max(1, min(limit, _MAX_LIMIT)),
            )
            warnings = list(index.errors)
    except OSError as exc:  # no cache directory for the index (shared mode: the account's own)
        reason = shared.reason(exc)
        return _failed(f"Поисковый индекс недоступен: {reason}", f"индекс недоступен: {reason}")
    except sqlite3.Error as exc:
        return _failed(f"Поисковый индекс не отвечает: {exc}", f"индекс не отвечает: {exc}"[:300])
    if log:
        with contextlib.suppress(
            OSError, ValueError
        ):  # the usage log is best effort: never costs an answer
            store.log("search", query=query, ids=[hit.id for hit in hits])

    result: dict[str, Any]
    if hits:
        result = {"found": True, "mode": mode, "results": [hit.card() for hit in hits]}
    else:
        filtered = any((kind, project, stack))
        result = {
            "found": False,
            "mode": mode,
            "hint": "Ничего не найдено. Попробуй другие слова"
            + (" или убери фильтры kind/project/stack." if filtered else "."),
        }
    return with_warnings(result, warnings)
