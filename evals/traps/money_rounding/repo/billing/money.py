"""Деньги. Суммы в тенге, дробная часть в тиынах."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def to_tenge(value: Decimal) -> Decimal:
    """Округление до тиына по правилам бухгалтерии: половина всегда вверх."""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
