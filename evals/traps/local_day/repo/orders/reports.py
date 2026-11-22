"""Отчёты по заказам."""

from __future__ import annotations

from .data import ORDERS


def total_orders() -> int:
    return len(ORDERS)
