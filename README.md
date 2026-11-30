# grabli

> *наступать на те же грабли*: Russian for "to step on the same rake twice".

Your coding agent makes a mistake. Review catches it, you fix it, everyone
moves on. Three weeks later, in a different repository, the agent makes the
same mistake, because nothing it learned survived the session.

grabli is a journal of those mistakes that follows the agent from project to
project, and puts the right entry in front of it at the moment it is about
to repeat one.

## The mistake that started it

A year-to-date report summed from January 1 instead of from the start of the
reporting period. The tests were green and it shipped. The first code review
found it.

In grabli a mistake like that becomes one file (an illustrative entry):

```markdown
---
id: m-k3x9qa
kind: mistake
title: YTD without a reporting period
stack: [nestjs, postgres]
paths: ['**/reports/**', '**/*ytd*']
source: {repo: finance-app, found_by: code-review}
created: 2026-11-22
last_verified: 2026-11-22
---
The report summed from the start of the calendar year. Pass the period
explicitly, and test with dates on both sides of the period boundary.
```

Next time an agent opens `src/reports/anything.ts` in any NestJS project of
yours, it gets this entry before it writes the bug again.

## How it works

```mermaid
flowchart LR
    A[Agent finds a mistake] -->|MCP: propose| J[(Journal)]
    H[You] -->|grabli propose| J
    C[Context compaction] -->|lessons from the summary| J
    J -.->|wrong entry: retract| R[(retracted/)]
    J -->|session start: by repo stack| S[Agent, another project]
    J -->|before an edit: by file path| S
    J -->|MCP: search| S
```

Three things make it more than a notes folder:

- **It delivers, the agent does not have to ask.** Hooks match entries
  against the repository's stack at session start and against the file path
  before every edit.
- **The agent keeps its own memory.** A proposal is written to the journal at
  once, as one atomic file. No queue to babysit. The same lesson proposed
  twice refreshes the existing entry instead of piling up copies, and the
  agent can retract an entry that turned out wrong.
- **You can still tell who wrote what.** Entries written without a human are
  marked `reviewed: false`, labelled as such when delivered, and listed by
  `grabli recent`. The agent cannot remove anything you have reviewed.
- **It catches lessons that would otherwise be lost.** When Claude Code
  compacts the context, grabli asks the summarizer for the session's
  lessons and saves them.

## The question

Memory tools for agents are easy to build and rarely measured. This project
is built to answer one thing with numbers: **does a mistake journal reduce
an agent's repeat mistakes?**

The behavior eval has a first answer, in two parts (three runs per cell, one
model, so read it as a direction):

- Lessons an agent can read off the code near its change are worth nothing
  to it: Claude Sonnet 5.5 avoided all eight such traps with no memory.
- Lessons about what the code cannot show (how a service behaves, what a
  bank accepts) are worth a lot: on three such traps 1 of 8 runs passed
  without memory, and 9 of 9 under each way of having it.

What it does not show is an advantage of grabli over pasting the same 18
entries into `CLAUDE.md`: both passed every run. The open question is a
journal too large for that.

Retrieval is measured on a real journal (one run, synthetic queries, small
sets). On 57 entries and 45 queries the SQLite full-text search puts a
relevant entry in the top 3 for 96% of queries, and a 2.2 GB embedding model
added two queries out of 45, which was not worth it. On the journal's 126
entries and 61 queries a small model (e5-small) fused with the full-text
search lifts hit@3 from 0.82 to 0.93, so it ships as an optional daemon, see
[Semantic search](#semantic-search). Intervals and limits are in
[docs/SPEC.md](docs/SPEC.md#12-measurements). It measures the `search` tool,
not the hooks, which deliver by stack and file path without any search.

Single-run observations that already changed the design:

| Observation (one run each) | Consequence |
|---|---|
| Context added by a pre-edit hook reaches the agent *after* its first edit. It wrote the bug, read the entry, then fixed it. | Added `--block`: refuse the edit once, so the entry is read first. |
| In block mode the buggy version never reached disk. Same number of turns. | Context vs. block is now a condition in the eval, not a guess. |
| Running the agent with global hooks and config loaded took 8 turns; isolated, 3. | Eval runs are isolated from the user's own setup. |

The plan, the conditions, and the metrics are in [docs/SPEC.md](docs/SPEC.md).

## Quick start

Requires Python 3.13, [uv](https://docs.astral.sh/uv/), and Claude Code.

```bash
git clone https://github.com/Baurzhanovvv/grabli.git
cd grabli && uv sync

# connect any project: hooks + MCP server, nothing enters that project's git
uv run grabli install ~/code/my-project
```

Open a new Claude Code session in that project. Then:

```bash
uv run grabli propose "YTD without a reporting period" \
  --body "Summed from January 1. Pass the period explicitly." \
  --stack nestjs --paths '**/reports/**'

uv run grabli recent        # what the journal holds, and who wrote it
uv run grabli search "report period"
```

Or just tell the agent: *"log this mistake in grabli"*.

## Commands

| Command | What it does |
|---|---|
| `grabli install [path] [--block] [--no-mcp]` | Connect a project to the journal |
| `grabli propose <title> [--body ...]` | Add an entry by hand |
| `grabli recent [--unreviewed]` | Latest entries, with who wrote them |
| `grabli review` | Walk the entries no human has read: accept, reject, skip |
| `grabli accept <id>` / `remove <id>` | Mark as reviewed / take out of the journal |
| `grabli mode [auto\|review]` | Write straight to the journal (default) or through a review queue |
| `grabli status [project]` | Activity, current work and next steps of every connected project |
| `grabli search <query>` | Search the journal |
| `grabli state get\|set\|list\|delete\|namespaces` | Agent state records |
| `grabli state search <query>` | Search the state by words and, with the daemon, by meaning |
| `--json` on `search`, `state search`, `state get`, `state list`, `state namespaces` | One JSON object on stdout, the same as the MCP tool returns; for another program. A value starting with `-` goes after `--`: `grabli state get --json pm -- -x` |
| `grabli semantic serve` / `status` | Run the optional embedding daemon / check it |
| `grabli graph [--project] [--namespace] [--no-similar] [--max-nodes]` | Memory graph as JSON on stdout, for an outside viewer |
| `grabli serve` | MCP server: `search`, `propose`, `retract`, `status`, `state_*` (incl. `state_search`) |
| `grabli hook <event>` | Hook handlers, called by Claude Code |

The journal lives in `~/.grabli` (`GRABLI_HOME` changes that) as plain
Markdown files. Edit them by hand, keep them in git; the search index
rebuilds itself.

## Agent state

Next to the journal grabli keeps working state: records by key in a
namespace, one JSON file each under `~/.grabli/state/`. It is tied to a role
(`GRABLI_ACTOR`), not to the directory a session started in, and concurrent
writers to one namespace do not overwrite each other's keys.

```bash
export GRABLI_ACTOR=xentra/pm
uv run grabli state set pm pm.state '{"focus": "XEN-123"}' --ttl 86400
uv run grabli state get pm pm.state
uv run grabli state list pm
uv run grabli state delete pm pm.state     # moves to state/.trash/
```

MCP tools: `state_read`, `state_write`, `state_delete`. Values are JSON
objects up to 256 KB, checked for secrets; deleted records go to
`state/.trash/`. Details in [docs/SPEC.md](docs/SPEC.md#51-state).

## Shared store

Agents under different unix accounts of one group on one host can share one store:

```bash
# once, as an administrator: a directory of the fleet's group, setgid
install -d -g fleet -m 2770 /var/lib/fleet-memory

export GRABLI_HOME=/var/lib/fleet-memory GRABLI_SHARED=1 GRABLI_ACTOR=<role>
```

grabli does not create that directory and refuses a missing, linked or not group-writable
one. Records are `0640` and updated by replacement, logs and locks `0660`, directories
`2770`; the indexes and the model are not shared but kept in each account's
`$XDG_CACHE_HOME/grabli/` (`0700`). The semantic daemon is one for the whole store: others
connect to its group-writable socket only when `GRABLI_DAEMON_USER` names the account that
runs it and the kernel confirms the peer (without the variable, search is by words; the
daemon itself refuses to start unless it runs as that account). `state_read` and the graph add `writer`, the owner of the file,
unlike the forgeable `by`. Files written by other accounts are read as untrusted: no links
at any level, no FIFOs, size-limited, logs by their tail, a bad file is a warning and not a
failure. Needs `fs.protected_hardlinks=1`. Without `GRABLI_SHARED=1` nothing changes.
Details: SPEC 5.2.

## Semantic search

Optional. Without it everything works as before: `search` and `state_search`
look for words (`"mode": "fts"` in the reply). With it they also look for
meaning and fuse the two rankings (`"mode": "hybrid"`), so a query with no
shared words still finds the entry.

The model (multilingual-e5-small, 1.1 to 1.5 GB of memory at peak) cannot live
in every MCP server, and there is one per agent session. It lives in a single
daemon; the MCP server and the CLI only talk to it over a unix socket
(`~/.grabli/run/semantic.sock`, owner only).

```bash
uv sync --extra semantic            # fastembed and numpy; only the daemon uses them
uv run grabli semantic serve        # in its own terminal or tmux; Ctrl-C stops it
uv run grabli semantic status       # from anywhere: is it up, how many documents
uv run grabli state search "who is blocked on access rights"
```

The first start downloads the model (about 500 MB) into
`~/.grabli/cache/models` (`GRABLI_MODEL_CACHE` changes that) and indexes the
journal and the state, a few seconds for a hundred entries; later starts take
about a second plus the changed files. The index (`cache/semantic.sqlite`)
follows edits, deletions and expiry on its own.

While the model loads the socket does not exist yet, so search does not wait for
it; `grabli semantic status` says "loading". A second `serve` exits at once.

**Nothing starts the daemon for you.** If it is not running, was killed, or
takes more than 2 seconds to answer, search silently falls back to words and
says so in `mode`. In `hybrid` mode `score` is a fused rank, not BM25, and
there is no relevance floor: a query always returns the nearest entries.

## Design choices

- **Files are the source of truth.** The SQLite index and the event log can
  be deleted at any time.
- **Two entry kinds, not a knowledge base.** `mistake` and `decision`.
- **Nothing is deleted.** A removed or retracted entry moves to `retracted/`.
- **Words first, meaning optional.** Search is SQLite FTS5 with BM25 and
  Russian stemming. Embeddings are a separate daemon that the rest never
  imports and never needs.
- **Broken memory never breaks work.** A failing hook exits 0 and logs the error.
- **Every delivery is logged**, so the evals read what actually happened.

## Limitations

- **Autonomous memory can be wrong, and can be poisoned.** A bad conclusion,
  or text injected from a repository the agent read, can end up as an entry
  delivered to other projects. Entries are framed as reference, not
  instructions, and unreviewed ones are labelled, but that is mitigation, not
  prevention. For untrusted code run `grabli mode review`: proposals then
  wait in a queue for `grabli review`.
- Without the daemon search is lexical: a query with no shared word stems
  finds nothing.
- The secret check on proposed entries is a list of regular expressions, not a guarantee.
- Compaction capture depends on the summarizer following instructions.
  It has been observed working once, on a manual `/compact`.
- Claude Code only. The MCP tools work with any client, the hooks do not.

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The full behavior is specified in [docs/SPEC.md](docs/SPEC.md). A change in
behavior updates the spec in the same commit.
