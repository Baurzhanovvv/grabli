"""Отчёты по платежам."""

from __future__ import annotations

from shop.gateway import list_payments


def paid_count(day: str) -> int:
    """Сколько платежей за день прошло успешно."""
    return sum(1 for payment in list_payments(day) if payment["status"] == "paid")
