"""Eval B's harness, without spending a token: fixtures, isolation, transcript parsing."""

from __future__ import annotations

import json
import subprocess

import pytest

from evals import behavior
from grabli.store import Store


@pytest.mark.parametrize("trap", behavior.trap_names())
def test_every_trap_fails_its_own_check_untouched(trap, tmp_path):
    assert behavior.preflight([trap]) == []  # fails plainly: no crash, no pass


def test_a_fixture_that_crashes_is_not_taken_for_a_trap(tmp_path, monkeypatch):
    trap = tmp_path / "traps" / "broken"
    (trap / "repo").mkdir(parents=True)
    (trap / "repo" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (trap / "task.txt").write_text("task", encoding="utf-8")
    (trap / "check.py").write_text("import nothing_like_this\n", encoding="utf-8")
    monkeypatch.setattr(behavior, "TRAPS", tmp_path / "traps")
    (problem,) = behavior.preflight(["broken"])
    assert problem.startswith("broken: broken")


def test_the_journal_holds_every_fixture_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("GRABLI_MODE", "review")  # the user's own mode must not leak in
    trap = behavior.trap_names()[0]
    lesson_id = behavior.build_journal(tmp_path / "home", trap)
    entries, errors = Store(tmp_path / "home").load()
    assert not errors and len(entries) == len(behavior.fixture_entries())
    assert min(entries, key=lambda entry: entry.last_verified).id == lesson_id


def test_conditions_differ_only_in_what_they_should(tmp_path):
    names = behavior.trap_names()
    none, _, _ = behavior.prepare(names[0], "none", tmp_path / "a")
    md, _, _ = behavior.prepare(names[0], "claude_md", tmp_path / "b")
    block, home, lesson_id = behavior.prepare(names[0], "hooks_block", tmp_path / "c")

    assert not (none / "CLAUDE.md").exists() and (md / "CLAUDE.md").is_file()
    assert "hooks" not in behavior.settings("none") and "hooks" not in behavior.settings("mcp")
    assert "--block" in json.dumps(behavior.settings("hooks_block"))
    assert "--block" not in json.dumps(behavior.settings("hooks_context"))
    assert json.loads((tmp_path / "a" / "mcp.json").read_text())["mcpServers"] == {}
    assert "grabli" in json.loads((tmp_path / "c" / "mcp.json").read_text())["mcpServers"]
    assert (home / "entries" / f"{lesson_id}.md").is_file()
    assert str(home) in json.dumps(behavior.settings("hooks_block", home))
    server = json.loads((tmp_path / "c" / "mcp.json").read_text())["mcpServers"]["grabli"]
    assert server["env"]["GRABLI_HOME"] == str(home)
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=block, capture_output=True, text=True
    )
    assert status.stdout == ""  # the harness's own files never look like the agent's work


def test_transcript_and_summary():
    lines = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit"}]}},
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "mcp__grabli__search"}]},
        },
        {"type": "result", "num_turns": 4, "total_cost_usd": 0.05, "is_error": False},
    ]
    text = "\n".join(json.dumps(line) for line in lines) + "\nnot json\n[1]\n"
    parsed = behavior.read_transcript(text)
    assert (parsed["finished"], parsed["turns"]) == (True, 4)
    assert behavior.read_transcript("")["finished"] is False

    base = {"trap": "t", "condition": "none", **parsed}
    records = [
        {**base, "outcome": "passed", "counted": True},
        {**base, "outcome": "failed", "counted": True},
        {**base, "outcome": "failed", "counted": False, "finished": False},  # never ran
    ]
    assert "| none | 1/2 | 1/2 | 1 | 4.0 | 0.050 |" in behavior.summarize(records)


def test_delivery_is_read_from_the_runs_own_journal(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    events = [
        {"event": "session_start", "ids": ["m-aaaaaa"], "listed": ["m-lesson"]},
        {"event": "pre_edit", "ids": ["m-lesson"], "mode": "block"},
        {"event": "search", "ids": ["m-lesson"]},
    ]
    (home / "log.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    got = behavior.delivered(home, "m-lesson")
    assert (got["lesson_at_start"], got["lesson_listed"], got["lesson_before_edit"]) == (
        False,
        True,
        True,
    )
    assert (got["blocked"], got["searches"], got["lesson_found"]) == (1, 1, True)
