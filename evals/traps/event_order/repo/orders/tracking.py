"""Отслеживание заказа."""

from __future__ import annotations

from orders.gateway import list_events


def was_shipped(order_id: str) -> bool:
    """Передавали ли заказ в доставку."""
    return any(event["status"] == "shipped" for event in list_events(order_id))
