"""Загрузка цен в каталог."""

from __future__ import annotations

from catalog.gateway import get_price


def currency_of(sku: str) -> str:
    """Валюта, в которой сервис цен отдаёт товар."""
    return get_price(sku)["currency"]
