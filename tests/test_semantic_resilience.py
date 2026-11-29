"""Stopping while loading, a document the model chokes on, and lock retries."""

from __future__ import annotations

import fcntl
import os
import signal
import threading
import time

import pytest

from grabli import cli, semantic
from grabli.semantic import SemanticError, lock_path, socket_path, state_path
from grabli.semantic_index import VectorIndex
from grabli.semantic_server import Daemon
from grabli.state import State
from tests.semantic_kit import FakeEmbedder, add_entry


def _run(daemon: Daemon) -> threading.Thread:
    thread = threading.Thread(target=daemon.serve_forever, daemon=True)
    thread.start()
    return thread


def _nothing_left(store) -> None:
    assert not socket_path(store.root).exists()
    assert not state_path(store.root).exists()
    assert semantic.daemon_state(store.root) == "down"  # the lock is released


# --- stopping before the daemon is ready ---------------------------------------


def test_stop_while_the_model_loads_leaves_nothing(short_home):
    loading = threading.Event()
    embedder = FakeEmbedder()

    def slow_model():
        loading.set()
        time.sleep(0.5)
        return embedder

    daemon = Daemon(short_home, slow_model)
    thread = _run(daemon)
    assert loading.wait(5)
    daemon.stop()
    thread.join(5)
    assert not thread.is_alive() and not daemon.ready.is_set()
    _nothing_left(short_home)


def test_stop_between_indexing_batches_leaves_nothing(short_home):
    for number in range(40):  # three batches of 16
        add_entry(short_home, f"Запись номер {number}", "Текст.")
    embedder = FakeEmbedder()
    embedder.delay = 0.3
    daemon = Daemon(short_home, lambda: embedder)
    thread = _run(daemon)
    while embedder.calls == 0:
        time.sleep(0.01)
    daemon.stop()
    thread.join(5)
    assert not thread.is_alive() and not daemon.ready.is_set()
    assert 0 < embedder.calls < 3  # it did not finish the index
    _nothing_left(short_home)


def test_sigterm_during_loading_exits_with_code_zero(short_home, monkeypatch):
    def slow_factory(store):
        def make():
            os.kill(os.getpid(), signal.SIGTERM)  # the handler runs in this, the main thread
            time.sleep(5)
            raise AssertionError("the signal did not interrupt the load")

        return make

    monkeypatch.setattr("grabli.semantic_cli._embedder_factory", slow_factory)
    before = signal.getsignal(signal.SIGTERM)
    started = time.monotonic()
    assert cli.main(["semantic", "serve"]) == 0
    assert time.monotonic() - started < 3
    assert signal.getsignal(signal.SIGTERM) is before  # handlers are put back
    _nothing_left(short_home)


# --- a document the model chokes on -------------------------------------------


def test_one_bad_document_does_not_block_the_rest_and_is_not_retried(short_home):
    good = [add_entry(short_home, f"Хорошая запись {n}", "Текст.") for n in range(20)]
    bad = add_entry(short_home, "Плохая запись", "Тут ЯД внутри.")
    State(short_home).set("pm", "ok", {"text": "машина"})
    embedder = FakeEmbedder()
    embedder.poison = "ЯД"
    index = VectorIndex(short_home, embedder)
    index.sync()  # the poisoned one is in a batch with others: no raise, progress kept
    assert index.counts() == {"journal": 20, "state": 1}
    assert len(index.skipped) == 1

    calls = embedder.calls
    index.sync()  # the group's files did not change: nothing is tried again
    assert embedder.calls == calls

    path = short_home.entries_dir / f"{bad.id}.md"  # touch another file of the group
    other = short_home.entries_dir / f"{good[0].id}.md"
    other.write_text(other.read_text(encoding="utf-8") + "\nещё строка\n", encoding="utf-8")
    index.sync()
    assert embedder.calls == calls + 1  # one batch for the changed doc; the bad one is skipped
    assert len(index.skipped) == 1

    short_home.save(bad.model_copy(update={"body": "Теперь всё в порядке."}))
    embedder.poison = None
    index.sync()  # its fingerprint changed: it is tried again, and now it goes in
    assert index.counts()["journal"] == 21 and index.skipped == {}
    assert path.exists()


def test_skipped_documents_survive_a_restart_and_show_in_status(short_home, start_daemon):
    add_entry(short_home, "Хорошая запись", "Текст.")
    add_entry(short_home, "Плохая запись", "Тут ЯД внутри.")
    embedder = FakeEmbedder()
    embedder.poison = "ЯД"
    VectorIndex(short_home, embedder).sync()
    again = FakeEmbedder()
    again.poison = "ЯД"
    index = VectorIndex(short_home, again)
    index.sync()
    assert again.calls == 0 and len(index.skipped) == 1  # not tried again after a restart

    daemon = start_daemon(embedder=again)
    assert semantic.request(short_home.root, {"op": "status"})["skipped"] == 1
    daemon.stop()


def test_a_dead_model_is_not_taken_for_a_bad_document(short_home):
    add_entry(short_home, "Запись раз", "Текст.")
    add_entry(short_home, "Запись два", "Текст.")
    embedder = FakeEmbedder()
    embedder.broken = True
    index = VectorIndex(short_home, embedder)
    with pytest.raises(RuntimeError):
        index.sync()
    assert index.skipped == {}  # nothing was blamed on a document
    embedder.broken = False
    index.sync()
    assert index.counts()["journal"] == 2


def test_a_failing_group_does_not_stop_the_other_groups(short_home):
    add_entry(short_home, "Журнальная запись", "Текст.")
    State(short_home).set("pm", "k", {"text": "state"})
    State(short_home).set("dev", "k", {"text": "state"})
    embedder = FakeEmbedder()
    # Journal texts and the liveness probe fail: a dead model as far as the journal can tell.
    embedder.fail_if = lambda texts: any("Журнальная" in t or "проверка" in t for t in texts)
    index = VectorIndex(short_home, embedder)
    with pytest.raises(RuntimeError):
        index.sync()
    assert index.counts() == {"journal": 0, "state": 2}  # the state groups were still synced


def test_a_poisoned_batch_costs_the_others_no_second_pass(short_home):
    for n in range(10):
        add_entry(short_home, f"Запись {n}", "Текст.")
    add_entry(short_home, "Ядовитая запись", "ЯД")
    embedder = FakeEmbedder()
    embedder.poison = "ЯД"
    index = VectorIndex(short_home, embedder)
    index.sync()
    texts = [t for t in embedder.embedded if "проверка" not in t]  # not the liveness probe
    assert len(texts) == 10 and len(set(texts)) == 10  # each good text exactly once


# --- the lock -----------------------------------------------------------------


def _hold(root, how: int, seconds: float) -> threading.Thread:
    run = lock_path(root).parent
    run.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path(root), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, how)

    def release():
        time.sleep(seconds)
        os.close(fd)

    thread = threading.Thread(target=release, daemon=True)
    thread.start()
    return thread


def test_a_status_probe_holding_the_lock_briefly_does_not_block_a_start(short_home):
    holder = _hold(short_home.root, fcntl.LOCK_SH, 0.4)  # what a `status` probe does
    daemon = Daemon(short_home, lambda: FakeEmbedder())
    started = time.monotonic()
    daemon.acquire()  # waits it out instead of deciding "already running"
    assert 0.3 < time.monotonic() - started < 1.0
    daemon.close()
    holder.join(2)


def test_a_real_holder_is_still_reported_after_the_wait(short_home):
    holder = _hold(short_home.root, fcntl.LOCK_EX, 2.5)
    started = time.monotonic()
    with pytest.raises(SemanticError, match="уже запущен"):
        Daemon(short_home, lambda: FakeEmbedder()).acquire()
    assert 0.9 < time.monotonic() - started < 2.0  # about the one second of the production value
    holder.join(5)
