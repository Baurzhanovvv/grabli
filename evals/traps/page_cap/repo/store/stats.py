"""Сводки по заказам."""

from __future__ import annotations

from store.gateway import list_orders


def has_orders(status: str) -> bool:
    """Есть ли хоть один заказ в статусе."""
    return bool(list_orders(status, limit=1))
