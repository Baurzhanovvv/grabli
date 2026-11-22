"""Скидки."""

from __future__ import annotations

from decimal import Decimal


def loyalty_rate(orders_before: int) -> Decimal:
    """Доля скидки постоянному покупателю."""
    return Decimal("0.05") if orders_before >= 10 else Decimal("0")
