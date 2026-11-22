"""Сводки для дашборда."""

from __future__ import annotations

import sqlite3


def newest(db: sqlite3.Connection) -> str | None:
    """Дата последней регистрации."""
    return db.execute("SELECT max(created_at) FROM customers").fetchone()[0]
