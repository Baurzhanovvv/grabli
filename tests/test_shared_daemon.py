"""Shared mode: whom the daemon and its clients trust."""

from __future__ import annotations

import os
import pwd
import shutil
import socket
import struct
import tempfile
from pathlib import Path

import pytest

from grabli import cli, semantic, shared, shared_daemon
from grabli.semantic import SemanticError
from grabli.store import Store
from tests.semantic_kit import add_entry
from tests.test_shared import _own_daemon

# --- MEDIUM-4: the daemon of another account is not talked to ----------------------------


def test_peer_uid_is_the_real_peer():
    server, client = socket.socketpair(socket.AF_UNIX)
    with server, client:
        assert shared_daemon.peer_uid(client) == os.geteuid()


def test_only_the_named_account_is_a_daemon(tmp_path, monkeypatch):
    previous = os.umask(0o007)
    store, daemon, thread = _own_daemon(tmp_path, monkeypatch, True)
    me = pwd.getpwuid(os.geteuid()).pw_name
    try:
        ask = lambda: semantic.search(store.root, "отчёт", scope="all")  # noqa: E731
        assert ask()
        monkeypatch.setattr(shared_daemon, "peer_uid", lambda _s: os.geteuid() + 1)
        assert ask() is None  # the socket is held by someone else: as if there were no daemon
        monkeypatch.undo()
        monkeypatch.setenv("GRABLI_SHARED", "1")
        monkeypatch.setenv("GRABLI_HOME", str(store.root))
        monkeypatch.setenv("GRABLI_DAEMON_USER", "no-such-account-xyz")
        assert ask() is None
        monkeypatch.delenv("GRABLI_DAEMON_USER")
        assert ask() is None  # nothing inside the tree anchors trust: no variable, no daemon
        monkeypatch.setenv("GRABLI_DAEMON_USER", me)
        assert ask()
        if os.geteuid() != 0:
            monkeypatch.setenv("GRABLI_DAEMON_USER", "root")
            assert ask() is None
    finally:
        daemon.stop()
        thread.join(5)
        os.umask(previous)
        shutil.rmtree(store.root, ignore_errors=True)


def test_semantic_status_says_why_a_shared_client_ignores_the_daemon(
    shared_store, monkeypatch, capsys
):
    monkeypatch.delenv("GRABLI_DAEMON_USER", raising=False)
    assert cli.main(["semantic", "status"]) == 1
    assert "GRABLI_DAEMON_USER" in capsys.readouterr().out


@pytest.fixture
def short_shared(tmp_path, monkeypatch):
    """A shared root with a path short enough for a unix socket."""
    root = Path(tempfile.mkdtemp(prefix="gr")).resolve()
    os.chmod(root, 0o2770)
    monkeypatch.setenv("GRABLI_HOME", str(root))
    monkeypatch.setenv("GRABLI_SHARED", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    yield Store(root)
    shutil.rmtree(root, ignore_errors=True)


def _daemon_for(store, **options):
    from grabli.semantic_server import Daemon
    from tests.semantic_kit import FakeEmbedder

    return Daemon(store, FakeEmbedder, **options)


def test_a_shared_daemon_refuses_to_start_for_the_wrong_account(short_shared, monkeypatch):
    monkeypatch.delenv("GRABLI_DAEMON_USER", raising=False)
    with pytest.raises(SemanticError, match="GRABLI_DAEMON_USER"):
        _daemon_for(short_shared).acquire()
    assert not (short_shared.root / "run").exists()
    monkeypatch.setenv("GRABLI_DAEMON_USER", "root" if os.geteuid() else "nobody")
    with pytest.raises(SemanticError, match="GRABLI_DAEMON_USER"):
        _daemon_for(short_shared).acquire()
    assert not (short_shared.root / "run").exists()


def test_a_shared_daemon_refuses_a_run_directory_or_files_that_are_not_ours(
    short_shared, monkeypatch
):
    monkeypatch.setenv("GRABLI_DAEMON_USER", pwd.getpwuid(os.geteuid()).pw_name)
    first = _daemon_for(short_shared)
    first.acquire()
    first.close()  # leaves run/ made by us, sticky
    (short_shared.root / "run" / "semantic.sock").write_text("stale")
    real = os.geteuid()
    monkeypatch.setattr(shared_daemon.os, "geteuid", lambda: real + 1)  # "another account" owns it
    monkeypatch.setattr(shared_daemon, "daemon_uid", lambda: real + 1)
    with pytest.raises(SemanticError, match="принадлежит"):
        _daemon_for(short_shared).acquire()
    monkeypatch.undo()
    monkeypatch.setenv("GRABLI_SHARED", "1")
    monkeypatch.setenv("GRABLI_DAEMON_USER", pwd.getpwuid(os.geteuid()).pw_name)
    monkeypatch.setenv("GRABLI_HOME", str(short_shared.root))
    os.chmod(short_shared.root / "run", 0o2770)  # a run/ that is not sticky is refused
    monkeypatch.setattr(shared_daemon, "ensure_dir", lambda *_a, **_k: None)
    with pytest.raises(SemanticError, match="sticky"):
        _daemon_for(short_shared).acquire()


def test_a_foreign_file_in_run_is_refused_with_a_hint(short_shared, monkeypatch):
    monkeypatch.setenv("GRABLI_DAEMON_USER", pwd.getpwuid(os.geteuid()).pw_name)
    shared.ensure_dir(short_shared.root / "run", shared.RUN_MODE)
    (short_shared.root / "run" / "semantic.sock").write_text("stale")
    real = os.stat

    def foreign(path, *a, **k):
        result = real(path, *a, **k)
        if path == "semantic.sock":
            fields = list(result)
            fields[4] = result.st_uid + 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(shared_daemon.os, "stat", foreign)
    with pytest.raises(SemanticError, match="semantic.sock"):
        _daemon_for(short_shared).acquire()


def test_the_peer_uid_is_read_unsigned_and_a_platform_without_it_is_untrusted(monkeypatch):
    class Fake:
        def getsockopt(self, *_a):
            return struct.pack("iII", 7, 3_000_000_000, 5)

    monkeypatch.setattr(shared_daemon.sys, "platform", "linux")
    monkeypatch.setattr(shared_daemon.socket, "SO_PEERCRED", 17, raising=False)
    assert shared_daemon.peer_uid(Fake()) == 3_000_000_000
    monkeypatch.delattr(shared_daemon.socket, "SO_PEERCRED")  # a platform without the option
    monkeypatch.setenv("GRABLI_SHARED", "1")
    monkeypatch.setenv("GRABLI_DAEMON_USER", pwd.getpwuid(os.geteuid()).pw_name)
    assert shared_daemon.trusted_peer(Fake()) is False


def test_plain_mode_does_not_check_the_peer(short_home, start_daemon, monkeypatch):
    monkeypatch.delenv("GRABLI_SHARED", raising=False)
    monkeypatch.setattr(shared_daemon, "peer_uid", lambda _s: -1)
    add_entry(short_home, "Отчёт без периода", "Период передавать явно.")
    start_daemon()
    assert semantic.search(short_home.root, "отчёт", scope="journal")
