"""Настройки сервиса. Источник значений: переменные окружения."""

from __future__ import annotations

import os
from dataclasses import dataclass

from .env import prepare


@dataclass(frozen=True)
class Settings:
    supplier_url: str
    supplier_retries: int
    page_size: int


def load(environ: dict[str, str] | None = None) -> Settings:
    env = prepare(dict(os.environ if environ is None else environ))
    return Settings(
        supplier_url=env.get("SUPPLIER_URL", "https://supplier.example"),
        supplier_retries=int(env.get("SUPPLIER_RETRIES", 3)),
        page_size=int(env.get("PAGE_SIZE", 50)),
    )
