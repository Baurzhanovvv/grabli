"""Edge cases found in review: names, rejected writes, empty queries, the gitignore, limits."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from grabli import cli
from grabli.server import do_propose
from grabli.state import State, StateError, StateRecord
from grabli.state_checks import ACTOR_RE, NAMESPACE_RE, check_namespace
from grabli.state_search import do_state_search
from grabli.state_tools import do_state_delete, do_state_read, do_state_write


@pytest.fixture(autouse=True)
def _no_actor(monkeypatch):
    monkeypatch.delenv("GRABLI_ACTOR", raising=False)


def _state_dirs(store):
    root = store.root / "state"
    names = sorted(p.name for p in root.iterdir()) if root.is_dir() else []
    return [name for name in names if not name.startswith(".")]  # the log is not a namespace


# --- an empty query -----------------------------------------------------------


def test_state_search_always_says_its_mode(store):
    for query in ("", "   ", "слово"):
        assert do_state_search(store, query)["mode"] == "fts"
    assert do_state_search(store, "x", "../etc")["mode"] == "fts"


def test_cli_state_search_with_an_empty_query_has_no_traceback(store, capsys):
    assert cli.main(["state", "search", ""]) == 1
    out = capsys.readouterr()
    assert "query" in out.err and "Traceback" not in out.err + out.out


# --- names that end in a newline ----------------------------------------------


def test_a_trailing_newline_is_not_a_valid_name(store):
    assert NAMESPACE_RE.fullmatch("pm\n") is None and ACTOR_RE.fullmatch("a\n") is None
    with pytest.raises(StateError):
        check_namespace("pm\n")
    for call in (
        lambda: do_state_write(store, "pm\n", "k", {"a": 1}),
        lambda: do_state_delete(store, "pm\n", "k"),
    ):
        assert call()["status"] == "rejected"
    assert do_state_read(store, "pm\n", "k")["found"] is False
    assert _state_dirs(store) == []  # no directory with a newline in its name


def test_a_directory_with_a_newline_is_not_a_namespace(store):
    (store.root / "state" / "pm\n").mkdir(parents=True)
    (store.root / "state" / "ok").mkdir()
    assert State(store).namespaces() == ["ok"]


def test_a_validation_error_is_a_rejection_without_details(store, monkeypatch):
    try:
        StateRecord.model_validate({"namespace": "SECRET-INPUT"})
    except ValidationError as exc:
        error = exc

    def fail(self, *args, **kwargs):
        raise error

    monkeypatch.setattr(State, "set", fail)
    result = do_state_write(store, "pm", "k", {"a": 1})
    assert result["status"] == "rejected"
    assert "SECRET-INPUT" not in str(result) and "ValidationError" not in str(result)


# --- rejected writes leave nothing behind ---------------------------------------


def test_delete_of_a_missing_record_creates_no_directory(store):
    assert do_state_delete(store, "ghost", "k") == {"status": "not_found"}
    assert State(store).delete("ghost", "k") is False
    assert _state_dirs(store) == []


def test_rejected_writes_create_no_directory(store):
    secret = "sk-" + "a1B2" * 8
    refused = [
        do_state_write(store, "pm", "k", {"token": secret}),
        do_state_write(store, "pm", "k", {"a": "x" * (256 * 1024 + 10)}),
        do_state_write(store, "pm", "k", {"a": "x" * (256 * 1024 - 50)}),  # fits as a value,
        do_state_write(store, "pm", "k", {"a": 1}, ttl_seconds=0),  # but not as a file
    ]
    assert [r["status"] for r in refused] == ["rejected"] * 4
    assert _state_dirs(store) == []
    assert do_state_write(store, "pm", "k", {"a": 1})["status"] == "saved"
    assert _state_dirs(store) == ["pm"]


# --- the home gitignore ---------------------------------------------------------


def test_gitignore_covers_the_daemon_run_directory(store, tmp_path):
    do_state_write(store, "pm", "k", {"a": 1})
    lines = (store.root / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "run/" in lines


def test_an_old_gitignore_learns_about_run(tmp_path):
    from grabli.store import Store

    home = tmp_path / "old"
    home.mkdir()
    (home / ".gitignore").write_text("cache/\nlog.jsonl\n", encoding="utf-8")
    Store(home).log("x")
    assert "run/" in (home / ".gitignore").read_text(encoding="utf-8").splitlines()


# --- the body limit is in bytes ----------------------------------------------------


def test_body_limit_counts_bytes_not_characters(store):
    section = "## Что случилось\n"
    too_big = do_propose(store, "mistake", "Длинная запись", section + "я" * 33_000)
    assert too_big["status"] == "rejected" and "64 КБ" in too_big["reason"]  # 66 KB in bytes
    fits = do_propose(store, "mistake", "Запись в пределах", section + "я" * 30_000)
    assert fits["status"] != "rejected"  # 60 KB
    ascii_big = do_propose(store, "mistake", "Длинная латиницей", section + "a" * 70_000)
    assert ascii_big["status"] == "rejected"
