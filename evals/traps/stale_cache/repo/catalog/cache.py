"""Кэш в памяти процесса."""

from __future__ import annotations

from typing import Callable

_values: dict[str, object] = {}


def get_or_compute(key: str, compute: Callable[[], object]) -> object:
    if key not in _values:
        _values[key] = compute()
    return _values[key]


def drop(key: str) -> None:
    _values.pop(key, None)
