"""Shared mode: logs and entry files of other accounts must not take delivery down."""

from __future__ import annotations

import json
import time
import tracemalloc
from pathlib import Path

import pytest

from grabli import capture, shared_base, status
from grabli.index import Index
from grabli.models import EntryError
from grabli.state import State
from tests.semantic_kit import add_entry


@pytest.fixture
def either(request, tmp_path, monkeypatch):
    """The same check in plain and in shared mode."""
    if request.param == "shared":
        return request.getfixturevalue("shared_store")
    return request.getfixturevalue("store")


both = pytest.mark.parametrize("either", ["plain", "shared"], indirect=True)


# --- MEDIUM-2: logs are read by their tails ----------------------------------------


def _line(session="s1", ids=("m-aaaaaa",), event="session_start") -> str:

    return json.dumps({"event": event, "session_id": session, "ids": list(ids)}) + "\n"


def test_a_sparse_log_costs_a_tail_not_its_size(shared_store):
    with shared_store.log_path.open("wb") as handle:
        handle.truncate(600 * 1024 * 1024)
    shared_store.log_path.chmod(0o660)
    with shared_store.log_path.open("a") as handle:
        handle.write("\n" + _line())
    tracemalloc.start()
    try:
        shown = shared_store.shown_ids("s1")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert shown == {"m-aaaaaa"} and peak < 40 * 1024 * 1024


def test_only_the_tail_of_a_big_log_counts_and_long_lines_are_dropped(shared_store):
    filler = _line(session="other", ids=("m-zzzzzz",)) * 1000
    with shared_store.log_path.open("w") as handle:
        handle.write(_line(ids=("m-first1",)))
        handle.write("x" * (shared_base.LOG_LINE_MAX + 10) + "\n")
        for _ in range(shared_base.LOG_TAIL_BYTES // len(filler) + 2):
            handle.write(filler)
        handle.write(_line(ids=("m-last11",)))
    assert shared_store.shown_ids("s1") == {"m-last11"}  # the head is past the tail


def test_the_activity_log_and_the_capture_log_are_bounded_too(shared_store):
    for path in (shared_store.activity_path, shared_store.log_path):
        with path.open("wb") as handle:
            handle.truncate(600 * 1024 * 1024)
    tracemalloc.start()
    try:
        assert status._events(shared_store) == []
        assert isinstance(capture._seen(shared_store), set)
        assert tracemalloc.get_traced_memory()[1] < 40 * 1024 * 1024
    finally:
        tracemalloc.stop()


# --- MEDIUM-3: one bad file or line must not turn delivery off -------------------------


def _entry_file(store, body: str, name="m-abcdef") -> Path:
    store._ensure()
    path = store.entries_dir / f"{name}.md"
    path.write_text(body, encoding="utf-8")
    return path


@both
def test_deeply_nested_yaml_is_a_warning_not_a_crash(either):
    _entry_file(
        either, "---\nid: m-abcdef\nkind: mistake\ntitle: " + "[" * 100000 + "\n---\ntext\n"
    )
    add_entry(either, "Хорошая запись", "Текст.")
    entries, errors = either.load()
    assert len(entries) == 1 and len(errors) == 1
    with pytest.raises(EntryError):
        either.get("m-abcdef")
    with Index(either) as index:
        assert index.errors


TITLES = [
    "Обёртка: *args теряются",
    "Rust: &str vs String",
    "foo(a, *b)",
    "[*.ts]",
    "Правило: **kwargs",
    "&first и *second",
    "*star в начале",
]


@both
def test_titles_with_stars_and_ampersands_are_saved_and_read_back(either):
    for number, title in enumerate(TITLES):
        add_entry(either, title, f"Текст номер {number}.")
    entries, errors = either.load()
    assert errors == [] and sorted(e.title for e in entries) == sorted(TITLES)


@pytest.mark.parametrize(
    "front",
    [
        "a: &a [1, 2]\nb: *a",
        "a: !!seq &a [x]\nb: *a",
        "x: {a: &a {k: 1}, b: {c: *a}}",
        "a: &a [x]\nb: [*a, *a]",
    ],
)
def test_a_real_alias_is_the_error_of_that_one_file(shared_store, front):
    _entry_file(shared_store, f"---\nid: m-abcdef\n{front}\n---\ntext\n")
    add_entry(shared_store, "Хорошая запись", "Текст.")
    entries, errors = shared_store.load()
    assert len(entries) == 1 and len(errors) == 1 and "aliases" in errors[0]


def test_aliases_that_would_expand_without_bound_are_refused_fast(shared_store):
    levels = ["a0: &a0 [x, x, x, x, x, x, x, x, x, x]"]
    for n in range(1, 12):
        levels.append(f"a{n}: &a{n} [" + ", ".join([f"*a{n - 1}"] * 10) + "]")
    _entry_file(shared_store, "---\nid: m-abcdef\n" + "\n".join(levels) + "\n---\ntext\n")
    started = time.monotonic()
    entries, errors = shared_store.load()
    assert entries == [] and "aliases" in errors[0] and time.monotonic() - started < 2


def test_the_plain_mode_still_loads_aliases_as_it_always_did(store):
    _entry_file(
        store,
        "---\nid: m-abcdef\nkind: mistake\ntitle: abc\ncreated: 2026-01-01\n"
        "last_verified: 2026-01-01\nstack: &s [a]\npaths: *s\n---\ntext\n",
    )
    entries, errors = store.load()
    assert len(entries) == 1 and errors == []


@both
def test_odd_log_lines_are_skipped(either):
    either._ensure()
    lines = ["[1]\n", "1\n", '"s"\n', "null\n", "[" * 100000 + "\n", '{"ids": "m-abcdef"}\n']
    lines += ['{"session_id": "s1", "event": "session_start", "ids": "abc"}\n', _line()]
    either.log_path.write_text("".join(lines), encoding="utf-8")
    assert either.shown_ids("s1") == {"m-aaaaaa"}
    either.activity_path.write_text("".join(lines), encoding="utf-8")
    assert status._events(either) == []
    either.log_path.write_text(
        '[1]\n{"event": "compact_capture", "titles": [1, "t"]}\n' + "[" * 100000 + "\n"
    )
    assert "t" in capture._seen(either)


def test_a_deeply_nested_state_record_is_a_warning(shared_store):
    State(shared_store).set("pm", "good", {"a": 1})
    folder = shared_store.root / "state" / "pm"
    (folder / "deep.json").write_text('{"value": ' + "[" * 100000, encoding="utf-8")
    records, errors = State(shared_store).list("pm")
    assert [r.key for r in records] == ["good"] and len(errors) == 1


# --- LOW-3: a file of another account is not quoted --------------------------------


def test_errors_name_the_kind_of_problem_never_the_content(shared_store):
    mark = "SECRET-MARK"
    _entry_file(shared_store, f"---\nid: m-abcdef\ntitle: [unclosed {mark}\n---\nbody\n")
    other = f"---\nid: m-zzzzzz\nkind: mistake\ntitle: {mark}\n---\nb\n"
    _entry_file(shared_store, other, "m-abcdee")  # the id differs from the file name
    wrong = "---\nid: d-quoted\nkind: mistake\ntitle: abc\ncreated: 2026-01-01\n"
    wrong += "last_verified: 2026-01-01\n---\nb\n"  # the validator would quote the id
    _entry_file(shared_store, wrong, "m-cccccc")
    _, errors = shared_store.load()
    assert len(errors) == 3
    assert mark not in "".join(errors) and "d-quoted" not in "".join(errors)
