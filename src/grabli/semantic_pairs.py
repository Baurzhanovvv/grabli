"""Nearest neighbours of every document at once: one matrix product per page of documents.

The only place of the daemon that needs numpy (the `semantic` extra has it). Without it the
caller gets ImportError and the daemon answers `no_numpy`; the rest of the index does not care.
"""

from __future__ import annotations

from typing import Any

from .semantic_index import VectorIndex

PAGE_MAX = 1000  # documents per request: 1000 x N floats of scores live at once
MAX_ROWS = 4000  # pairs per reply: a row is at most about 600 bytes, so a reply stays far
# below the client's limit on a reply (4 MB), whatever k and the page are


def _top(scores: Any, width: int) -> tuple[Any, Any]:
    """Columns and scores of the `width` best of each row, best first, ties to the lower column.

    `argpartition` alone picks among equal scores at the border as it pleases; here the border
    value is taken from it and the rest is decided by position.
    """
    import numpy as np

    rows = np.arange(scores.shape[0])[:, None]
    border = scores[rows, np.argpartition(-scores, width - 1, axis=1)[:, width - 1 : width]]
    above, equal = scores > border, scores == border
    room = width - above.sum(axis=1, keepdims=True)
    chosen = above | (equal & (np.cumsum(equal, axis=1) <= room))
    columns = np.nonzero(chosen)[1].reshape(-1, width)  # row-major: each row's by position
    best = np.take_along_axis(scores, columns, axis=1)
    order = np.lexsort((columns, -best), axis=-1)
    return np.take_along_axis(columns, order, axis=1), np.take_along_axis(best, order, axis=1)


class Pairs:
    """The vectors of an index as one float32 matrix, rebuilt only when the index changed."""

    def __init__(self, index: VectorIndex) -> None:
        self.index = index
        self._built = -1
        self._keys: list[str] = []
        self._matrix: Any = None

    def _load(self) -> Any:
        import numpy as np

        if self._built != self.index.generation:
            memory = self.index.memory
            self._keys = sorted(memory)  # a fixed order: pages mean the same thing each time
            rows = [np.frombuffer(memory[key].vector, dtype=np.float32) for key in self._keys]
            self._matrix = np.vstack(rows) if rows else np.zeros((0, 0), dtype=np.float32)
            self._built = self.index.generation
        return self._matrix

    def page(
        self,
        k: int,
        threshold: float,
        offset: int,
        limit: int,
        members: set[str] | None = None,
    ) -> tuple[list[list[Any]], int | None, int]:
        """Rows `[kind, id, kind, id, cosine]` of the up to k nearest documents of each document
        of the page whose cosine is at least `threshold`; the offset of the next page or None;
        the number of documents. With `members` (document keys, `kind:id`) both the documents
        and their neighbours are taken from that set only. Ties go to the lower position."""
        import numpy as np

        matrix = self._load()
        keys = self._keys
        if members is not None:
            picked = [i for i, key in enumerate(keys) if key in members]
            matrix, keys = matrix[picked], [keys[i] for i in picked]
        total = len(keys)
        limit = max(1, min(limit, MAX_ROWS // k))
        stop = min(offset + limit, total)
        following = stop if stop < total else None
        width = min(k, total - 1)
        if offset >= total or width <= 0:
            return [], following, total
        scores = matrix[offset:stop] @ matrix.T
        rows = np.arange(stop - offset)
        scores[rows, offset + rows] = -np.inf  # never itself
        columns, best = _top(scores, width)
        memory = self.index.memory
        out: list[list[Any]] = []
        for row, place in zip(*np.nonzero(best >= threshold), strict=True):
            source = memory[keys[offset + int(row)]]
            target = memory[keys[int(columns[row, place])]]
            score = round(float(best[row, place]), 6)
            out.append([source.kind, source.ident, target.kind, target.ident, score])
        return out, following, total
