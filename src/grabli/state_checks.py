"""State: what a namespace, a key and a value must look like. Pure checks, no disk."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Iterator
from typing import Any

from pydantic import ValidationError

from .store import find_secret


class StateError(ValueError):
    """A namespace, a key or a value is not acceptable, or a file is unreadable."""


def state_reason(exc: Exception) -> str:
    """What may be told to a client about a failure: no file system path, at most 300 chars."""
    if isinstance(exc, StateError):
        return str(exc)[:300]
    if isinstance(exc, ValidationError):
        return "запись не прошла проверку (имя, ключ или значение)"  # never the input itself
    return f"ошибка файловой системы ({type(exc).__name__})"


MAX_WARNINGS = 5
MAX_WARNING_CHARS = 300


def with_warnings(result: dict[str, Any], messages: list[str]) -> dict[str, Any]:
    """Put `warnings` into a tool result: always present, capped in number and length;
    `warnings_skipped` counts what the cap left out (only when something was)."""
    result["warnings"] = [m[:MAX_WARNING_CHARS] for m in messages[:MAX_WARNINGS]]
    if len(messages) > MAX_WARNINGS:
        result["warnings_skipped"] = len(messages) - MAX_WARNINGS
    return result


NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
ACTOR_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,63}$")
MAX_KEY_CHARS = 200
MAX_VALUE_BYTES = 256 * 1024
MAX_DEPTH = 64
MAX_TTL_SECONDS = 10 * 365 * 24 * 3600
STAMP_CHARS = 22  # `%Y%m%dT%H%M%S%fZ`, the prefix of a name in the trash
SUFFIX = ".json"
# `<stamp>__<name>` must fit into a file name as well.
_MAX_NAME = 255 - (STAMP_CHARS + 2)
_SAFE = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
_BAD_CATEGORIES = {"Cc", "Cf", "Cs", "Co"}  # control, bidi and zero-width, surrogates, private


def encode_key(key: str) -> str:
    """Percent-encode every byte outside `[A-Za-z0-9._-]`. Reversible by `decode_key`."""
    return "".join(chr(byte) if byte in _SAFE else f"%{byte:02X}" for byte in key.encode("utf-8"))


def decode_key(name: str) -> str:
    raw = bytearray()
    index = 0
    while index < len(name):
        if name[index] == "%":
            raw.append(int(name[index + 1 : index + 3], 16))
            index += 3
        else:
            raw.append(ord(name[index]))
            index += 1
    return raw.decode("utf-8")


def check_namespace(namespace: str) -> str:
    if not isinstance(namespace, str) or not NAMESPACE_RE.fullmatch(namespace):
        raise StateError("namespace должен подходить под ^[a-z0-9][a-z0-9._-]{0,63}$")
    return namespace


def check_key(key: str) -> str:
    if not isinstance(key, str) or not 1 <= len(key) <= MAX_KEY_CHARS:
        raise StateError(f"ключ: от 1 до {MAX_KEY_CHARS} символов")
    if key in (".", ".."):
        raise StateError("ключи `.` и `..` запрещены")
    if any(unicodedata.category(char) in _BAD_CATEGORIES for char in key):
        raise StateError("в ключе не должно быть управляющих и невидимых символов")
    try:
        encoded = encode_key(key)
    except UnicodeEncodeError as exc:
        raise StateError("ключ не кодируется в UTF-8") from exc
    if len(encoded) + len(SUFFIX) > _MAX_NAME:
        raise StateError("ключ слишком длинный для имени файла после кодирования")
    found = find_secret(key)
    if found:  # the key lands in a file name and in the log
        raise StateError(f"ключ похож на секрет ({found.split(' on line')[0]}); значение убери")
    return key


def current_actor(strict: bool = True) -> str | None:
    """Who writes: `GRABLI_ACTOR` of the server process; a client cannot choose.

    A malformed one raises when `strict`; otherwise it counts as unset.
    """
    actor = os.environ.get("GRABLI_ACTOR", "").strip()
    if not actor:
        return None
    if not ACTOR_RE.fullmatch(actor):
        if strict:
            raise StateError("GRABLI_ACTOR не подходит под ^[a-z0-9][a-z0-9._/-]{0,63}$")
        return None
    return actor


def check_ttl(ttl_seconds: object) -> int | None:
    if ttl_seconds is None:
        return None
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or not 0 < ttl_seconds <= MAX_TTL_SECONDS
    ):
        raise StateError(f"ttl_seconds: целое от 1 до {MAX_TTL_SECONDS}")
    return ttl_seconds


def _check_depth(value: object) -> None:
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise StateError(f"value вложен глубже {MAX_DEPTH} уровней")
        children = node.values() if isinstance(node, dict) else node
        if isinstance(node, dict | list):
            stack.extend((c, depth + 1) for c in children if isinstance(c, dict | list))


_KEYWORD = re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\b")


def _strings(value: object) -> Iterator[tuple[str, str]]:
    """Texts to scan as (path, text): strings, keys, and `name: value` for every scalar.

    `names` are the key a scalar sits under and the nearest key above it that looks like a
    credential word, at any depth, so `{"password": {"prod": {"primary": "..."}}}` and
    `{"password": ["..."]}` are seen as `password: ...`. Iterative on purpose.
    """
    stack: list[tuple[str, tuple[str, ...], object]] = [("value", (), value)]
    while stack:
        path, names, node = stack.pop()
        if isinstance(node, str):
            yield path, node
        if isinstance(node, str) or (isinstance(node, int | float) and not isinstance(node, bool)):
            for name in names:
                yield path, f"{name}: {node}"
        elif isinstance(node, dict):
            for raw_name, child in node.items():
                name = str(raw_name)
                yield path, name  # a secret in a key is reported at the parent
                inherited = names[1:]  # the credential word above, if any
                keyword = (name,) if _KEYWORD.search(name) else inherited
                stack.append((f"{path}.{name}", (name, *keyword[:1]), child))
        elif isinstance(node, list):
            stack.extend((f"{path}[{i}]", names, child) for i, child in enumerate(node))


def check_value(value: object) -> dict[str, Any]:
    """Shape, depth, size and secrets. Raises StateError without quoting the value."""
    if not isinstance(value, dict):
        raise StateError("value должен быть JSON-объектом")
    _check_depth(value)
    try:
        size = len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise StateError("value не сериализуется в JSON") from exc
    if size > MAX_VALUE_BYTES:
        raise StateError(f"value больше {MAX_VALUE_BYTES // 1024} КБ ({size // 1024} КБ)")
    for path, text in _strings(value):
        found = find_secret(text)
        if found:
            name = found.split(" on line")[0]
            raise StateError(f"в value похоже есть секрет ({name}) в поле {path}; значение убери")
    return value
