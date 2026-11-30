"""`--json` on the CLI: the same dict the MCP tool returns, alone on stdout."""

from __future__ import annotations

import asyncio
import json

import pytest

from grabli import cli
from grabli.server import build_server
from grabli.state_tools import do_state_write


def _mcp(store, tool: str, arguments: dict) -> dict:
    return asyncio.run(build_server(store).call_tool(tool, arguments)).structured_content


def _run(capsys, *argv: str) -> tuple[int, dict, str]:
    """Exit code, stdout parsed whole as one JSON object, stderr."""
    capsys.readouterr()
    code = cli.main(list(argv))
    out = capsys.readouterr()
    assert out.out.endswith("\n") and out.out.count("\n") == 1  # one line, nothing else
    return code, json.loads(out.out), out.err


@pytest.fixture(autouse=True)
def _no_actor(monkeypatch):
    monkeypatch.setenv("GRABLI_ACTOR", "dev-1")


@pytest.fixture
def seeded(store):
    do_state_write(store, "pm", "XEN-1", {"focus": "отчёт по периоду"})
    do_state_write(store, "pm", "XEN-2", {"focus": "миграции"})
    do_state_write(store, "ops", "deploy", {"focus": "выкладка"})
    return store


def test_namespaces(seeded, capsys):
    code, data, err = _run(capsys, "state", "namespaces", "--json")
    assert (code, err) == (0, "")
    assert data == {"namespaces": ["ops", "pm"], "warnings": []}


def test_namespaces_empty(store, capsys):
    assert _run(capsys, "state", "namespaces", "--json")[1] == {"namespaces": [], "warnings": []}


def test_list_matches_mcp(seeded, capsys):
    code, data, err = _run(capsys, "state", "list", "pm", "--json")
    assert (code, err) == (0, "")
    assert data == _mcp(seeded, "state_read", {"namespace": "pm"})
    assert sorted(row["key"] for row in data["keys"]) == ["XEN-1", "XEN-2"]
    assert set(data["keys"][0]) == {"key", "updated", "by"}


def test_list_of_a_missing_namespace_is_found_false(store, capsys):
    code, data, _ = _run(capsys, "state", "list", "nope", "--json")
    assert code == 0 and data == _mcp(store, "state_read", {"namespace": "nope"})
    assert data["found"] is False and data["keys"] == []


def test_list_with_a_bad_file_puts_it_into_warnings(seeded, capsys):
    (seeded.root / "state" / "pm" / "bad.json").write_text("{not json", encoding="utf-8")
    code, data, err = _run(capsys, "state", "list", "pm", "--json")
    assert code == 0 and err == ""  # nothing for a human beside the JSON
    assert data == _mcp(seeded, "state_read", {"namespace": "pm"})
    assert len(data["warnings"]) == 1 and "bad" in data["warnings"][0]
    assert len(data["keys"]) == 2


def test_get_matches_mcp(seeded, capsys):
    code, data, err = _run(capsys, "state", "get", "pm", "XEN-1", "--json")
    assert (code, err) == (0, "")
    assert data == _mcp(seeded, "state_read", {"namespace": "pm", "key": "XEN-1"})
    assert data["found"] is True and data["record"]["value"] == {"focus": "отчёт по периоду"}
    assert "writer" not in data["record"]


def test_get_missing_is_found_false_with_exit_zero(seeded, capsys):
    code, data, err = _run(capsys, "state", "get", "pm", "nope", "--json")
    assert (code, data, err) == (0, {"found": False}, "")


@pytest.mark.parametrize(("namespace", "key"), [("Bad NS", "k"), ("pm", ".."), ("pm", "")])
def test_get_validation_error_is_inside_the_json(seeded, capsys, namespace, key):
    code, data, err = _run(capsys, "state", "get", namespace, key, "--json")
    assert (code, err) == (0, "")
    assert data == _mcp(seeded, "state_read", {"namespace": namespace, "key": key})
    assert data["found"] is False and data["error"]


def test_list_validation_error_is_inside_the_json(seeded, capsys):
    code, data, _ = _run(capsys, "state", "list", "Bad NS", "--json")
    assert code == 0 and data["found"] is False and data["error"]


def test_dash_values_go_after_double_dash(seeded, capsys):
    do_state_write(seeded, "pm", "-x", {"focus": "дефис"})
    code, data, _ = _run(capsys, "state", "get", "--json", "pm", "--", "-x")
    assert code == 0 and data["found"] is True and data["record"]["key"] == "-x"
    code, data, _ = _run(capsys, "state", "search", "--json", "--", "--help")
    assert code == 0 and data["found"] is False and "error" not in data
    code, data, _ = _run(capsys, "search", "--json", "--", "--help")
    assert code == 0 and data["found"] is False


def test_dash_value_without_double_dash_is_an_argparse_error(seeded):
    with pytest.raises(SystemExit) as stop:
        cli.main(["state", "get", "pm", "-x", "--json"])
    assert stop.value.code == 2


def test_state_search_matches_mcp(seeded, capsys):
    code, data, err = _run(capsys, "state", "search", "миграции", "--json")
    assert (code, err) == (0, "")
    assert data == _mcp(seeded, "state_search", {"query": "миграции"})
    assert [(c["namespace"], c["key"]) for c in data["results"]] == [("pm", "XEN-2")]

    narrow = _run(
        capsys, "state", "search", "focus", "--namespace", "ops", "--limit", "1", "--json"
    )
    assert narrow[1] == _mcp(
        seeded, "state_search", {"query": "focus", "namespace": "ops", "limit": 1}
    )
    assert [c["key"] for c in narrow[1]["results"]] == ["deploy"]


def test_state_search_empty_query_and_bad_namespace_exit_zero(seeded, capsys):
    code, data, _ = _run(capsys, "state", "search", " ", "--json")
    assert code == 0 and data == _mcp(seeded, "state_search", {"query": " "})
    code, data, _ = _run(capsys, "state", "search", "x", "--namespace", "Bad NS", "--json")
    assert code == 0 and data["found"] is False and data["error"]


def test_state_search_warnings_stay_inside_the_json(seeded, capsys):
    (seeded.root / "state" / "pm" / "bad.json").write_text("{not json", encoding="utf-8")
    code, data, err = _run(capsys, "state", "search", "миграции", "--json")
    assert code == 0 and err == ""
    assert data == _mcp(seeded, "state_search", {"query": "миграции"})
    assert data["warnings"]


def test_journal_search_matches_mcp(store, make_entry, capsys):
    make_entry()
    args = ["search", "отчетный период YTD", "--kind", "mistake", "--stack", "nestjs"]
    code, data, err = _run(capsys, *args, "--project", "finance-app", "--limit", "3", "--json")
    assert (code, err) == (0, "")
    assert data == _mcp(
        store,
        "search",
        {
            "query": "отчетный период YTD",
            "kind": "mistake",
            "project": "finance-app",
            "stack": ["nestjs"],
            "limit": 3,
        },
    )
    assert data["found"] is True and data["results"][0]["project"] == "finance-app"


def test_journal_search_miss_and_empty_query_exit_zero(store, make_entry, capsys):
    make_entry()
    code, data, _ = _run(capsys, "search", "kubernetes", "--project", "other", "--json")
    assert code == 0 and data["found"] is False and "фильтры" in data["hint"]
    code, data, _ = _run(capsys, "search", "  ", "--json")
    assert code == 0 and data == _mcp(store, "search", {"query": "  "})


def test_journal_search_bad_file_goes_to_warnings(store, make_entry, capsys):
    make_entry()
    (store.root / "entries" / "m-broken.md").write_text("не запись", encoding="utf-8")
    code, data, err = _run(capsys, "search", "период", "--json")
    assert code == 0 and err == ""
    assert data["warnings"] and data["found"] is True


def test_shared_mode_adds_writer(shared_store, capsys):
    do_state_write(shared_store, "pm", "k", {"a": 1})
    _, listed, _ = _run(capsys, "state", "list", "pm", "--json")
    assert listed == _mcp(shared_store, "state_read", {"namespace": "pm"})
    assert listed["keys"][0]["writer"]
    _, got, _ = _run(capsys, "state", "get", "pm", "k", "--json")
    assert got == _mcp(shared_store, "state_read", {"namespace": "pm", "key": "k"})
    assert got["record"]["writer"] == listed["keys"][0]["writer"]


def test_invalid_utf8_argument_still_gives_json(store, capsys):
    code, data, _ = _run(capsys, "state", "get", "pm", "a\udcffb", "--json")
    assert code == 0 and data["found"] is False


# --- without --json nothing changes -------------------------------------------


def test_plain_output_is_unchanged(seeded, make_entry, capsys):
    make_entry()
    capsys.readouterr()
    assert cli.main(["state", "namespaces"]) == 0
    assert capsys.readouterr().out == "ops\npm\n"
    assert cli.main(["state", "list", "pm"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in lines] == ["XEN-1", "XEN-2"]
    assert cli.main(["state", "get", "pm", "XEN-1"]) == 0
    assert json.loads(capsys.readouterr().out)["key"] == "XEN-1"
    assert cli.main(["state", "get", "pm", "nope"]) == 1
    assert capsys.readouterr().out == ""
    assert cli.main(["state", "search", "миграции"]) == 0
    assert capsys.readouterr().out.startswith("pm/XEN-2  ")
    assert cli.main(["search", "период"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("m-") and "YTD без привязки" in out
    assert cli.main(["search", "kubernetes", "--project", "other"]) == 0
    assert capsys.readouterr().out == "Ничего не найдено.\n"
