"""`--json` read by a privileged service of a store that untrusted agents write to."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path

import pytest

from grabli import cli, shared
from grabli.models import EntryError
from grabli.search_tool import do_search
from grabli.server import build_server
from grabli.state_tools import do_state_namespaces, do_state_write
from grabli.store import Store


@pytest.fixture(autouse=True)
def _actor(monkeypatch):
    monkeypatch.setenv("GRABLI_ACTOR", "dev-1")


def _run(capsys, *argv: str) -> tuple[int, dict, str, str]:
    capsys.readouterr()
    code = cli.main(list(argv))
    out = capsys.readouterr()
    assert out.out.count("\n") == 1 and out.out.isascii()  # one ASCII line
    return code, json.loads(out.out), out.out, out.err


def _hide_bad_name(monkeypatch, directory: str, suffix: str) -> str:
    """A file whose name is not UTF-8 cannot be made on macOS: fake it in the listing."""
    bad = "\udcff" + suffix
    real_list, real_read = shared.list_files, shared.read_text_owner

    def listing(path, wanted):
        found = real_list(path, wanted)
        return [*found, Path(path) / bad] if Path(path).name == directory else found

    def reading(path, *args, **kwargs):
        if Path(path).name == bad:
            raise OSError(5, "Input/output error")
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(shared, "list_files", listing)
    monkeypatch.setattr(shared, "read_text_owner", reading)
    return bad


# --- 1: the output is ASCII, names are escaped ---------------------------------


def test_non_utf8_state_file_name_is_escaped_in_warnings(store, capsys, monkeypatch):
    do_state_write(store, "pm", "k", {"a": 1})
    _hide_bad_name(monkeypatch, "pm", ".json")
    code, data, raw, err = _run(capsys, "state", "list", "pm", "--json")
    assert (code, err) == (0, "")
    assert [row["key"] for row in data["keys"]] == ["k"]
    assert data["warnings"] == ["\\udcff.json: OSError"]
    assert "\udcff" not in raw


def test_non_utf8_entry_file_name_is_escaped_in_warnings(store, make_entry, capsys, monkeypatch):
    make_entry()
    _hide_bad_name(monkeypatch, "entries", ".md")
    code, data, _, err = _run(capsys, "search", "период", "--json")
    assert (code, err) == (0, "")
    assert data["found"] is True and any("\\udcff.md" in w for w in data["warnings"])


def test_line_separators_in_values_do_not_break_the_line(store, capsys):
    do_state_write(store, "pm", "k", {"note": "a b c\u0085d"})
    _, data, raw, _ = _run(capsys, "state", "get", "pm", "k", "--json")
    assert data["record"]["value"] == {"note": "a b c\u0085d"}  # still the same text
    assert not any(ch in raw for ch in "  \u0085")


# --- 2: reading writes nothing -------------------------------------------------


def _tree(root: Path) -> list[tuple[str, int, int]]:
    """Everything under the root but the personal index cache: name, mtime, size."""
    found = []
    for path in sorted(root.rglob("*")) if root.exists() else []:
        relative = path.relative_to(root)
        if relative.parts[0] == "cache":
            continue
        info = path.stat()
        found.append((str(relative), info.st_mtime_ns, info.st_size))
    return found


READS = [
    ["search", "период", "--json"],
    ["search", "период"],
    ["state", "search", "focus", "--json"],
    ["state", "search", "focus"],
    ["state", "list", "pm", "--json"],
    ["state", "get", "pm", "k", "--json"],
    ["state", "namespaces", "--json"],
    ["graph", "--no-similar"],
]


def test_reading_commands_leave_the_store_untouched(store, make_entry, capsys):
    make_entry()
    do_state_write(store, "pm", "k", {"focus": "x"})
    before = _tree(store.root)
    for argv in READS:
        assert cli.main(argv) == 0, argv
    assert _tree(store.root) == before


def test_reading_commands_do_not_create_a_missing_store(store, capsys):
    assert not store.root.exists()
    for argv in READS:
        assert cli.main(argv) == 0, argv
    assert _tree(store.root) == []


def test_search_json_does_not_touch_the_usage_log(store, make_entry, capsys, monkeypatch):
    make_entry()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("the CLI must not log a search")

    monkeypatch.setattr(Store, "log", forbidden)
    assert _run(capsys, "search", "период", "--json")[0] == 0


def test_mcp_search_survives_a_broken_log(store, make_entry, monkeypatch):
    make_entry()

    def broken(*_args, **_kwargs):
        raise shared.UnsafeFile(0, "журнал: ссылка")

    monkeypatch.setattr(Store, "log", broken)
    found = asyncio.run(build_server(store).call_tool("search", {"query": "период"}))
    assert found.structured_content["found"] is True


def test_mcp_search_still_logs(store, make_entry):
    make_entry()
    do_search(store, "период")
    assert '"event":"search"' in store.log_path.read_text(encoding="utf-8").replace(" ", "")


# --- 3: an unlistable state/ is a warning, not an empty list -------------------


def test_missing_state_directory_is_just_empty(store):
    assert do_state_namespaces(store) == {"namespaces": [], "warnings": []}


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_unreadable_state_directory_is_reported(store, capsys):
    do_state_write(store, "pm", "k", {"focus": "x"})
    state = store.root / "state"
    state.chmod(0)
    try:
        code, data, _, err = _run(capsys, "state", "namespaces", "--json")
        assert (code, err) == (0, "")
        assert data["namespaces"] == [] and "Permission denied" in data["warnings"][0]
        _, found, _, _ = _run(capsys, "state", "search", "focus", "--json")
        assert found["found"] is False and "Permission denied" in found["warnings"][0]
    finally:
        state.chmod(0o755)


def test_state_replaced_by_a_link_is_reported_in_shared_mode(shared_store, capsys):
    do_state_write(shared_store, "pm", "k", {"focus": "x"})
    state = shared_store.root / "state"
    moved = shared_store.root / "elsewhere"
    state.rename(moved)
    state.symlink_to(moved)
    _, data, _, _ = _run(capsys, "state", "namespaces", "--json")
    assert data["namespaces"] == [] and data["warnings"] and "state" in data["warnings"][0]
    _, found, _, _ = _run(capsys, "state", "search", "focus", "--json")
    assert found["found"] is False and found["warnings"]


def test_unusable_shared_root_is_nonzero_with_stderr_only(shared_store, capsys):
    os.chmod(shared_store.root, 0o755)  # the group lost rwx: what a misconfigured host looks like
    capsys.readouterr()
    assert cli.main(["state", "namespaces", "--json"]) == 1
    out = capsys.readouterr()
    assert out.out == "" and "Ошибка" in out.err


# --- 4: a search that could not run says so ------------------------------------


@pytest.mark.parametrize(
    "failure", [OSError(13, "Permission denied"), sqlite3.OperationalError("database is locked")]
)
def test_index_failure_is_an_error_in_the_json(store, make_entry, capsys, monkeypatch, failure):
    make_entry()

    def broken(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr("grabli.search_tool.Index", broken)
    code, data, _, err = _run(capsys, "search", "период", "--json")
    assert (code, err) == (0, "")
    assert data["found"] is False and data["error"] and data["hint"]


def test_nothing_found_has_no_error(store, make_entry, capsys):
    make_entry()
    _, data, _, _ = _run(capsys, "search", "kubernetes", "--json")
    assert data["found"] is False and "error" not in data


def test_unreadable_entry_by_id_is_an_error(store, monkeypatch):
    def broken(*_args, **_kwargs):
        raise EntryError("m-abcdef.md: файл повреждён")

    monkeypatch.setattr(Store, "get", broken)
    result = do_search(store, id="m-abcdef")
    assert result["found"] is False and "повреждён" in result["error"]


# --- 5: invalid UTF-8 in argv --------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["search", "a\udcffbc"],
        ["state", "search", "a\udcffbc"],
        ["state", "get", "pm", "a\udcffbc"],
        ["state", "list", "a\udcffbc"],
    ],
)
@pytest.mark.parametrize("as_json", [True, False])
def test_invalid_utf8_argument_is_not_a_traceback(store, make_entry, capsys, argv, as_json):
    make_entry()
    code = cli.main([*argv, "--json"] if as_json else argv)
    out = capsys.readouterr()
    assert code in (0, 1) and "Traceback" not in out.err
    if as_json:
        assert code == 0 and json.loads(out.out)["found"] is False


# --- 6: warnings are capped ----------------------------------------------------


def test_state_warnings_are_capped_with_a_counter(store, capsys):
    do_state_write(store, "pm", "k", {"focus": "x"})
    for number in range(20):
        (store.root / "state" / "pm" / f"b{number:02}{'x' * 240}.json").write_text("{")
    for argv in (["state", "list", "pm"], ["state", "search", "focus"]):
        _, data, _, _ = _run(capsys, *argv, "--json")
        assert len(data["warnings"]) == 5 and data["warnings_skipped"] == 15
        assert all(len(w) <= 300 for w in data["warnings"])


def test_journal_warnings_are_capped_with_a_counter(store, make_entry, capsys):
    make_entry()
    for number in range(20):
        (store.root / "entries" / f"m-bad{number}.md").write_text("не запись")
    _, data, _, _ = _run(capsys, "search", "период", "--json")
    assert len(data["warnings"]) == 5 and data["warnings_skipped"] == 15


def test_no_counter_when_nothing_was_skipped(store, capsys):
    do_state_write(store, "pm", "k", {"focus": "x"})
    _, data, _, _ = _run(capsys, "state", "list", "pm", "--json")
    assert "warnings_skipped" not in data


# --- 7: the shapes are fixed ---------------------------------------------------


def test_list_shape(store, capsys):
    do_state_write(store, "pm", "k", {"focus": "x"})
    assert set(_run(capsys, "state", "list", "pm", "--json")[1]) == {"found", "keys", "warnings"}
    empty = _run(capsys, "state", "list", "nope", "--json")[1]
    assert empty == {"found": False, "keys": [], "warnings": []}
    bad = _run(capsys, "state", "list", "Bad NS", "--json")[1]
    assert set(bad) == {"found", "error", "keys", "warnings"} and bad["keys"] == []


def test_get_shape(store, capsys):
    do_state_write(store, "pm", "k", {"focus": "x"})
    assert set(_run(capsys, "state", "get", "pm", "k", "--json")[1]) == {"found", "record"}
    assert _run(capsys, "state", "get", "pm", "nope", "--json")[1] == {"found": False}
    assert set(_run(capsys, "state", "get", "Bad NS", "k", "--json")[1]) == {"found", "error"}


@pytest.mark.parametrize(
    "argv",
    [
        ["state", "search", "focus"],
        ["state", "search", "nothing-like-it"],
        ["state", "search", " "],
        ["state", "search", "x", "--namespace", "Bad NS"],
        ["search", "период"],
        ["search", "kubernetes"],
        ["search", " "],
    ],
)
def test_search_always_has_warnings(store, make_entry, capsys, argv):
    make_entry()
    do_state_write(store, "pm", "k", {"focus": "x"})
    assert _run(capsys, *argv, "--json")[1]["warnings"] == []
