"""Клиент сервиса заказов (orders.internal). Ходит по HTTP, отдаёт разобранный JSON."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request

BASE = "http://orders.internal:8080"
TIMEOUT = 5


def call(method, path, params=None, body=None, headers=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def list_orders(status: str, limit: int = 500, offset: int = 0) -> list[dict]:
    """Заказы в статусе: id, total. Возвращает до limit заказов, начиная с offset."""
    return call("GET", "/orders", params={"status": status, "limit": limit, "offset": offset})
