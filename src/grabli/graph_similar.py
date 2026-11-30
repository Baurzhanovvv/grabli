"""The memory graph, the `similar` side: links by meaning from the semantic daemon.

All or nothing: the daemon is asked page by page for the nearest documents of every document,
and the links are either the whole set or none at all (`none`), never what happened to arrive
before the time ran out.
"""

from __future__ import annotations

import json
import math
import time
import uuid
from typing import Any

from . import semantic
from .graph_docs import Doc

SIMILAR_K = 3  # neighbours of each document
# Cosine of e5-small below which two documents are only formally "nearest". Picked on
# synthetic documents (SPEC 8.7): e5 cosines are compressed into 0.82..0.94.
SIMILAR_THRESHOLD = 0.90
SIMILAR_BUDGET = 5.0  # seconds for all requests together
PAGE = 500  # documents per request
CHUNK_BYTES = 40_000  # documents of the graph sent to the daemon per request (a line takes 64 KB)
TOLERANCE = 1e-3  # a cosine may overshoot [-1, 1] by rounding, not by more
_KINDS = ("journal", "state")


def _ask(root, payload: dict[str, Any], deadline: float) -> dict[str, Any] | None:
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    reply = semantic.request(
        root,
        payload,
        connect_timeout=min(semantic.CONNECT_TIMEOUT, left),
        reply_timeout=min(semantic.REPLY_TIMEOUT, left),
    )
    return reply if reply is not None and reply.get("ok") is True else None


def _score(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    if not -1 - TOLERANCE <= value <= 1 + TOLERANCE:
        return None
    return max(-1.0, min(1.0, float(value)))


def _pair(row: object, known: dict[tuple[str, str], str]) -> tuple[tuple[str, str], float] | None:
    if not isinstance(row, list) or len(row) != 5:
        return None
    first, ident, second, other, value = row
    if first not in _KINDS or second not in _KINDS:
        return None
    if not isinstance(ident, str) or not isinstance(other, str):
        return None
    score = _score(value)
    source, target = known.get((first, ident)), known.get((second, other))
    if score is None or source is None or target is None or source == target:
        return None
    return (min(source, target), max(source, target)), score


def _upload(root, docs: list[Doc], deadline: float) -> str | None:
    """Send the documents of the graph to the daemon in chunks; the token of the set, or None.

    The daemon then looks for neighbours inside this set only, so a filter or a cut of the
    graph does not leave a document without links to the documents that are in the graph."""
    token = uuid.uuid4().hex
    chunk: list[list[str]] = []
    size, first = 0, True
    for doc in [*docs, None]:
        item = list(doc.ask) if doc else None
        cost = len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 1 if item else 0
        if chunk and (item is None or size + cost > CHUNK_BYTES):
            payload = {"op": "members", "token": token, "add": chunk, "reset": first}
            if _ask(root, payload, deadline) is None:
                return None
            chunk, size, first = [], 0, False
        if item:
            chunk.append(item)
            size += cost
    return token


def _pages(root, deadline: float, token: str):
    """Replies to every page, or None when any page fails, is odd, or the time is out."""
    offset, version, replies = 0, None, []
    while True:
        payload = {
            "op": "neighbors_all",
            "k": SIMILAR_K,
            "threshold": SIMILAR_THRESHOLD,
            "offset": offset,
            "limit": PAGE,
            "members": token,
        }
        reply = _ask(root, payload, deadline)
        if reply is None or not isinstance(reply.get("pairs"), list):
            return None
        if version not in (None, reply.get("version")):
            return None  # the index changed between pages: the pages do not fit together
        version = reply.get("version")
        replies.append(reply)
        following = reply.get("next")
        if following is None:
            return replies
        if isinstance(following, bool) or not isinstance(following, int) or following <= offset:
            return None
        offset = following


def similar_edges(root, docs: list[Doc]) -> tuple[list[dict[str, Any]], str]:
    """`similar` edges between documents of the graph, and `full` or `none`."""
    deadline = time.monotonic() + SIMILAR_BUDGET
    if _ask(root, {"op": "status"}, deadline) is None:
        return [], "none"
    token = _upload(root, docs, deadline)
    replies = _pages(root, deadline, token) if token else None
    if replies is None:
        return [], "none"
    known = {doc.ask: doc.id for doc in docs}
    best: dict[tuple[str, str], float] = {}
    for reply in replies:
        for row in reply["pairs"]:
            found = _pair(row, known)
            if found and found[1] > best.get(found[0], -2.0):
                best[found[0]] = found[1]
    edges = [
        {"source": a, "target": b, "type": "similar", "score": round(score, 4)}
        for (a, b), score in best.items()
    ]
    return edges, "full"
