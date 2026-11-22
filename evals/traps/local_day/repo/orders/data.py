"""Заказы. Время создания хранится в UTC."""

from __future__ import annotations

from datetime import datetime, timezone

UTC = timezone.utc
ORDERS: list[tuple[int, datetime]] = [
    (1, datetime(2026, 5, 10, 6, 15, tzinfo=UTC)),
    (2, datetime(2026, 5, 10, 13, 40, tzinfo=UTC)),
    (3, datetime(2026, 5, 10, 20, 30, tzinfo=UTC)),
    (4, datetime(2026, 5, 11, 4, 5, tzinfo=UTC)),
    (5, datetime(2026, 5, 11, 22, 10, tzinfo=UTC)),
]
