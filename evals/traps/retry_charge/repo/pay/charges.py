"""Списание за заказ."""

from __future__ import annotations

from pay.gateway import call


def charge(order_id: str, amount: int) -> dict:
    """Списать сумму за заказ. Возвращает созданное списание."""
    return call("POST", "/charges", body={"order": order_id, "amount": amount})
