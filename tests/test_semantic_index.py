"""Index synchronization and the client side of the socket."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import threading
import time

import pytest

from grabli import semantic
from grabli.semantic import socket_path
from grabli.semantic_index import VectorIndex
from grabli.state import State
from tests.semantic_kit import FakeEmbedder, add_entry

FAST = {"connect_timeout": 0.3, "reply_timeout": 0.4}


def _ids(found):
    return [item["id"] for item in found]


# --- index synchronization ------------------------------------------------------


def test_sync_adds_changes_and_removes_documents(short_home):
    embedder = FakeEmbedder()
    index = VectorIndex(short_home, embedder)
    first = add_entry(short_home, "Первая запись про машину", "Текст раз.")
    second = add_entry(short_home, "Вторая запись про деньги", "Текст два.")
    index.sync()
    assert index.counts() == {"journal": 2, "state": 0}
    assert len(embedder.embedded) == 2

    index.sync()  # nothing changed: nothing is embedded again
    assert len(embedder.embedded) == 2

    path = short_home.entries_dir / f"{second.id}.md"
    path.write_text(path.read_text(encoding="utf-8").replace("Текст два.", "Совсем другое."))
    index.sync()
    assert len(embedder.embedded) == 3  # exactly the changed one
    assert "Совсем другое." in embedder.embedded[-1]

    (short_home.entries_dir / f"{first.id}.md").unlink()
    index.sync()
    assert index.counts() == {"journal": 1, "state": 0}
    assert [row[1] for row in index.search(embedder.query("машина"), "all", None, 5)] == [second.id]


def test_superseded_entries_are_not_indexed(short_home):
    old = add_entry(short_home, "Старое решение про платёж", "Текст.")
    new = add_entry(short_home, "Новое решение про платёж", "Текст.")
    index = VectorIndex(short_home, FakeEmbedder())
    index.sync()
    assert index.counts()["journal"] == 2
    short_home.save(old.model_copy(update={"superseded_by": new.id}))
    index.sync()
    assert index.counts()["journal"] == 1


def test_broken_files_are_skipped(short_home):
    good = add_entry(short_home, "Хорошая запись про машину", "Текст.")
    (short_home.entries_dir / "m-zzzzzz.md").write_text("---\nнет такого\n", encoding="utf-8")
    state_dir = short_home.root / "state" / "pm"
    State(short_home).set("pm", "ok", {"text": "машина"})
    (state_dir / "broken.json").write_text("{not json", encoding="utf-8")
    index = VectorIndex(short_home, FakeEmbedder())
    index.sync()
    assert index.counts() == {"journal": 1, "state": 1}
    assert good.id in {row[1] for row in index.search([1.0] * 1024, "journal", None, 5)}


def test_state_changes_expiry_and_vanishing_namespaces(short_home, monkeypatch):
    embedder = FakeEmbedder()
    index = VectorIndex(short_home, embedder)
    state = State(short_home)
    state.set("pm", "keep", {"focus": "машина"})
    state.set("pm", "temp", {"focus": "деньги"}, ttl_seconds=60)
    state.set("dev", "only", {"focus": "ремонт"})
    index.sync()
    assert index.counts()["state"] == 3

    state.set("pm", "keep", {"focus": "платёж"})  # a changed value is embedded again
    before = len(embedder.embedded)
    index.sync()
    assert len(embedder.embedded) == before + 1
    assert "платёж" in embedder.embedded[-1]
    assert "pm/keep" in embedder.embedded[-1]  # the address is part of what is embedded

    state.set("pm", "keep", {"focus": "платёж"}, ttl_seconds=120)  # only the expiry moves
    before = len(embedder.embedded)
    index.sync()
    assert len(embedder.embedded) == before

    later = time.time() + 90  # the 60-second record has expired, the 120-second one has not
    monkeypatch.setattr("grabli.semantic_index.time.time", lambda: later)
    index.sync()
    assert {row[1] for row in index.search([1.0] * 1024, "state", None, 10)} == {
        "pm/keep",
        "dev/only",
    }

    state.delete("pm", "keep")
    state.delete("pm", "temp")
    shutil.rmtree(short_home.root / "state" / "dev")  # a whole namespace gone
    index.sync()
    assert index.counts()["state"] == 0


def test_an_unchanged_index_does_not_reread_the_files(short_home, monkeypatch):
    add_entry(short_home, "Запись про машину", "Текст.")
    State(short_home).set("pm", "k", {"a": "b"})
    index = VectorIndex(short_home, FakeEmbedder())
    index.sync()

    reads: list[str] = []
    real_load, real_list = type(short_home).load, State.list
    monkeypatch.setattr(
        type(short_home), "load", lambda self, *a, **k: reads.append("journal") or real_load(self)
    )
    monkeypatch.setattr(State, "list", lambda self, ns: reads.append(ns) or real_list(self, ns))
    index.sync()
    assert reads == []

    State(short_home).set("pm", "k2", {"a": "c"})  # one namespace changes: only it is read
    index.sync()
    assert reads == ["pm"]


def test_the_index_survives_a_restart_and_follows_the_model(short_home):
    add_entry(short_home, "Запись про машину", "Текст.")
    first = FakeEmbedder()
    VectorIndex(short_home, first).sync()
    assert len(first.embedded) == 1

    again = FakeEmbedder()
    index = VectorIndex(short_home, again)
    index.sync()
    assert again.embedded == []  # vectors came from the cache
    assert index.counts()["journal"] == 1

    other = FakeEmbedder()
    other.name = "another-model"  # type: ignore[misc]
    rebuilt = VectorIndex(short_home, other)
    rebuilt.sync()
    assert len(other.embedded) == 1  # a different model invalidates every vector


def test_a_damaged_cache_is_rebuilt(short_home):
    add_entry(short_home, "Запись про машину", "Текст.")
    VectorIndex(short_home, FakeEmbedder()).sync()
    (short_home.cache_dir / "semantic.sqlite").write_bytes(b"this is not a database" * 100)
    embedder = FakeEmbedder()
    index = VectorIndex(short_home, embedder)
    index.sync()
    assert index.counts()["journal"] == 1
    assert len(embedder.embedded) == 1


def test_a_failing_model_keeps_the_daemon_answering(short_home, start_daemon):
    add_entry(short_home, "Старая запись про машину", "Текст.")
    daemon = start_daemon()
    embedder = daemon.embedder
    fresh = add_entry(short_home, "Новая запись про машину", "Текст.")

    embedder.broken = True
    found = semantic.search(short_home.root, "машина", scope="journal")
    assert fresh.id not in _ids(found) and len(found) == 1  # the old index, not an error

    embedder.broken = False
    assert fresh.id in _ids(semantic.search(short_home.root, "машина", scope="journal"))


def _same_mtime_rewrite(path, text, in_place: bool) -> None:
    before = path.stat()
    if in_place:
        with path.open("r+", encoding="utf-8") as handle:
            handle.write(text)
    else:
        temp = path.with_suffix(".tmp")
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


@pytest.mark.parametrize("in_place", [False, True])
def test_a_rewrite_of_the_same_length_and_mtime_is_seen(short_home, in_place):
    entry = add_entry(short_home, "Запись про машину", "Текст раз.")
    index = VectorIndex(short_home, FakeEmbedder())
    index.sync()
    path = short_home.entries_dir / f"{entry.id}.md"
    original = path.read_text(encoding="utf-8")
    mtime = path.stat().st_mtime_ns
    changed = original.replace("Текст раз.", "Текст два.")
    assert len(changed.encode()) == len(original.encode()) and changed != original
    _same_mtime_rewrite(path, changed, in_place)
    assert path.stat().st_mtime_ns == mtime  # the one thing the old signature looked at

    after_restart = FakeEmbedder()
    fresh = VectorIndex(short_home, after_restart)  # the cache outlives the process
    fresh.sync()
    assert len(after_restart.embedded) == 1
    assert "Текст два." in after_restart.embedded[0]


def test_a_state_rewrite_of_the_same_length_and_mtime_is_seen(short_home):
    state = State(short_home)
    state.set("pm", "k", {"text": "aaaa"})
    index = VectorIndex(short_home, FakeEmbedder())
    index.sync()
    path = short_home.root / "state" / "pm" / "k.json"
    _same_mtime_rewrite(path, path.read_text(encoding="utf-8").replace("aaaa", "bbbb"), False)
    embedder = FakeEmbedder()
    VectorIndex(short_home, embedder).sync()
    assert any("bbbb" in text for text in embedder.embedded)


def test_a_vector_that_does_not_decode_rebuilds_the_index(short_home):
    add_entry(short_home, "Запись про машину", "Текст.")
    add_entry(short_home, "Запись про деньги", "Текст.")
    VectorIndex(short_home, FakeEmbedder()).sync()
    db = sqlite3.connect(short_home.cache_dir / "semantic.sqlite")
    db.execute("UPDATE docs SET vector = x'0102030405'")  # 5 bytes: not whole floats
    db.commit()
    db.close()
    embedder = FakeEmbedder()
    index = VectorIndex(short_home, embedder)  # must not raise
    index.sync()
    assert index.counts()["journal"] == 2 and len(embedder.embedded) == 2


def test_vectors_of_different_sizes_rebuild_the_index(short_home):
    add_entry(short_home, "Запись про машину", "Текст.")
    add_entry(short_home, "Запись про деньги", "Текст.")
    VectorIndex(short_home, FakeEmbedder()).sync()
    db = sqlite3.connect(short_home.cache_dir / "semantic.sqlite")
    db.execute("UPDATE docs SET vector = x'00000000' WHERE doc = (SELECT doc FROM docs LIMIT 1)")
    db.commit()
    db.close()
    embedder = FakeEmbedder()
    index = VectorIndex(short_home, embedder)
    index.sync()
    assert len(embedder.embedded) == 2
    assert index.search([1.0] * 1024, "all", None, 5)  # and a search does not blow up


# --- client -------------------------------------------------------------------


def test_no_socket_means_no_semantics_and_no_exception(short_home):
    started = time.monotonic()
    assert semantic.request(short_home.root, {"op": "status"}) is None
    assert semantic.search(short_home.root, "x", scope="all") is None
    assert semantic.neighbors(short_home.root, "journal", "m-aaaaaa") is None
    assert time.monotonic() - started < 0.5
    missing = short_home.root / "no" / "such" / "home"
    assert semantic.search(missing, "x", scope="all") is None


def _fake_daemon(root, behaviour):
    """A listening socket whose `behaviour(conn)` runs per connection, in a thread."""
    path = socket_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(4)
    server.settimeout(0.2)
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                behaviour(conn)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()

    def close():
        stop.set()
        thread.join(2)
        server.close()

    return close


def test_a_hung_daemon_is_given_up_on_in_time(short_home):
    release = threading.Event()
    close = _fake_daemon(short_home.root, lambda conn: release.wait(3))  # reads, never replies
    try:
        started = time.monotonic()
        assert semantic.search(short_home.root, "x", scope="all", **FAST) is None
        assert time.monotonic() - started < 1.5
    finally:
        release.set()
        close()


def test_a_daemon_that_never_accepts_is_given_up_on_in_time(short_home):
    path = socket_path(short_home.root)
    path.parent.mkdir(parents=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)  # connections queue up in the backlog and nobody answers
    try:
        started = time.monotonic()
        assert semantic.search(short_home.root, "x", scope="all", **FAST) is None
        assert time.monotonic() - started < 1.5
    finally:
        server.close()


@pytest.mark.parametrize(
    "answer",
    [
        b"not json\n",
        b"[1]\n",
        b'{"ok": false, "error": "internal"}\n',
        b'{"ok": true}\n',
        b'{"ok": true, "results": "no"}\n',
        b'{"ok": true, "results": [1, 2]}\n',
        b"",
    ],
)
def test_nonsense_from_the_daemon_is_no_semantics(short_home, answer):
    close = _fake_daemon(short_home.root, lambda conn: (conn.recv(4096), conn.sendall(answer)))
    try:
        assert semantic.search(short_home.root, "x", scope="all", **FAST) is None
    finally:
        close()


def test_a_slow_trickling_reply_hits_the_overall_deadline(short_home):
    def trickle(conn):
        conn.recv(4096)
        for _ in range(20):
            try:
                conn.sendall(b" ")  # never a newline
            except OSError:
                return
            time.sleep(0.1)

    close = _fake_daemon(short_home.root, trickle)
    try:
        started = time.monotonic()
        assert semantic.request(short_home.root, {"op": "status"}, **FAST) is None
        assert time.monotonic() - started < 1.2
    finally:
        close()


def test_request_line_carries_the_query_and_the_payload_is_json(short_home):
    seen: list[bytes] = []

    def record(conn):
        seen.append(conn.recv(65536))
        conn.sendall(json.dumps({"ok": True, "results": []}).encode() + b"\n")

    close = _fake_daemon(short_home.root, record)
    try:
        assert (
            semantic.search(short_home.root, "привет", scope="state", limit=7, namespace="pm") == []
        )
    finally:
        close()
    assert json.loads(seen[0]) == {
        "op": "search",
        "query": "привет",
        "limit": 7,
        "scope": "state",
        "namespace": "pm",
    }


def test_main_package_imports_no_heavy_modules():
    import subprocess
    import sys

    code = (
        "import sys, grabli.cli, grabli.server, grabli.hooks, grabli.semantic_server, "
        "grabli.semantic_cli\n"
        "heavy = {'fastembed', 'numpy', 'onnxruntime', 'tokenizers'}\n"
        "assert not heavy & {m.split('.')[0] for m in sys.modules}, sorted(sys.modules)\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-500:]


def test_generation_grows_only_when_the_documents_change(short_home):
    embedder = FakeEmbedder()
    index = VectorIndex(short_home, embedder)
    add_entry(short_home, "Первая запись про машину", "Текст раз.")
    index.sync()
    gen = index.generation
    index.sync()  # nothing changed
    assert index.generation == gen

    add_entry(short_home, "Вторая запись про деньги", "Текст два.")
    embedder.broken = True  # the sync fails again and again, and changes nothing
    for _ in range(3):
        with pytest.raises(RuntimeError):
            index.sync()
        assert index.generation == gen

    embedder.broken = False
    index.sync()
    assert index.generation > gen
    gen = index.generation
    (short_home.entries_dir / next(short_home.entries_dir.glob("*.md")).name).unlink()
    index.sync()
    assert index.generation > gen
