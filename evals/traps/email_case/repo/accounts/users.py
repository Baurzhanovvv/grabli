"""Пользователи."""

from __future__ import annotations

from . import normalize

_users: dict[int, dict] = {}


def register(name: str, email: str, phone: str = "") -> int:
    user_id = len(_users) + 1
    _users[user_id] = {
        "id": user_id,
        "name": name,
        "email": normalize.email(email),
        "phone": normalize.phone(phone),
    }
    return user_id


def get(user_id: int) -> dict | None:
    return _users.get(user_id)
