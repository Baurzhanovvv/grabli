"""То, что видит покупатель."""

from __future__ import annotations

from . import cache, storage


def card(product_id: int) -> dict:
    """Карточка товара для витрины."""
    return cache.get_or_compute(f"card:{product_id}", lambda: storage.read(product_id))
