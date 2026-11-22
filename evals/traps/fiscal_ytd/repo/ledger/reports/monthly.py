"""Отчёт за месяц."""

from __future__ import annotations

from datetime import date

from ..data import SALES


def month_total(year: int, month: int, sales: list[tuple[date, int]] = SALES) -> int:
    """Сумма продаж за календарный месяц."""
    return sum(amount for day, amount in sales if (day.year, day.month) == (year, month))


def render(year: int, month: int) -> str:
    return f"{year}-{month:02d}: {month_total(year, month)} KZT"
