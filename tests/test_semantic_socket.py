"""Daemon lock and socket: who may start, who may remove what."""

from __future__ import annotations

import fcntl
import os
import socket
import stat
import threading
import time

import pytest

from grabli import cli, semantic
from grabli.semantic import SemanticError, socket_path
from grabli.semantic_server import Daemon
from grabli.server import do_search
from tests.semantic_kit import FakeEmbedder, add_entry

FAST = {"connect_timeout": 0.3, "reply_timeout": 0.4}


def _ids(found):
    return [item["id"] for item in found]


# --- socket -------------------------------------------------------------------


def test_run_directory_is_private_and_so_is_the_socket(short_home, start_daemon):
    start_daemon()
    path = socket_path(short_home.root)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_ISSOCK(path.stat().st_mode)


def test_loose_run_directory_is_tightened(short_home, start_daemon):
    run = socket_path(short_home.root).parent
    run.mkdir(parents=True, mode=0o755)
    os.chmod(run, 0o755)
    start_daemon()
    assert stat.S_IMODE(run.stat().st_mode) == 0o700


def test_a_second_daemon_does_not_displace_a_live_one(short_home, start_daemon):
    first = start_daemon()
    inode = socket_path(short_home.root).stat().st_ino
    second = Daemon(short_home, lambda: FakeEmbedder())
    with pytest.raises(SemanticError, match="уже запущен"):
        second.acquire()
    with pytest.raises(SemanticError, match="уже запущен"):
        second.serve_forever()
    assert socket_path(short_home.root).stat().st_ino == inode
    assert semantic.request(short_home.root, {"op": "status"})["ok"] is True
    first.stop()


def test_a_dead_socket_is_replaced(short_home, start_daemon):
    path = socket_path(short_home.root)
    path.parent.mkdir(parents=True)
    leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    leftover.bind(str(path))
    leftover.close()  # the file stays, nobody listens: what a killed daemon leaves
    assert path.exists()
    start_daemon()
    assert semantic.request(short_home.root, {"op": "status"})["ok"] is True


def test_something_that_is_not_a_socket_is_left_alone(short_home):
    path = socket_path(short_home.root)
    path.parent.mkdir(parents=True)
    path.write_text("precious", encoding="utf-8")
    with pytest.raises(SemanticError, match="не сокет"):
        Daemon(short_home, lambda: FakeEmbedder()).acquire()
    assert path.read_text(encoding="utf-8") == "precious"


def _acquire_when_free(daemon: Daemon) -> None:
    for _ in range(100):
        try:
            daemon.acquire()
            return
        except SemanticError:
            time.sleep(0.05)
    raise AssertionError("the lock was never released")


def test_stopping_removes_the_socket_and_only_ours(short_home, start_daemon):
    daemon = start_daemon()
    path = socket_path(short_home.root)
    daemon.stop()
    for _ in range(100):
        if not path.exists():
            break
        time.sleep(0.05)
    assert not path.exists()
    # A successor that took over meanwhile keeps its socket when the old one closes again.
    successor = Daemon(short_home, lambda: FakeEmbedder())
    _acquire_when_free(successor)
    successor._listen()
    try:
        assert path.exists()
        daemon.close()
        assert path.exists()
        assert semantic.request(short_home.root, {"op": "status"}) is None  # listening, not served
    finally:
        successor.close()
    assert not path.exists()


def test_the_lock_is_the_proof_of_life_not_the_socket(short_home):
    """A full backlog refuses connections on macOS; a start must not take that for death."""
    path = socket_path(short_home.root)
    path.parent.mkdir(parents=True)
    holder = os.open(short_home.root / "run" / "semantic.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(holder, fcntl.LOCK_EX)  # a live daemon's lock
    busy = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    busy.bind(str(path))
    busy.listen(0)
    queued = []
    try:
        for _ in range(8):  # fill the queue; further connects are refused or time out
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(0.2)
            try:
                probe.connect(str(path))
            except OSError:
                probe.close()
                break
            queued.append(probe)
        inode = path.stat().st_ino
        with pytest.raises(SemanticError, match="уже запущен"):
            Daemon(short_home, lambda: FakeEmbedder()).acquire()
        with pytest.raises(SemanticError, match="уже запущен"):
            Daemon(short_home, lambda: FakeEmbedder()).serve_forever()
        assert path.stat().st_ino == inode  # the first one's socket is still there
        assert semantic.daemon_state(short_home.root) == "busy"
    finally:
        for probe in queued:
            probe.close()
        busy.close()
        os.close(holder)


def _race_two_starts(short_home) -> tuple[list[Daemon], list[str]]:
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    daemons = [Daemon(short_home, lambda: FakeEmbedder()) for _ in range(2)]

    def run(daemon: Daemon) -> None:
        barrier.wait()
        try:
            daemon.serve_forever()
        except SemanticError:
            outcomes.append("refused")

    for daemon in daemons:
        threading.Thread(target=run, args=(daemon,), daemon=True).start()
    deadline = time.monotonic() + 10
    while not any(d.ready.is_set() for d in daemons) and time.monotonic() < deadline:
        time.sleep(0.01)
    while not outcomes and time.monotonic() < deadline:  # the loser retries the lock for 1 s
        time.sleep(0.02)
    return daemons, outcomes


def test_two_simultaneous_starts_leave_exactly_one_daemon(short_home):
    for _ in range(5):
        daemons, outcomes = _race_two_starts(short_home)
        assert outcomes == ["refused"]
        assert sum(d.ready.is_set() for d in daemons) == 1
        assert semantic.request(short_home.root, {"op": "status"})["ok"] is True
        for daemon in daemons:
            daemon.stop()
        path = socket_path(short_home.root)
        for _ in range(100):
            if not path.exists():
                break
            time.sleep(0.05)
        assert not path.exists()
        for _ in range(100):  # the lock is released last: the next round starts free
            if semantic.daemon_state(short_home.root) == "down":
                break
            time.sleep(0.05)


def test_no_socket_while_the_model_loads_and_status_says_so(short_home, capsys):
    release, started = threading.Event(), threading.Event()
    embedder = FakeEmbedder()

    def slow_model():
        started.set()
        release.wait(10)
        return embedder

    add_entry(short_home, "Про машину", "Текст.")
    daemon = Daemon(short_home, slow_model)
    thread = threading.Thread(target=daemon.serve_forever, daemon=True)
    thread.start()
    try:
        assert started.wait(5)
        assert not socket_path(short_home.root).exists()  # nothing to wait on
        assert semantic.daemon_state(short_home.root) == "loading"
        begun = time.monotonic()
        found = do_search(short_home, query="машина")  # real timeouts: 0.2 s and 2 s
        assert time.monotonic() - begun < 0.3
        assert found["mode"] == "fts"
        assert cli.main(["semantic", "status"]) == 1
        assert "грузит" in capsys.readouterr().out
    finally:
        release.set()
    assert daemon.ready.wait(10)
    assert do_search(short_home, query="машина")["mode"] == "hybrid"
    daemon.stop()
    thread.join(5)
    assert semantic.daemon_state(short_home.root) == "down"
    assert cli.main(["semantic", "status"]) == 1
    assert "не запущен" in capsys.readouterr().out


def test_a_path_too_long_for_a_socket_is_explained(short_home):
    deep = short_home.root / ("d" * 60) / ("e" * 60)
    with pytest.raises(SemanticError, match="сократи GRABLI_HOME"):
        Daemon(short_home, lambda: FakeEmbedder(), path=deep / "semantic.sock").acquire()


def test_a_failing_model_does_not_leave_a_socket_behind(short_home):
    def broken():
        raise SemanticError("нет модели")

    daemon = Daemon(short_home, broken)
    with pytest.raises(SemanticError, match="нет модели"):
        daemon.serve_forever()
    assert not socket_path(short_home.root).exists()
