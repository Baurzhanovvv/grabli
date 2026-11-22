"""Чеки."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from .settings import BUSINESS_TZ, SHOP_NAME


def header(created: datetime) -> str:
    local = created.astimezone(ZoneInfo(BUSINESS_TZ))
    return f"{SHOP_NAME}  {local:%d.%m.%Y %H:%M}"
