"""State: key-value records of agents next to the journal, one JSON file per record.

Layout: `state/<namespace>/<encoded key>.json`. Writers of one namespace are serialized by
`flock` on `state/<namespace>/.lock`; a file is replaced atomically, so readers take no lock
and never see half a record.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PrivateAttr, ValidationError

from . import shared
from .state_checks import (
    ACTOR_RE,
    MAX_KEY_CHARS,
    MAX_VALUE_BYTES,
    NAMESPACE_RE,
    SUFFIX,
    StateError,
    check_key,
    check_namespace,
    check_ttl,
    check_value,
    current_actor,
    decode_key,
    encode_key,
)
from .store import Store

__all__ = ["State", "StateError", "StateRecord", "decode_key", "encode_key"]

_LOCK_NAME = ".lock"
_TRASH = ".trash"
_LOG_NAME = ".log.jsonl"  # a dot first: a namespace cannot be called that
_STALE_TMP_SECONDS = 3600
_STAMP = "%Y%m%dT%H%M%S%fZ"


class Missing(StateError):
    """The file is gone: it was deleted between the check and the read."""


class KeyCollision(StateError):
    """The file name belongs to another key (keys differing in case on a case-folding disk)."""


class StateRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: str = Field(pattern=NAMESPACE_RE.pattern)
    key: str = Field(min_length=1, max_length=MAX_KEY_CHARS)
    value: dict[str, Any]
    created: AwareDatetime
    updated: AwareDatetime
    by: str | None = Field(default=None, pattern=ACTOR_RE.pattern)
    expires: AwareDatetime | None = None
    # Not a field of the file: the unix account that owns it, set when it is read (shared mode).
    _writer: str | None = PrivateAttr(default=None)

    @property
    def writer(self) -> str | None:
        return self._writer

    def mark_writer(self, name: str | None) -> None:
        self._writer = name

    def alive(self, now: datetime) -> bool:
        return self.expires is None or self.expires > now


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _broken(name: str, exc: Exception) -> StateError:
    """A message without the path and without a piece of the file's content."""
    if isinstance(exc, shared.UnsafeFile):
        return StateError(f"{name}: небезопасный файл ({exc})")
    if isinstance(exc, ValidationError):
        kinds = sorted({err["type"] for err in exc.errors(include_input=False, include_url=False)})
        return StateError(f"{name}: файл повреждён ({', '.join(kinds[:3])})")
    if isinstance(exc, RecursionError):
        return StateError(f"{name}: файл вложен слишком глубоко")
    if isinstance(exc, UnicodeDecodeError):
        return StateError(f"{name}: файл не в UTF-8")
    return StateError(f"{name}: {type(exc).__name__}")


class State:
    def __init__(self, store: Store | None = None) -> None:
        self.store = store or Store()
        self.root = self.store.root / "state"

    def _dir(self, namespace: str) -> Path:
        return self.root / check_namespace(namespace)

    def _path(self, namespace: str, key: str) -> Path:
        return self._dir(namespace) / f"{encode_key(check_key(key))}{SUFFIX}"

    @contextmanager
    def _locked(self, namespace: str) -> Iterator[None]:
        directory = self._dir(namespace)
        shared.ensure_dir(directory)
        try:
            with shared.exclusive_lock(directory / _LOCK_NAME):
                yield
        except shared.LockBusy:
            raise StateError("namespace занят другим процессом дольше десяти секунд") from None

    @staticmethod
    def _load(
        path: Path, namespace: str, key: str | None = None, by_name: bool = True
    ) -> StateRecord:
        try:
            text, writer = shared.read_text_owner(path, MAX_VALUE_BYTES)
        except FileNotFoundError as exc:
            raise Missing(shared.safe_name(path.name)) from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise _broken(shared.safe_name(path.name), exc) from None
        try:
            record = StateRecord.model_validate_json(text)
        except (ValidationError, RecursionError) as exc:
            raise _broken(shared.safe_name(path.name), exc) from None
        record.mark_writer(writer)
        if key is not None and record.key != key:
            raise KeyCollision(f"{shared.safe_name(path.name)}: имя файла занято другим ключом")
        if record.namespace != namespace or (
            by_name and path.name != encode_key(record.key) + SUFFIX
        ):
            raise StateError(
                f"{shared.safe_name(path.name)}: содержимое не соответствует имени файла"
            )
        return record

    def get(self, namespace: str, key: str) -> StateRecord | None:
        path = self._path(namespace, key)
        try:
            record = self._load(path, namespace, key)
        except (Missing, KeyCollision):
            return None  # absent, or another key owns that file name
        return record if record.alive(_now()) else None

    def list(self, namespace: str) -> tuple[list[StateRecord], list[str]]:
        """Live records of a namespace and one message per unreadable file."""
        records: list[StateRecord] = []
        errors: list[str] = []
        directory = self._dir(namespace)
        now = _now()
        try:
            paths = shared.list_files(directory, SUFFIX)
        except OSError as exc:
            return records, [f"{namespace}: {shared.reason(exc)}"]
        for path in paths:
            try:
                record = self._load(path, namespace)
            except Missing:
                continue
            except StateError as exc:
                errors.append(str(exc))
                continue
            if record.alive(now):
                records.append(record)
        return records, errors

    def namespaces(self) -> list[str]:
        return sorted(p.name for p in shared.subdirs(self.root) if NAMESPACE_RE.fullmatch(p.name))

    def namespaces_checked(self) -> tuple[list[str], list[str]]:
        """Namespaces and the reason `state/` could not be listed: a missing one is just empty."""
        found, problem = shared.subdirs_checked(self.root)
        names = sorted(p.name for p in found if NAMESPACE_RE.fullmatch(p.name))
        return names, [f"state: {problem}"] if problem else []

    def set(
        self, namespace: str, key: str, value: object, ttl_seconds: int | None = None
    ) -> tuple[StateRecord, bool]:
        """Write a record whole. Returns it and whether it is new. Raises StateError.

        Everything that can be refused is checked before the namespace directory exists, so a
        rejected write leaves nothing behind.
        """
        self._path(namespace, key)  # namespace and key
        ttl = check_ttl(ttl_seconds)
        checked = check_value(value)
        now = _now()
        probe = self._record(namespace, key, checked, now, now, current_actor(), ttl)
        self._render(probe)
        return self.update(namespace, key, lambda _: checked, ttl_seconds)

    def update(
        self,
        namespace: str,
        key: str,
        change: Callable[[dict[str, Any] | None], object],
        ttl_seconds: int | None = None,
    ) -> tuple[StateRecord, bool]:
        """Read, change and write one record under the namespace lock.

        `change` gets the live value (None when there is none) and returns the new value.
        """
        path = self._path(namespace, key)
        ttl = check_ttl(ttl_seconds)
        actor = current_actor()
        with self._locked(namespace):
            now = _now()  # after the lock: a waiting writer must not stamp an older time
            existing = self._existing(namespace, key, path, now, actor)
            value = check_value(change(existing.value if existing else None))
            created = existing.created if existing else now
            record = self._record(namespace, key, value, created, now, actor, ttl)
            self._write(path, self._render(record))
            self._sweep_tmp(path.parent)
        self._log("state_write", namespace, key, actor)
        return record, existing is None

    @staticmethod
    def _record(
        namespace: str,
        key: str,
        value: dict[str, Any],
        created: datetime,
        updated: datetime,
        actor: str | None,
        ttl: int | None,
    ) -> StateRecord:
        try:
            return StateRecord(
                namespace=namespace,
                key=key,
                value=value,
                created=created,
                updated=updated,
                by=actor,
                expires=updated + timedelta(seconds=ttl) if ttl else None,
            )
        except ValidationError:
            raise StateError("запись не прошла проверку (имя, ключ, автор или значение)") from None

    @staticmethod
    def _render(record: StateRecord) -> str:
        text = record.model_dump_json(indent=2) + "\n"
        if len(text.encode("utf-8")) > MAX_VALUE_BYTES:
            raise StateError(f"запись в файле больше {MAX_VALUE_BYTES // 1024} КБ")
        return text

    def _existing(
        self, namespace: str, key: str, path: Path, now: datetime, actor: str | None
    ) -> StateRecord | None:
        try:
            record = self._load(path, namespace, key)
        except Missing:
            return None
        except KeyCollision:
            try:
                other = self._load(path, namespace, by_name=False)
            except StateError:
                return None
            if other.alive(now):
                raise StateError("имя файла занято ключом, отличающимся регистром") from None
            # An expired record must not hold the name; it goes under its own file name.
            self._to_trash(namespace, path, encode_key(other.key) + SUFFIX)
            self._log("state_delete", namespace, other.key, actor)
            return None
        except StateError:
            return None  # unreadable: the write replaces it
        return record if record.alive(now) else None

    @staticmethod
    def _write(path: Path, text: str) -> None:
        shared.atomic_write(path, text, prefix=".write-", sync=True)

    @staticmethod
    def _sweep_tmp(directory: Path) -> None:
        """Temporary files of writers that died; a live writer holds the lock we hold now."""
        cutoff = time.time() - _STALE_TMP_SECONDS
        for tmp in shared.quiet_files(directory, ".tmp"):
            try:
                modified = shared.file_mtime(tmp)
                if tmp.name.startswith(".write-") and modified is not None and modified < cutoff:
                    shared.unlink(tmp)
            except OSError:
                continue

    def _to_trash(self, namespace: str, path: Path, name: str | None = None) -> None:
        trash = self.root / _TRASH / namespace
        shared.ensure_dir(trash)
        stamp = datetime.now(UTC).strftime(_STAMP)
        shared.move(path, trash / f"{stamp}__{name or path.name}")

    def delete(self, namespace: str, key: str) -> bool:
        """Move the record to `state/.trash/<namespace>/`. True when a live or broken one went."""
        path = self._path(namespace, key)
        actor = current_actor()  # a delete is a write
        if not shared.real_dir(self._dir(namespace)):
            return False  # nothing there: no directory and no lock file to leave behind
        with self._locked(namespace):
            try:
                live = self._load(path, namespace, key).alive(_now())
            except (Missing, KeyCollision):
                return False
            except StateError:
                live = True  # a broken file is removed like any other: out of the way, kept
            self._to_trash(namespace, path)  # an expired one is cleaned up too
        self._log("state_delete", namespace, key, actor)
        return live

    def _log(self, event: str, namespace: str, key: str, actor: str | None) -> None:
        """One line per write or delete, apart from the journal log read on every edit."""
        self.store._ensure()
        record = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "event": event,
            "namespace": namespace,
            "key": key,
            "by": actor,
        }
        shared.append_text(self.root / _LOG_NAME, json.dumps(record, ensure_ascii=False) + "\n")
