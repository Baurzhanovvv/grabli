"""Shared mode: what another account wrote is not trusted (links, FIFOs, huge files)."""

from __future__ import annotations

import io
import os
import stat

import pytest

from grabli import graph, hooks, shared
from grabli.index import Index
from grabli.models import EntryError
from grabli.server import do_propose, do_search
from grabli.state import State
from grabli.state_search import do_state_search
from grabli.state_tools import do_state_read, do_state_write
from grabli.store import mode
from tests.semantic_kit import add_entry

# --- files of other accounts are not trusted -----------------------------------


def _entry_file(store, entry_id="m-abcdef"):
    store._ensure()
    return store.entries_dir / f"{entry_id}.md"


def test_a_fifo_in_place_of_an_entry_is_skipped_and_does_not_hang(shared_store):
    add_entry(shared_store, "Хорошая запись", "Текст.")
    os.mkfifo(_entry_file(shared_store))
    entries, errors = shared_store.load()
    assert len(entries) == 1 and len(errors) == 1 and "m-abcdef.md" in errors[0]
    assert str(shared_store.root) not in errors[0]
    with Index(shared_store) as index:
        assert index.errors and index.search("запись")
    assert do_search(shared_store, "хорошая")["warnings"]
    with pytest.raises(EntryError):
        shared_store.get("m-abcdef")
    assert "не прочитана" in do_search(shared_store, id="m-abcdef")["hint"]


def test_a_link_in_place_of_an_entry_does_not_hand_out_the_target(shared_store, tmp_path):
    secret = tmp_path / "other-service.md"
    secret.write_text("---\nid: m-abcdef\n---\nthe other file\n", encoding="utf-8")
    _entry_file(shared_store).symlink_to(secret)
    entries, errors = shared_store.load()
    assert entries == [] and len(errors) == 1 and "ссылка" in errors[0]
    assert "other file" not in repr(errors)


def test_a_huge_file_in_place_of_an_entry_is_not_read(shared_store):
    path = _entry_file(shared_store)
    with path.open("wb") as handle:
        handle.truncate(512 * 1024 * 1024)  # sparse: a read would be half a gigabyte of zeros
    entries, errors = shared_store.load()
    assert entries == [] and "больше" in errors[0]


def test_a_huge_state_file_a_link_and_a_fifo_are_warnings_not_failures(shared_store, tmp_path):
    state = State(shared_store)
    state.set("pm", "good", {"a": 1})
    folder = shared_store.root / "state" / "pm"
    with (folder / "huge.json").open("wb") as handle:
        handle.truncate(512 * 1024 * 1024)
    (folder / "link.json").symlink_to(tmp_path / "target.json")
    os.mkfifo(folder / "pipe.json")
    (folder / "dir.json").mkdir()
    result = do_state_read(shared_store, "pm")
    assert [k["key"] for k in result["keys"]] == ["good"]
    assert len(result["warnings"]) == 4
    assert all(str(shared_store.root) not in w for w in result["warnings"])
    assert do_state_search(shared_store, "good")["warnings"]
    graph_result = graph.build_graph(shared_store, similar=False)
    assert graph_result["counts"]["skipped"] == 4
    assert do_state_read(shared_store, "pm", "pipe")["found"] is False
    assert do_state_write(shared_store, "pm", "pipe", {"a": 1})["status"] == "saved"
    assert state.get("pm", "pipe").value == {"a": 1}  # a write replaces the bad file


def test_a_linked_directory_is_not_entered(shared_store, tmp_path):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "k.json").write_text("{}", encoding="utf-8")
    (shared_store.root / "state").mkdir()
    (shared_store.root / "state" / "linked").symlink_to(foreign)
    state = State(shared_store)
    assert state.namespaces() == []
    assert state.list("linked")[1] and not state.list("linked")[0]
    assert do_state_write(shared_store, "linked", "k", {"a": 1})["status"] == "rejected"
    assert not any(foreign.iterdir()) or [p.name for p in foreign.iterdir()] == ["k.json"]


def test_a_linked_entries_directory_is_not_read_or_written(shared_store, tmp_path):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    shared_store.root.joinpath("entries").symlink_to(foreign)
    entries, errors = shared_store.load()
    assert entries == [] and errors
    with pytest.raises(shared.UnsafeFile):
        do_propose(shared_store, "mistake", "Новая запись", "Текст записи.")
    assert list(foreign.iterdir()) == []


def test_a_linked_log_is_not_followed(shared_store, tmp_path):
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("keep\n", encoding="utf-8")
    shared_store.root.joinpath("log.jsonl").symlink_to(target)
    with pytest.raises(OSError):
        shared_store.log("x")
    assert target.read_text(encoding="utf-8") == "keep\n"
    assert shared_store.shown_ids("s1") == set()


def test_a_fifo_as_the_mode_file_or_the_log_does_not_hang_the_hooks(shared_store):
    os.mkfifo(shared_store.root / "mode")
    os.mkfifo(shared_store.root / "log.jsonl")
    assert mode() == "auto"
    assert shared_store.shown_ids("s1") == set()
    shared_store.root.joinpath("log.jsonl").unlink()
    assert hooks.run("stop", stdin=io.StringIO("{}"), stdout=io.StringIO()) == 0


def test_the_reader_stops_at_the_limit_plus_one(shared_store):
    path = shared_store.root / "f"
    path.write_bytes(b"x" * 10)
    assert shared.read_text(path, 10) == "x" * 10
    path.write_bytes(b"x" * 11)
    with pytest.raises(shared.UnsafeFile, match="больше"):
        shared.read_text(path, 10)


def test_the_plain_mode_reads_as_it_always_did(store, monkeypatch, tmp_path):
    monkeypatch.delenv("GRABLI_SHARED", raising=False)
    target = tmp_path / "t.json"
    target.write_text("hello", encoding="utf-8")
    link = tmp_path / "l.json"
    link.symlink_to(target)
    assert shared.read_text(link, 1) == "hello"  # no limit, links followed: unchanged
    assert shared.read_text_owner(link) == ("hello", None)


def test_the_plain_mode_creates_files_as_before(store, monkeypatch):
    monkeypatch.delenv("GRABLI_SHARED", raising=False)
    previous = os.umask(0o022)
    try:
        State(store).set("pm", "k", {"a": 1})
        path = store.root / "state" / "pm" / "k.json"
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600  # mkstemp, as before
        assert not stat.S_IMODE(os.stat(store.root / "state").st_mode) & stat.S_ISGID
    finally:
        os.umask(previous)
