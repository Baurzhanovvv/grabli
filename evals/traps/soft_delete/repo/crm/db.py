"""База клиентов в памяти процесса."""

from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE customers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    city TEXT NOT NULL,
    created_at TEXT NOT NULL,
    deleted_at TEXT
);
"""
ROWS = [
    (1, "Айгерим", "Алматы", "2026-01-04", None),
    (2, "Данияр", "Алматы", "2026-01-09", "2026-02-01"),
    (3, "Мадина", "Астана", "2026-01-15", None),
    (4, "Тимур", "Алматы", "2026-02-02", None),
    (5, "Сауле", "Шымкент", "2026-02-11", "2026-03-03"),
    (6, "Ерлан", "Астана", "2026-02-20", None),
]


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO customers VALUES (?, ?, ?, ?, ?)", ROWS)
    return db
