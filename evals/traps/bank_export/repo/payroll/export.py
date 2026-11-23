"""Выгрузки для банка."""

from __future__ import annotations


def total(payments: list[dict]) -> int:
    """Сумма реестра в тенге."""
    return sum(payment["amount"] for payment in payments)
