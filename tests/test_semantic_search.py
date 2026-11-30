"""Hybrid search against the fallback: journal `search`, `state_search`, CLI. Fake embedder."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from grabli import cli
from grabli.semantic import socket_path
from grabli.semantic_embed import MODEL
from grabli.server import do_search
from grabli.state import State
from grabli.state_search import do_state_search
from tests.semantic_kit import add_entry

# --- journal search -------------------------------------------------------------


def _journal(store):
    car = add_entry(
        store,
        "Автомобиль не заводился",
        "Сел аккумулятор.",
        project="garage",
        stack=["nestjs"],
    )
    other = add_entry(store, "Платёж ушёл дважды", "Нет идемпотентности.", kind="decision")
    return car, other


def test_without_a_daemon_search_is_lexical_as_before(short_home):
    car, _ = _journal(short_home)
    found = do_search(short_home, query="автомобиль")
    assert found["mode"] == "fts"
    assert [card["id"] for card in found["results"]] == [car.id]
    # A synonym the words do not share finds nothing without vectors.
    miss = do_search(short_home, query="машина")
    assert miss["found"] is False
    assert miss["mode"] == "fts"


def test_with_a_daemon_search_is_hybrid_and_finds_by_meaning(short_home, start_daemon):
    car, _ = _journal(short_home)
    start_daemon()
    found = do_search(short_home, query="машина")
    assert found["mode"] == "hybrid"
    assert found["results"][0]["id"] == car.id


def test_hybrid_keeps_the_card_format_and_the_exact_word_hits(short_home, start_daemon):
    car, other = _journal(short_home)
    before = do_search(short_home, query="платёж")["results"]
    start_daemon()
    after = do_search(short_home, query="платёж")["results"]
    assert set(before[0]) == set(after[0])  # the same fields, `score` is the only odd one
    assert after[0]["id"] == other.id == before[0]["id"]
    assert {card["id"] for card in after} <= {car.id, other.id}
    assert all(card["snippet"] for card in after)


def test_filters_apply_in_both_modes(short_home, start_daemon):
    car, other = _journal(short_home)

    def ids(**filters):
        result = do_search(short_home, query="автомобиль платёж", **filters)
        return result["mode"], {card["id"] for card in result.get("results", [])}

    assert ids(kind="decision") == ("fts", {other.id})
    assert ids(project="garage") == ("fts", {car.id})
    start_daemon()
    assert ids(kind="decision") == ("hybrid", {other.id})
    assert ids(project="garage") == ("hybrid", {car.id})
    assert ids(stack=["nestjs"]) == ("hybrid", {car.id})
    assert ids(project="nowhere")[1] == set()
    assert do_search(short_home, query="машина", project="nowhere")["found"] is False


def test_superseded_entries_stay_out_of_the_hybrid_results(short_home, start_daemon):
    old = add_entry(short_home, "Старая машина", "Текст.")
    new = add_entry(short_home, "Новая машина", "Текст.")
    short_home.save(old.model_copy(update={"superseded_by": new.id}))
    start_daemon()
    found = do_search(short_home, query="машина")
    assert [card["id"] for card in found["results"]] == [new.id]


def test_a_daemon_that_answers_with_an_error_is_the_fallback(short_home, start_daemon, monkeypatch):
    car, _ = _journal(short_home)
    start_daemon()
    monkeypatch.setattr("grabli.semantic.request", lambda *a, **k: {"ok": False, "error": "x"})
    found = do_search(short_home, query="автомобиль")
    assert found["mode"] == "fts"
    assert [card["id"] for card in found["results"]] == [car.id]


def test_the_search_log_keeps_its_format(short_home, start_daemon):
    car, _ = _journal(short_home)
    start_daemon()
    do_search(short_home, query="машина")
    import json

    last = json.loads(short_home.log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert set(last) == {"ts", "event", "query", "ids"}
    assert last["ids"][0] == car.id


# --- state search ---------------------------------------------------------------


def _records(store):
    state = State(store)
    state.set("pm", "task.XEN-123", {"focus": "Починить выгрузку отчётов", "owner": "dev-1"})
    state.set("pm", "pm.state", {"queue": ["ремонт машины", "ждать запчасти"], "notes": "Ёлка"})
    state.set("dev", "dev-1", {"now": "XEN-123", "next": "тесты"})


def test_state_search_without_a_daemon_matches_words_in_keys_and_values(short_home):
    _records(short_home)
    found = do_state_search(short_home, "XEN-123")
    assert found["mode"] == "fts"
    addresses = [(c["namespace"], c["key"]) for c in found["results"]]
    assert addresses == [("pm", "task.XEN-123"), ("dev", "dev-1")]  # the key beats a value
    card = found["results"][0]
    assert set(card) == {"namespace", "key", "updated", "by", "score", "snippet"}
    assert "owner" not in str(card)  # a value is not echoed, only a fragment


def test_state_search_folds_case_and_yo(short_home):
    _records(short_home)
    assert do_state_search(short_home, "ЁЛКА")["results"][0]["key"] == "pm.state"
    assert do_state_search(short_home, "елка")["results"][0]["key"] == "pm.state"
    assert do_state_search(short_home, "ВЫГРУЗКА")["results"][0]["key"] == "task.XEN-123"


def test_state_search_namespace_limit_and_misses(short_home):
    _records(short_home)
    assert [c["key"] for c in do_state_search(short_home, "XEN-123", "dev")["results"]] == ["dev-1"]
    assert len(do_state_search(short_home, "XEN-123", limit=1)["results"]) == 1
    miss = do_state_search(short_home, "kubernetes")
    assert miss["found"] is False and miss["mode"] == "fts" and "hint" in miss
    assert do_state_search(short_home, "   ")["found"] is False
    bad = do_state_search(short_home, "x", "../etc")
    assert bad["found"] is False and "namespace" in bad["error"]
    nothing = do_state_search(short_home, "x", "ghost")
    assert nothing["found"] is False


def test_state_search_snippet_is_short_and_expired_records_are_absent(short_home):
    state = State(short_home)
    state.set("pm", "long", {"text": "слово " * 200})
    state.set("pm", "gone", {"text": "слово"}, ttl_seconds=1)
    gone = short_home.root / "state" / "pm" / "gone.json"
    gone.write_text(
        gone.read_text(encoding="utf-8").replace(
            '"expires": "', '"expires": "2000-01-01T00:00:00Z", "was": "'
        ),
        encoding="utf-8",
    )  # damaged by hand: unreadable, must not break the search
    found = do_state_search(short_home, "слово")
    assert [c["key"] for c in found["results"]] == ["long"]
    assert len(found["results"][0]["snippet"]) <= 180
    assert found["warnings"]


def test_state_search_hides_expired_records(short_home):
    state = State(short_home)
    state.set("pm", "alive", {"text": "слово"})
    record, _ = state.set("pm", "gone", {"text": "слово"}, ttl_seconds=1)
    path = short_home.root / "state" / "pm" / "gone.json"
    expired = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            record.expires.isoformat().replace("+00:00", "Z"), expired.replace("+00:00", "Z")
        ),
        encoding="utf-8",
    )
    assert [c["key"] for c in do_state_search(short_home, "слово")["results"]] == ["alive"]


def test_state_search_with_a_daemon_is_hybrid_and_finds_by_meaning(short_home, start_daemon):
    _records(short_home)
    assert do_state_search(short_home, "автомобиль")["found"] is False
    start_daemon()
    found = do_state_search(short_home, "автомобиль")
    assert found["mode"] == "hybrid"
    assert found["results"][0]["key"] == "pm.state"
    exact = do_state_search(short_home, "XEN-123")
    assert exact["results"][0]["key"] == "task.XEN-123"  # words still win where they match
    assert [c["key"] for c in do_state_search(short_home, "автомобиль", "dev")["results"]] != [
        "pm.state"
    ]


def test_state_search_drops_what_vanished_since_the_daemon_looked(
    short_home, start_daemon, monkeypatch
):
    _records(short_home)
    start_daemon()
    real = State.get
    monkeypatch.setattr(
        State, "get", lambda self, ns, key: None if key == "pm.state" else real(self, ns, key)
    )
    keys = [c["key"] for c in do_state_search(short_home, "автомобиль")["results"]]
    assert "pm.state" not in keys


def test_state_search_without_a_daemon_honours_limits_above_the_pool(short_home):
    state = State(short_home)
    for number in range(25):
        state.set("pm", f"k{number:02}", {"text": "общее слово"})
    assert len(do_state_search(short_home, "слово", limit=20)["results"]) == 20
    assert len(do_state_search(short_home, "слово", limit=99)["results"]) == 20  # clamped


def test_state_search_failure_names_no_path(short_home, monkeypatch):
    def broken(self):
        raise PermissionError(13, "Permission denied", "/Users/someone/.grabli/state")

    monkeypatch.setattr(State, "namespaces_checked", broken)
    result = do_state_search(short_home, "слово")
    assert result["found"] is False
    assert "/Users" not in result["error"] and "grabli" not in result["error"]
    assert "PermissionError" in result["error"]


def test_hybrid_fills_the_limit(short_home, start_daemon):
    for number in range(25):
        add_entry(short_home, f"Платёж номер {number}", "Текст про платёж.")
    start_daemon()
    found = do_search(short_home, query="платёж", limit=20)
    assert found["mode"] == "hybrid" and len(found["results"]) == 20


def test_filters_keep_the_meaning_side_in_hybrid(short_home, start_daemon):
    for number in range(12):
        add_entry(short_home, f"Автомобиль номер {number}", "Текст.", project="alpha")
    beta = add_entry(
        short_home, "Починка авто после долгой зимы в гараже у соседа", "Текст.", project="beta"
    )
    start_daemon()
    found = do_search(short_home, query="машина", project="beta")
    assert found["mode"] == "hybrid"
    assert [card["id"] for card in found["results"]] == [beta.id]  # found by meaning alone
    assert do_search(short_home, query="машина")["results"][0]["project"] == "alpha"


# --- CLI ------------------------------------------------------------------------


def test_cli_state_search(short_home, start_daemon, capsys):
    _records(short_home)
    assert cli.main(["state", "search", "XEN-123", "--namespace", "dev"]) == 0
    out = capsys.readouterr()
    assert "dev/dev-1" in out.out and "pm/" not in out.out
    assert "hybrid" not in out.err
    assert cli.main(["state", "search", "ничегонет"]) == 0
    assert "Ничего не найдено" in capsys.readouterr().out

    start_daemon()
    assert cli.main(["state", "search", "автомобиль"]) == 0
    out = capsys.readouterr()
    assert "pm/pm.state" in out.out and "hybrid" in out.err
    assert cli.main(["state", "search", "x", "--namespace", "../x"]) == 1


def test_cli_semantic_status(short_home, start_daemon, capsys):
    assert cli.main(["semantic", "status"]) == 1
    assert "не запущен" in capsys.readouterr().out
    add_entry(short_home, "Про машину", "Текст.")
    start_daemon()
    assert cli.main(["semantic", "status"]) == 0
    out = capsys.readouterr().out
    assert "fake-bag-of-words" in out and "журнал 1" in out


def test_cli_journal_search_uses_the_daemon(short_home, start_daemon, capsys):
    car, _ = _journal(short_home)
    assert cli.main(["search", "машина"]) == 0
    assert "Ничего не найдено" in capsys.readouterr().out
    start_daemon()
    assert cli.main(["search", "машина"]) == 0
    out = capsys.readouterr()
    assert car.id in out.out and "hybrid" in out.err


def test_cli_semantic_serve_refuses_a_second_daemon(short_home, start_daemon, capsys):
    start_daemon()
    assert cli.main(["semantic", "serve"]) == 1  # fails at the socket, before any model
    assert "уже запущен" in capsys.readouterr().err


def test_cli_semantic_serve_explains_a_missing_extra(short_home, monkeypatch, capsys):
    import builtins

    real = builtins.__import__

    def refuse(name, *args, **kwargs):
        if name == "fastembed":
            raise ImportError(name)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", refuse)
    assert cli.main(["semantic", "serve"]) == 1
    assert "extra `semantic`" in capsys.readouterr().err
    assert not socket_path(short_home.root).exists()


# --- the real model -------------------------------------------------------------


@pytest.mark.real_model
def test_real_model_finds_by_meaning(short_home, start_daemon):
    pytest.importorskip("fastembed")
    from grabli.semantic_embed import FastEmbedder

    cache = os.environ.get("GRABLI_MODEL_CACHE")
    embedder = FastEmbedder(Path(cache) if cache else None)
    assert embedder.name == MODEL
    left = add_entry(short_home, "Отчёт считался без часового пояса", "Граница суток съехала.")
    add_entry(short_home, "Картинки не грузились", "CDN отдавал 404 на превью.")
    start_daemon(embedder)
    found = do_search(short_home, query="неправильное время в выгрузке за день")
    assert found["mode"] == "hybrid"
    assert found["results"][0]["id"] == left.id
