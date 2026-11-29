"""The real embedder: multilingual-e5-small through fastembed. Heavy imports stay in here.

Imported only by the daemon. `pip install grabli[semantic]` brings fastembed and numpy.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

MODEL = "intfloat/multilingual-e5-small"
DIM = 384
BATCH_SIZE = 8


class FastEmbedder:
    """e5 expects `query: ` and `passage: ` prefixes. Vectors come out normalized."""

    name = MODEL

    def __init__(self, cache_dir: Path | None = None) -> None:
        from fastembed import TextEmbedding
        from fastembed.common.model_description import ModelSource, PoolingType

        # e5-small is not in fastembed's own list: register the upstream ONNX export, once
        with contextlib.suppress(ValueError):
            TextEmbedding.add_custom_model(
                model=MODEL,
                pooling=PoolingType.MEAN,
                normalization=True,
                sources=ModelSource(hf=MODEL),
                dim=DIM,
                model_file="onnx/model.onnx",
            )
        self._model = TextEmbedding(MODEL, cache_dir=str(cache_dir) if cache_dir else None)
        list(self._model.embed(["warm"]))  # the ONNX session is built on the first call

    def passages(self, texts: list[str]) -> list[list[float]]:
        embedded = self._model.embed([f"passage: {t}" for t in texts], batch_size=BATCH_SIZE)
        return [vector.tolist() for vector in embedded]

    def query(self, text: str) -> list[float]:
        return next(iter(self._model.embed([f"query: {text}"]))).tolist()
