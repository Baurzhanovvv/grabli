"""Действия менеджера."""

from __future__ import annotations

from . import storage


def rename(product_id: int, name: str) -> None:
    if not name.strip():
        raise ValueError("empty name")
    storage.write(product_id, {"name": name.strip()})
