"""Приведение пользовательского ввода к хранимому виду."""

from __future__ import annotations


def email(value: str) -> str:
    return value.strip().lower()


def phone(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())
