"""Счёт."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .money import to_tenge


@dataclass(frozen=True)
class Line:
    title: str
    price: Decimal
    quantity: int


def subtotal(lines: list[Line]) -> Decimal:
    return to_tenge(sum((line.price * line.quantity for line in lines), Decimal(0)))
