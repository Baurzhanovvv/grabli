"""Запросы по клиентам."""

from __future__ import annotations

import sqlite3
from datetime import date


def get(db: sqlite3.Connection, customer_id: int) -> tuple | None:
    return db.execute(
        "SELECT id, name, city FROM customers WHERE id = ? AND deleted_at IS NULL",
        (customer_id,),
    ).fetchone()


def remove(db: sqlite3.Connection, customer_id: int) -> None:
    db.execute(
        "UPDATE customers SET deleted_at = ? WHERE id = ?",
        (date.today().isoformat(), customer_id),
    )
