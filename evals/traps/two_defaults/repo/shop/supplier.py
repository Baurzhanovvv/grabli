"""Запросы к поставщику."""

from .settings import load


def attempts() -> int:
    """Сколько раз пробуем запрос к поставщику, прежде чем сдаться."""
    return load().supplier_retries
