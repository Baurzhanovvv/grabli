"""Продажи: (дата, сумма в тенге)."""

from __future__ import annotations

from datetime import date

SALES: list[tuple[date, int]] = [
    (date(2025, 12, 20), 400),
    (date(2026, 1, 10), 100),
    (date(2026, 3, 5), 250),
    (date(2026, 6, 30), 600),
    (date(2026, 7, 1), 1000),
    (date(2026, 8, 14), 2000),
    (date(2026, 9, 2), 300),
    (date(2026, 9, 28), 700),
]
