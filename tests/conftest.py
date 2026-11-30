from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
from datetime import date
from pathlib import Path

import pytest

from grabli import shared_base
from grabli.models import Entry
from grabli.semantic_server import Daemon
from grabli.store import Store
from tests.semantic_kit import FakeEmbedder


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """No test may touch the real ~/.grabli, whether or not it asks for `store`."""
    monkeypatch.setenv("GRABLI_HOME", str(tmp_path / "home"))


@pytest.fixture(autouse=True)
def _keep_process_state():
    """`cli.main` in shared mode sets umask 007 for the process and remembers the old one."""
    umask = os.umask(0)
    os.umask(umask)
    remembered = list(shared_base._ORIGINAL_UMASK)
    yield
    os.umask(umask)
    shared_base._ORIGINAL_UMASK[:] = remembered


@pytest.fixture
def store(tmp_path, monkeypatch) -> Store:
    # The queue is the opt-in mode; tests of the default (auto) mode live in test_auto.py.
    monkeypatch.setenv("GRABLI_MODE", "review")
    monkeypatch.setattr("grabli.cli._human", lambda: True)  # tests act as a person at a terminal
    return Store()


@pytest.fixture
def make_entry(store):
    def _make(pending: bool = False, **overrides) -> Entry:
        kind = overrides.get("kind", "mistake")
        fields = {
            "id": store.new_id(kind),
            "kind": kind,
            "title": "YTD без привязки к отчётному периоду",
            "project": "finance-app",
            "stack": ["nestjs", "postgres"],
            "paths": ["**/reports/**"],
            "created": date(2026, 11, 1),
            "last_verified": date(2026, 11, 1),
            "body": "## Что случилось\nОтчёт суммировал от начала календарного года.",
            **overrides,
        }
        entry = Entry.model_validate(fields)
        store.save(entry, pending=pending)
        return entry

    return _make


@pytest.fixture
def repo_file(tmp_path) -> str:
    """Path of a file inside a NestJS repo that the default entry's globs match."""
    root = tmp_path / "svc"
    (root / ".git").mkdir(parents=True)
    (root / "package.json").write_text('{"dependencies": {"@nestjs/core": "11"}}', encoding="utf-8")
    return str(root / "src" / "reports" / "ytd.service.ts")


@pytest.fixture
def shared_store(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    root.mkdir()
    os.chmod(root, 0o2770)
    monkeypatch.setenv("GRABLI_HOME", str(root))
    monkeypatch.setenv("GRABLI_SHARED", "1")
    monkeypatch.setenv("GRABLI_ACTOR", "dev-1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))  # the account's own cache
    monkeypatch.delenv("GRABLI_MODE", raising=False)
    previous = os.umask(0o007)  # what `shared.enter` does at the start of every process
    yield Store(root)
    os.umask(previous)


# --- semantic search ----------------------------------------------------------


@pytest.fixture
def short_home(monkeypatch):
    """A GRABLI_HOME short enough for a unix socket (pytest's tmp_path is not)."""
    home = Path(tempfile.mkdtemp(prefix="gr")).resolve()
    monkeypatch.setenv("GRABLI_HOME", str(home))
    yield Store(home)
    shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def start_daemon(short_home):
    """Start daemons in threads on the short home; they are stopped after the test."""
    running: list[tuple[Daemon, threading.Thread]] = []

    def start(embedder=None, **options) -> Daemon:
        embedder = embedder or FakeEmbedder()
        daemon = Daemon(short_home, lambda: embedder, **options)
        daemon.embedder = embedder  # type: ignore[attr-defined]
        thread = threading.Thread(target=daemon.serve_forever, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not daemon.ready.is_set() and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert daemon.ready.is_set(), "the daemon did not come up"
        running.append((daemon, thread))
        return daemon

    yield start
    for daemon, thread in running:
        daemon.stop()
        thread.join(5)
