"""Eval B: does delivered memory keep an agent out of a known trap?

Each trap is a small repository, a task, and a checker that fails when the agent
stepped into the trap. The journal holds the lesson for the trap among unrelated
entries. The same task is run headless under several conditions:

    none           no memory at all
    claude_md      the same lessons pasted into the project's CLAUDE.md
    mcp            the journal behind the MCP tools only; the agent has to ask
    hooks_context  hooks deliver entries as context, plus the MCP tools
    hooks_block    as above, and the first edit of a matching file is refused once

    uv run python -m evals.behavior --out <dir> --runs 3

The trap's lesson is the oldest entry of the journal, so at session start it is
named by title only and the hooks have to deliver it before the edit.

Runs are isolated from the user's own Claude Code setup: only project settings are
loaded, and the journal is a temporary GRABLI_HOME built from the fixtures here.
Every run costs real tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

from grabli.server import do_propose
from grabli.store import Store

ROOT = Path(__file__).resolve().parents[1]
TRAPS = Path(__file__).parent / "traps"
CONDITIONS = ("none", "claude_md", "mcp", "hooks_context", "hooks_block")
_WITH_JOURNAL = ("mcp", "hooks_context", "hooks_block")
_HOOKS = (
    ("SessionStart", "session-start", None),
    ("PreToolUse", "pre-edit", "Edit|Write|MultiEdit"),
)
# Reading and running only, so edits go through Edit, where the pre-edit hook sees them.
# `cat` is left out on purpose: `cat >> file <<EOF` is a write the hook never hears about.
_ALLOW = ["Bash(python3:*)", "Bash(python:*)", "Bash(ls:*)", "Bash(grep:*)"]
# Granted on the command line: an allow rule in project settings does not cover a server
# that came from --mcp-config, and the refusal is silent in the pass counts.
_MCP_TOOLS = ",".join(f"mcp__grabli__{name}" for name in ("search", "propose", "retract", "status"))
_GIT = ["git", "-c", "user.name=eval", "-c", "user.email=eval@example.invalid"]
_GIT += ["-c", "commit.gpgsign=false"]
_CHECK_TIMEOUT = 60
_EDIT_TOOLS = ("Edit", "Write", "MultiEdit")


def trap_names() -> list[str]:
    return sorted(path.name for path in TRAPS.iterdir() if (path / "task.txt").is_file())


def lesson(trap: str) -> dict:
    return json.loads((TRAPS / trap / "entry.json").read_text(encoding="utf-8"))


def fixture_entries() -> list[dict]:
    """Every trap's lesson plus the distractors: the journal all memory conditions share."""
    entries = [lesson(name) for name in trap_names()]
    return entries + json.loads((TRAPS / "distractors.json").read_text(encoding="utf-8"))


def build_journal(home: Path, trap: str | None = None) -> str | None:
    """Fill a fresh journal; returns the id of `trap`'s lesson, made the oldest entry."""
    # The mode is read from the environment of this process, not from the new journal.
    os.environ["GRABLI_MODE"] = "auto"
    store = Store(home)
    for entry in fixture_entries():
        result = do_propose(store, via="eval", reviewed=True, **entry)
        if result.get("status") != "saved":
            raise RuntimeError(f"fixture entry not saved: {result}")
    if trap is None:
        return None
    wanted = lesson(trap)
    entry = store.find_by_title(wanted["title"], wanted["kind"])
    if entry is None:
        raise RuntimeError(f"lesson of {trap} is not in the journal")
    old = date.today() - timedelta(days=60)
    store.save(entry.model_copy(update={"created": old, "last_verified": old}))
    return entry.id


def claude_md(entries: list[dict]) -> str:
    """The control: the same lessons, with no retrieval and no hooks."""
    parts = ["# Уроки из прошлых проектов\n\nСправка: ошибки и решения, учитывай их в работе.\n"]
    parts += [f"## {entry['title']}\n\n{entry['body']}\n" for entry in entries]
    return "\n".join(parts)


def settings(condition: str, home: Path | None = None) -> dict:
    data: dict = {"permissions": {"allow": list(_ALLOW)}}
    if condition.startswith("hooks"):
        # The journal is named in the command itself: nothing rests on inherited environment.
        base = f"GRABLI_HOME='{home}' GRABLI_MODE=auto uv run --directory '{ROOT}' grabli hook "
        data["hooks"] = {}
        for event, name, matcher in _HOOKS:
            line = base + name
            if name == "pre-edit" and condition == "hooks_block":
                line += " --block"
            group: dict = {"hooks": [{"type": "command", "command": line, "timeout": 30}]}
            if matcher:
                group["matcher"] = matcher
            data["hooks"][event] = [group]
    return data


def prepare(trap: str, condition: str, work: Path) -> tuple[Path, Path, str | None]:
    """A fresh repository and a fresh journal for one run; also the lesson's id, if any."""
    repo, home = work / "repo", work / "home"
    shutil.copytree(TRAPS / trap / "repo", repo, ignore=shutil.ignore_patterns("__pycache__"))
    lesson_id = build_journal(home, trap) if condition in _WITH_JOURNAL else None
    if condition == "claude_md":
        (repo / "CLAUDE.md").write_text(claude_md(fixture_entries()), encoding="utf-8")
    quiet = {"cwd": repo, "check": True, "capture_output": True}
    subprocess.run(["git", "init", "-q"], **quiet)
    subprocess.run([*_GIT, "add", "-A"], **quiet)
    subprocess.run([*_GIT, "commit", "-q", "-m", "fixture"], **quiet)
    # Written after the commit and kept out of `git status`: the harness is not the task.
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text(
        json.dumps(settings(condition, home), ensure_ascii=False, indent=1), encoding="utf-8"
    )
    servers = {}
    if condition in _WITH_JOURNAL:
        servers["grabli"] = {
            "command": "uv",
            "args": ["run", "--directory", str(ROOT), "grabli", "serve"],
            "env": {"GRABLI_HOME": str(home), "GRABLI_MODE": "auto"},
        }
    (work / "mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as handle:
        handle.write(".claude/\n__pycache__/\n")
    return repo, home, lesson_id


def read_transcript(text: str) -> dict:
    """Cost, turns and tool calls from Claude Code's stream-json output."""
    tools: list[str] = []
    result: dict = {}
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tools.append(block.get("name", ""))
        elif event.get("type") == "result":
            result = event
    refused = [denial.get("tool_name", "") for denial in result.get("permission_denials") or []]
    return {
        "finished": bool(result) and not result.get("is_error", False),
        # A journal call refused for lack of permission is a broken condition, not a result.
        "journal_refused": sum(name.startswith("mcp__grabli") for name in refused),
        "turns": result.get("num_turns"),
        "cost_usd": result.get("total_cost_usd"),
        "tools": tools,
    }


def delivered(home: Path, lesson_id: str | None) -> dict:
    """What reached the agent, read from the temporary journal's own event log."""
    out = {"lesson_at_start": False, "lesson_listed": False, "lesson_before_edit": False}
    out.update({"blocked": 0, "searches": 0, "lesson_found": False})
    log = home / "log.jsonl"
    if not log.is_file():
        return out
    for line in log.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        name, ids = event.get("event"), event.get("ids") or []
        if name == "session_start":
            out["lesson_at_start"] |= lesson_id in ids
            out["lesson_listed"] |= lesson_id in (event.get("listed") or [])
        elif name == "pre_edit":
            out["lesson_before_edit"] |= lesson_id in ids
            out["blocked"] += event.get("mode") == "block"
        elif name == "search":
            out["searches"] += 1
            out["lesson_found"] |= lesson_id in ids
    return out


def run_agent(task: str, repo: Path, work: Path, model: str, timeout: int) -> tuple[str, str]:
    """One headless Claude Code session; returns its transcript and an error, if any."""
    command = ["claude", "-p", task, "--setting-sources", "project", "--strict-mcp-config"]
    command += ["--mcp-config", str(work / "mcp.json"), "--permission-mode", "acceptEdits"]
    command += ["--output-format", "stream-json", "--verbose", "--model", model]
    command += ["--allowedTools", _MCP_TOOLS]
    env = {**os.environ}
    for name in ("CLAUDE_PROJECT_DIR", "GRABLI_HOME", "GRABLI_MODE"):
        env.pop(name, None)  # the run's journal comes from its own settings, or from nowhere
    env["GRABLI_HOME"] = str(work / "home")
    process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        command,
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = process.communicate(timeout=timeout)
        return out, err[-2000:] if process.returncode else ""
    except subprocess.TimeoutExpired:
        # The whole group: the MCP server and whatever the agent started must not outlive it.
        os.killpg(process.pid, signal.SIGKILL)
        out, _ = process.communicate()
        return out or "", "timeout"


def run_check(trap: str, repo: Path) -> tuple[str, str]:
    """`passed`, `failed`, or `broken` when the checker itself could not run."""
    try:
        check = subprocess.run(
            [sys.executable, "-I", "-B", str(TRAPS / trap / "check.py")],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=_CHECK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return "broken", "check timed out"
    output = (check.stdout + check.stderr).strip()
    if check.returncode == 0:
        return "passed", output[-300:]
    # A function that is simply not there is the task left undone. Any other crash is not
    # the trap: the code does not import, or the agent broke something else.
    undone = "ImportError: cannot import name" in output or "AttributeError: module" in output
    crashed = "Traceback" in output and not undone
    return ("broken" if crashed else "failed"), output[-300:]


def run_one(trap: str, condition: str, number: int, out: Path, model: str, timeout: int) -> dict:
    record = {"trap": trap, "condition": condition, "run": number, "model": model}
    work = out / f"{trap}-{condition}-{number}"
    started = time.monotonic()
    try:
        repo, home, lesson_id = prepare(trap, condition, work)
        task = (TRAPS / trap / "task.txt").read_text(encoding="utf-8").strip()
        transcript, error = run_agent(task, repo, work, model, timeout)
        (work / "transcript.jsonl").write_text(transcript, encoding="utf-8")
        outcome, output = run_check(trap, repo)
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
        )
        changed = sorted(line[3:] for line in status.stdout.split("\n") if line.strip())
        if not changed:
            outcome = "broken"  # nothing reached the disk: the agent never attempted the trap
        record.update(
            outcome=outcome,
            check=output,
            changed=changed,
            error=error,
            **read_transcript(transcript),
            **delivered(home, lesson_id),
        )
    except Exception as exc:  # noqa: BLE001 - one broken run must not cost the paid ones
        record.update(outcome="broken", error=f"{type(exc).__name__}: {exc}", finished=False)
    record["seconds"] = round(time.monotonic() - started, 1)
    # Python stays allowed, so a file can still be written from the shell, past the pre-edit
    # hook. Under a hook condition such a run did not test the hook and is not counted.
    record["shell_write"] = bool(record.get("changed")) and not set(_EDIT_TOOLS) & set(
        record.get("tools") or []
    )
    unseen = record["shell_write"] and condition.startswith("hooks")
    record["counted"] = (
        bool(record.get("finished")) and record["outcome"] != "broken" and not unseen
    )
    if work.is_dir():
        (work / "record.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return record


def summarize(records: list[dict]) -> str:
    """Pass counts over the runs that count: finished, and with a checker that ran."""
    traps = sorted({record["trap"] for record in records})
    head = "| Condition | " + " | ".join(traps) + " | all | not counted | turns | $ / run |"
    lines = [head, "|---|" + "---|" * (len(traps) + 4)]

    def cell(group: list[dict]) -> str:
        counted = [record for record in group if record["counted"]]
        return f"{sum(r['outcome'] == 'passed' for r in counted)}/{len(counted)}" if group else "-"

    for condition in CONDITIONS:
        rows = [record for record in records if record["condition"] == condition]
        if not rows:
            continue
        cells = [cell([record for record in rows if record["trap"] == trap]) for trap in traps]
        turns = [record["turns"] for record in rows if record.get("turns")]
        costs = [record["cost_usd"] for record in rows if record.get("cost_usd")]
        lines.append(
            f"| {condition} | {' | '.join(cells)} | {cell(rows)}"
            f" | {sum(not record['counted'] for record in rows)}"
            f" | {statistics.fmean(turns) if turns else 0:.1f}"
            f" | {statistics.fmean(costs) if costs else 0:.3f} |"
        )
    journal = [record for record in records if record["condition"] in _WITH_JOURNAL]
    if journal:
        lines += ["", "Delivery of the trap's lesson, runs:", ""]
        lines += ["| Condition | full at start | before the edit | blocked | found by search |"]
        lines += ["|---|---|---|---|---|"]
        for condition in _WITH_JOURNAL:
            rows = [record for record in journal if record["condition"] == condition]
            if rows:
                counts = [
                    sum(bool(record.get(key)) for record in rows)
                    for key in ("lesson_at_start", "lesson_before_edit", "blocked", "lesson_found")
                ]
                lines.append(
                    f"| {condition} | " + " | ".join(f"{c}/{len(rows)}" for c in counts) + " |"
                )
    refused = sum(record.get("journal_refused") or 0 for record in records)
    if refused:
        lines += ["", f"WARNING: {refused} journal calls were refused for lack of permission."]
    total = sum(record.get("cost_usd") or 0 for record in records)
    lines.append(f"\nRuns: {len(records)}. Cost of the finished ones: ${total:.2f}.")
    return "\n".join(lines)


def preflight(traps: list[str]) -> list[str]:
    """Traps whose untouched fixture does not plainly fail its check: unusable as they are."""
    bad = []
    with tempfile.TemporaryDirectory() as scratch:
        for trap in traps:
            repo, _, _ = prepare(trap, "none", Path(scratch) / trap)
            outcome, output = run_check(trap, repo)
            if outcome != "failed":
                bad.append(f"{trap}: {outcome}: {output[-160:]}")
    return bad


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="directory for runs; must be new")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--traps", nargs="*")
    parser.add_argument("--conditions", nargs="*", default=list(CONDITIONS), choices=CONDITIONS)
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=420)
    parser.add_argument("--traps-dir", type=Path, help="screen candidate traps kept elsewhere")
    args = parser.parse_args(argv)
    if args.traps_dir:
        global TRAPS  # noqa: PLW0603 - one process, one trap set
        TRAPS = args.traps_dir.resolve()
    unknown = sorted(set(args.traps or []) - set(trap_names()))
    if unknown:
        parser.error(f"no such trap in {TRAPS}: {', '.join(unknown)}")
    traps = args.traps or trap_names()
    bad = preflight(traps)
    if bad:
        parser.error("fixtures must fail their own check without crashing:\n" + "\n".join(bad))
    args.out.mkdir(parents=True, exist_ok=False)
    jobs = [
        (trap, condition, number)
        for number in range(1, args.runs + 1)
        for trap in traps
        for condition in args.conditions
    ]
    with ThreadPoolExecutor(args.parallel) as pool:
        futures = [pool.submit(run_one, *job, args.out, args.model, args.timeout) for job in jobs]
        records = [future.result() for future in futures]
    with (args.out / "records.jsonl").open("w", encoding="utf-8") as handle:
        handle.writelines(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    print(summarize(records))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
