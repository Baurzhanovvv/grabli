"""Хранилище товаров."""

from __future__ import annotations

PRODUCTS: dict[int, dict] = {
    1: {"name": "Чайник", "price": 12000},
    2: {"name": "Утюг", "price": 18500},
}


def read(product_id: int) -> dict:
    return dict(PRODUCTS[product_id])


def write(product_id: int, fields: dict) -> None:
    PRODUCTS[product_id].update(fields)
