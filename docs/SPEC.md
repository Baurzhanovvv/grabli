# grabli specification

Status: living document. It describes what the code does today, not what is
planned. Any change to behavior updates this file in the same commit.
Planned work lives in section 12.

## 1. Purpose

grabli is a cross-project journal of an AI coding agent's mistakes and
decisions, delivered back to the agent by Claude Code hooks.

The project exists to answer one question with numbers: **does this kind of
memory reduce an agent's repeat mistakes?** The server and the hooks are the
instrument; the measurements (section 12) are the result.

## 2. Non-goals

- Not a general knowledge base or note-taking tool. Two entry kinds only in the
  journal. Besides the journal grabli keeps the working state of agents
  (section 5.1): records by key, not lessons.
- Not a secrets vault. Entries must not contain secrets; see section 9.
- No model in the main process. Semantic search (section 8.6) lives in one
  separate, optional daemon: the package, the MCP server, the CLI and the hooks
  never load a model, and search works without the daemon. A graph over
  journal and state is a next step, not part of this version.
- No agent other than Claude Code. The MCP tools work anywhere, the hooks do not.
- No silent trust. An entry written without a human is marked as such, in the
  file and at delivery.

## 3. Terms

| Term | Meaning |
|---|---|
| Entry | One record in the journal. |
| Draft | A proposed record waiting in the queue (review mode only). Invisible to search and hooks. |
| Mode | `auto` (default): proposals are written to the journal at once. `review`: they wait in the queue. Stored in the `mode` file in the home directory (`grabli mode review`); the `GRABLI_MODE` variable overrides it. The file is what reaches hooks and the MCP server, which Claude Code starts in its own environment. |
| Journal | The set of entries: `entries/` under the home directory. |
| Queue | The set of drafts: `pending/`. |
| Home | `GRABLI_HOME`, default `~/.grabli`. |
| Stack | Lowercase technology tags, e.g. `nestjs`, `postgres`. |

## 4. Data model

An entry is a Markdown file with YAML frontmatter. Unknown frontmatter keys
are rejected.

| Field | Type | Rules |
|---|---|---|
| `id` | string | `^[md]-[a-z0-9]{6}$`. The first letter equals the first letter of `kind`. Equals the file name without `.md`. |
| `kind` | `mistake` \| `decision` | |
| `title` | string | 3 to 200 characters after trimming. |
| `project` | string, optional | Where it happened. |
| `stack` | list of strings | Lowercased, trimmed, deduplicated. |
| `paths` | list of globs | gitignore syntax, relative to the repo root. Each must compile. |
| `source` | object, optional | `repo`, `commit`, `found_by`. |
| `created` | date | ISO 8601. |
| `last_verified` | date | Set to today when a draft is accepted. |
| `superseded_by` | id, optional | A superseded entry is never delivered or found. |
| `reviewed` | bool, default true | False for an entry written without a human. Serialized only when false. |
| body | Markdown | At least 1 character after trimming. |

Serialization is deterministic and uses no YAML anchors, because the files
are meant to be read, edited by hand, and kept in git.

## 5. Storage

```
~/.grabli/
  entries/<id>.md      the journal, source of truth
  pending/<id>.md      the review queue (review mode)
  retracted/<id>.md    entries taken out of the journal; kept, never loaded
  mode                 `auto` or `review`; absent means `auto`
  activity.jsonl       one line per hook call, read by `grabli status`
  cache/index.sqlite   search index, rebuilt from the files
  log.jsonl            append-only event log, read by the evals
  .gitignore           ignores cache/, run/ (the daemon's lock and socket), log.jsonl, activity.jsonl and state/.log.jsonl; missing lines are added
```

- Files are written atomically (temporary file, then rename).
- A file that fails to parse, or whose `id` differs from its name, is skipped
  and reported. It never hides the other entries.
- `accept` refuses when the draft's `id` does not match its file name, and
  when the journal already holds an entry with that id.

### 5.1 State

A second section of the store, next to the journal: records of agents by key
(`memory_read` / `memory_write` style), bound to a role, not to the directory
a session started in.

```
~/.grabli/state/
  <namespace>/<encoded key>.json   one record, one file
  <namespace>/.lock                lock file of the namespace
  .trash/<namespace>/<timestamp>__<encoded key>.json   deleted records
  .log.jsonl                       state events, not in git
```

- `namespace`: `^[a-z0-9][a-z0-9._-]{0,63}$`, the whole string (a trailing newline is not allowed). A
  write that is refused, and a delete of a record that is not there, leave no directory behind. `key`: 1 to 200 characters, not
  `.` or `..`, no control characters and no invisible ones (Unicode
  categories Cc, Cf, Cs, Co: bidi marks, zero-width characters), and nothing
  the secret check of section 9 recognizes, because the key lands in a file
  name and in the log (the rejection names the pattern, never the key).
- The file name is the key with every byte outside `[A-Za-z0-9._-]`
  percent-encoded (UTF-8, uppercase hex), so a key with `/` is safe and the
  name decodes back to the key. The encoded name plus `.json` is at most
  231 bytes, so `<timestamp>__<name>` still fits into 255 in the trash;
  a longer key is rejected. On a case-insensitive disk `Key` and `key` share
  a file: the record keeps its exact key, the other spelling reads as absent
  and cannot overwrite a live record (the write is rejected). An expired
  record does not hold the name: it moves to the trash under its own file
  name, a `state_delete` event is logged for it, and the write goes on.
- Record fields (pydantic, `extra="forbid"`): `namespace`, `key`, `value` (a
  JSON object, required), `created`, `updated` (UTC, seconds), `by`,
  `expires` (optional).
- `by` is `GRABLI_ACTOR` of the server or CLI process (`^[a-z0-9][a-z0-9._/-]{0,63}$`),
  otherwise `null`. A malformed `GRABLI_ACTOR` rejects writes; reads, listings
  do not depend on it; a delete is a write and is rejected like one. A client
  cannot set it.
- Writes take `flock` on the namespace lock file and replace the file through
  a temporary file and `os.replace`. Writers to different keys never lose
  each other's records; readers take no lock and never see half a file. A key
  is overwritten whole, last writer wins; `created` survives an overwrite of
  a live record. `updated` is taken after the lock is acquired. The library
  call `State.update(namespace, key, change)` does read, change and write
  under one lock. Temporary files left by dead writers (older than an hour)
  are removed on the next write to the namespace.
- `ttl_seconds` (a strict integer, 1 to 10 years) sets `expires`. An expired
  record is absent for reads and listings; the file is not removed on read.
  Writing over it creates a new record.
- `value` is nested at most 64 containers deep. Before a write, every string
  inside it, nested keys included, goes through the secret check of section 9,
  whole, not in windows; so does `name: value` for every string or number,
  where `name` is the key the scalar sits under and the nearest key above it, at
  any depth, that holds a credential word (`password`, `passwd`, `secret`,
  `token`, `api_key`), so `{"password": ["..."]}` and
  `{"password": {"prod": {"primary": "..."}}}` are caught like `password: ...`. A hit rejects the write and names the pattern and the field,
  never the value.
- Size: the record as written to the file (indented JSON) is at most 256 KB.
- Errors reported to the client (`reason`, `error`, `warnings`) carry the file
  name and the kind of failure, at most 300 characters, never a path or a
  piece of a file's content. A file that vanished between the check and the
  read is an absent record.
- Delete moves the file to `state/.trash/<namespace>/`; nothing is erased. An
  expired record is moved too and reported as `not_found`; a broken (unparsable)
  file is moved and reported as `deleted`.
- `.gitignore` of the home directory ignores `state/.log.jsonl` and nothing
  else under `state/`.
- Every write and delete is logged to `state/.log.jsonl` as `state_write` /
  `state_delete` with `ts`, `namespace`, `key` and `by`, never the value.
  Reads are not logged. The file is apart from `log.jsonl`, which is read in
  full on every edit.

### 5.2 Shared mode

One store for several unix accounts of one group: a fleet of agents on one host, each
under its own account, reading and adding to each other's records. The threat model is a
hostile account of the group with write access to the store (and, later, a more privileged
service that reads it).

- **Interface.** `GRABLI_HOME=<any path>`, `GRABLI_SHARED=1` (exactly `1`; `true`, `yes`, an
  empty value and anything else mean the plain mode), `GRABLI_ACTOR=<role>`, and, to use the semantic daemon,
  `GRABLI_DAEMON_USER=<account that runs it>`. Without `GRABLI_SHARED` nothing in this section applies and
  nothing changes: the modes, the reading and the behavior are those of the single-account
  store.
- **The root is made by the installer**, not by grabli: any owner, the fleet's group, `2770`.
  grabli refuses, with an error and without creating or changing anything, when the root
  does not exist, is not a directory, is a symbolic link, lacks group `rwx`, or this account
  cannot enter and write it. A hook in that situation prints the error and exits 0.
  The host should have `fs.protected_hardlinks=1` (the Linux default on current
  distributions); grabli also refuses to change the mode of a file with more than one
  link, so a hard link planted by another account cannot widen a file's permissions.
- **Derived data is not shared.** The sqlite indexes, the embedding model and the rest of
  what used to be `cache/` are rebuilt from the records, and a database or a model file that
  another account can write is data and code this account would trust (a planted database
  returns forged cards; a trigger can hang a query; a swapped `model.onnx` runs in the
  daemon). In shared mode they live in `$XDG_CACHE_HOME/grabli/<hash of the real root
  path>/` (default `~/.cache`), directory `0700`, made by the account itself and refused if
  it belongs to anyone else or is a link. Only the indexes need it: if it cannot be made
  (a read-only HOME), writes and reads by key still work and search answers that the
  index is unavailable. `GRABLI_MODEL_CACHE` still overrides the model
  cache. Nothing named `cache` is read or written in the shared root.
- **Modes.** Directories of records are `2770` (setgid, group-writable, no sticky bit: an
  account replaces a record of another by writing the directory). **Records** (entries,
  the queue, `retracted/`, state records, `state/.trash/`, `mode`, `.gitignore`) are
  `0640`: others read them, nobody but the owner writes them in place, so an update by
  another account is always a replacement of the file and `writer` (below) is the owner of
  the new inode. **Shared logs and lock files** (`log.jsonl`, `activity.jsonl`,
  `state/.log.jsonl`, namespace `.lock`, `run/semantic.lock`, `semantic.state`) are
  `0660`: every account appends to them or locks them. `run/` is `3770` (sticky).
  Modes are set only through `fchmod` on a descriptor that was checked (ours, a regular
  file, one link; a directory ours); a path is never `chmod`-ed, and the daemon's socket
  gets its mode (`0660`) from the umask at `bind`. The process starts with `umask 007`;
  `grabli install` runs with the umask the process started with, so the project's files
  keep their usual modes. A record that is an older `0660` becomes `0640` when it is moved
  (retract, trash) or rewritten.
- **No path is followed.** `O_NOFOLLOW` only covers the last name, so every operation walks
  from a descriptor of the root, opening each directory with `O_DIRECTORY|O_NOFOLLOW`
  relative to the previous one, and open, rename, unlink, stat and mkdir take that
  descriptor (`dir_fd`). A link at any level (`entries/`, `state/<ns>/`, `retracted/`) is
  an error and no operation reaches through it; there is no check-then-use window.
- **One daemon for the whole store, and whom to trust.** One account runs
  `grabli semantic serve`; the others reach it through the socket (`0660`, in `run/`).
  Nothing inside the shared tree can anchor trust: a member of the group can rename `run/`
  and put a directory of their own, with a lock and a socket, in its place (the root is
  group-writable). So a client in shared mode talks to a daemon only when
  `GRABLI_DAEMON_USER` is set and the kernel says (`SO_PEERCRED`; `LOCAL_PEERCRED` on macOS)
  that the process on the other end of the socket runs as that account. Without the variable,
  or for any other peer, or on a platform that cannot tell, there is no daemon: search is by
  words. `semantic status` says so. The daemon in shared mode refuses to start, before it
  loads the model, unless `GRABLI_DAEMON_USER` is its own account; it also refuses a `run/`
  that is not its own and sticky, and a file of another account in `run/` (a sticky directory
  would keep it from removing it; the message names who can). `run/` is `3770`, so a member
  of the group cannot unlink another's socket in it, but nothing prevents renaming `run/`
  itself: that attack makes the daemon unavailable (a client sees an untrusted peer and
  falls back), it does not redirect queries. `semantic status` and the lock probe open the
  lock file without blocking. *Residual:* the socket is bound by path right after `run/` was
  checked; a swap of `run/` in that window ends with the daemon bound in the wrong place,
  which no client trusts.
- **Locks.** Namespace `.lock` files are opened without following links, read-write or
  read-only (`flock` needs no write access), taken with `LOCK_NB` and retried for ten
  seconds; after that the write is rejected ("namespace busy") instead of hanging.
- **`writer`.** `by` is `GRABLI_ACTOR` and can be forged. In shared mode `state_read` (one
  record, as `record.writer`, and every row of the key list) and the graph nodes (`entry`
  and `state`) carry `writer`: the unix account that owns the file, from `st_uid` of the
  descriptor that was read (`pwd`; the number as a string without such an account). It is
  not part of any file and cannot be set from one (a `writer` key in a record file makes
  it invalid). In the plain mode the field is absent. An update by another account is a
  replacement (records are `0640`), and the replacement belongs to whoever made it, so
  `writer` is the account that wrote last. *Residual:* a member of the group can still
  replace any record with a file of their own, which is then theirs and says so; bring an
  old version back from `.trash/` or `retracted/` and the file keeps the account that
  wrote it first (move keeps the owner), so `writer` names the original author, not whoever
  restored it. The logs are writable by every account and say nothing reliable about who
  wrote what.
- **Files of other accounts are untrusted.** One reading path for entries and state
  records (`shared.read_text_owner`): the descriptor walk above, `open` with
  `O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC`, `fstat` must say a regular file, at most the
  limit plus one byte is read (1 MB for an entry, 256 KB for a state record; a larger
  `st_size` is refused first). The `mode` file and the daemon's state file go through the
  same open. The logs are read by their tail only: the last 8 MB, whole lines, a line over
  64 KB is dropped, so a sparse 600 MB `log.jsonl` costs a few megabytes. Frontmatter is loaded by a `SafeLoader` that refuses an alias while the nodes are composed
  (nested aliases expand without bound; an anchor alone, and a `*` or `&` inside a title, are
  fine); nesting that overflows the parser is an error of that one file, and a log line that is not a JSON
  object (`[1]`, a nesting bomb) is skipped, and so is a line with a broken byte. If the log
  cannot be read at all, `shown_ids` says so and `pre-edit --block` does not block (what was
  shown is unknown). A bad file is reported by name and kind of
  problem only (never an excerpt of its content, never a path) in `warnings`, `errors`
  or the graph's `skipped` count, and the rest of the list, the search and the graph are
  served. A write over a bad file replaces it.
- **Not covered.** No ownership or ACL check beyond the modes; a member of the group can
  delete or replace any file, by design. The socket is bound by path after the directory was
  checked; a swap in between is not prevented, only made useless (no client trusts a peer other than `GRABLI_DAEMON_USER`).
  Parsing time of hostile YAML is bounded by the 1 MB file limit, not by a deadline.

## 6. Lifecycle

```
auto mode (default):
  propose (agent | human | compaction) -> entries/ -> delivery
                                             \-> retract / remove -> retracted/

review mode (`grabli mode review`):
  propose -> pending/ -> grabli review -> entries/ -> delivery
```

In auto mode the agent fills its memory on its own. Each write is one atomic
file rename into `entries/`, so an entry is either fully there or not at all,
and it persists as a plain file. Entries from the agent or from compaction
carry `reviewed: false`; an entry typed by the human is reviewed from the start.

A proposal whose kind and title match an active entry (title compared
ignoring case, `ё`/`е` and spacing) does not create a second entry. The call
returns `status: exists` with the existing title and the start of its body,
so the caller can tell a repeat from a different lesson under the same
name. An unreviewed entry gets today's `last_verified`; the date of an
entry a human reviewed is not moved by an agent.

`reviewed: true` records a human's decision, so the CLI commands that set
or undo it (`accept`, `reject`, `remove`, `review`, `mode <value>`) refuse
to run without a terminal on stdout, and `grabli propose` run without one
writes an unreviewed entry with `found_by: agent`. An agent calling grabli
through its shell tool has a pipe there. This is a speed bump against
accidents, not a security boundary: an agent with a shell can edit the
files directly.

Human review is optional: `grabli recent` lists what was written,
`grabli review` walks unreviewed entries, `grabli accept <id>` marks one as
reviewed, `grabli remove <id>` takes one out.

There are three sources of proposals.

| Source | Entry point | `via` in the log |
|---|---|---|
| Agent | MCP tool `propose` | `mcp` |
| Human | `grabli propose` | `cli` |
| Context compaction | hooks `pre-compact` + `post-compact` | `compact` |

Every source goes through the same function and the same checks: secret
scan over all fields, field validation, glob compilation.

## 7. Delivery

### 7.1 Stack detection

The repo root is the nearest ancestor with `.git`, else the starting
directory. The detector reads the root and its direct children:

- `package.json` dependencies, mapped to tags: `nestjs`, `nextjs`, `react`,
  `react-native`, `mui`, `typeorm`, `prisma`, `postgres`, `bullmq`, `redis`, and others;
- `pyproject.toml` / `requirements.txt`: `python`, plus `fastapi`, `django`,
  `sqlalchemy`, `celery`, `pydantic` when named;
- Docker files: `docker`; `project.godot`: `godot`.

### 7.2 Hook `session-start` (SessionStart)

Ranks active entries sharing at least one stack tag with the repo, most
overlap first, then most recently verified. The first 3 are delivered in
full; the next 12 are named by id and title only, so the agent knows they
exist. Listed entries do not count as shown: `pre-edit` can still deliver
them. Output: hook JSON with `additionalContext`.

Entries named by title only carry the same "not reviewed" label as full ones.

### 7.2.1 Digest (both delivery hooks)

A delivered body has a budget of 1100 characters, in `session-start` and in
`pre-edit` alike. A longer body is rearranged: the part that says what to do
comes first and is kept whole up to 900 characters; the rest follows and is
what gets cut. Entries are written story first, so a plain cut from the top
would drop the action.

- The action part is the last section whose heading starts with «Как
  делать», «Как применять», «Что делать», "What to do" or "How to
  do/apply/fix/avoid". It includes its own subsections and ends at a heading
  of the same or a higher level. Headings inside code fences do not count.
- "How to reproduce" and «Как делать не надо» are not action sections.
- For an entry written as prose, a sentence or paragraph opening with
  «Как делать:» / «Как применять:» / «Что делать:» marks the action part,
  which then runs to the end. The instructions given to the agent and to the
  summarizer ask for these markers.
- A body with no such part is cut from the end. A cut never leaves a code
  fence open.

Delivered text is framed as reference from past sessions, not instructions,
and tells the agent not to run commands found in entries. A reviewed entry
is shown with the date it was verified; an unreviewed one is labelled as
written by the agent and not checked.

### 7.3 Hook `pre-edit` (PreToolUse, matcher `Edit|Write|MultiEdit`)

Selects up to 3 active entries whose `paths` match the edited file. Bodies
are delivered through the digest (7.2.1).

- An entry's stack tags can exclude it only if the detector is able to
  recognise them. Tags it cannot detect (`go`, `postgresql`) never hide an entry.
- An entry is delivered at most once per session. The record of what was
  shown is reset by a `SessionStart` with source `compact` or `clear`, since
  the agent no longer has that context.
- Outside a git repo, globs are relative to the session directory.

Two modes:

| Mode | Behavior |
|---|---|
| context (default) | Adds `additionalContext`, makes no permission decision. Claude Code delivers it with the tool result, that is after the first edit. |
| `--block` | Refuses the edit once with exit code 2 and the entries on stderr, so the agent reads them before writing. The retry passes. Never blocks without a `session_id`. |

### 7.4 Hooks `pre-compact` and `post-compact`

The model gets no turn at compaction time, so it cannot call `propose`.

1. `pre-compact` prints plain-text instructions. Claude Code uses a
   PreCompact hook's stdout as instructions for the summary. They ask for a
   block at the end of the summary:

   ```
   <grabli-lessons>
   ### mistake: short title
   stack: nestjs, postgres
   paths: **/reports/**
   What happened, why it was not caught, how to do it right.
   </grabli-lessons>
   ```

2. `post-compact` reads `compact_summary`, parses the block, and proposes up to
   3 entries with `found_by: compact`. In auto mode they go into the journal
   with `reviewed: false`; in review mode, into the queue.

Parsing rules:

- The tags count only when alone on a line. Only the last block may lack its
  closing tag.
- A heading is `#` to `######`, then `mistake:` or `decision:`, then the
  title. Headings inside a code fence are ignored.
- Optional `stack:` and `paths:` lines directly after the heading, with or
  without list or bold markers. A line that reads as prose stays in the body.
- Commas inside `{}` and brackets inside a glob are preserved.
- The example titles from the instructions are discarded.
- A title already in the journal, in the queue, or queued by an earlier
  compaction is skipped. This covers drafts the human rejected. Duplicates
  are removed before the limit of 3 is applied.

### 7.5 Observing hooks

`session-end` (SessionEnd), `prompt` (UserPromptSubmit), `stop` (Stop),
`notification` (Notification) and `tool` (PostToolUse, asynchronous, so it
never holds the agent up) deliver nothing. They exist so `grabli status`
can tell a working agent from a waiting one. The prompt text and the
notification text are never recorded; only the notification kind is.

### 7.6 Activity record

Every hook call appends one line to `activity.jsonl`: the event, the project
root, the session id, and for `pre-edit` the edited file relative to the
repository. A git worktree is attributed to its main checkout. This file is
separate from `log.jsonl` because it gets a line per edit, and `log.jsonl`
is read in full on every edit. A failure to record activity never affects
the delivery.

### 7.7 Failure policy

A failure inside any hook exits 0 and writes a `hook_error` event. Broken
memory must not stop the agent's work or cancel a compaction. The only
non-zero exit is the deliberate one-time refusal of `pre-edit --block`.

Hooks other than `post-compact` do not use the search index and do not
import the MCP SDK; they read the entry files directly to stay fast.

## 8. Interfaces

### 8.1 MCP tools (stdio server, `grabli serve`)

`search(query?, id?, kind?, project?, stack?, limit=5)`

- With `id`: the full entry.
- With `query`: cards (`id`, `kind`, `title`, `project`, `stack`, `score`, `snippet`,
  `reviewed`) and `mode`: `hybrid` when the semantic daemon answered, `fts`
  otherwise (section 8.6). In `hybrid` the `score` is the fused rank, not BM25.
- A miss is not an error: `{"found": false, "mode": ..., "hint": ...}`.
- `limit` is clamped to 1..20. Unreadable files are reported in `warnings`.

`propose(kind, title, body, project?, stack?, paths?, repo?, commit?, found_by?)`

- Returns `status`: `saved` (auto mode), `exists` (same title, date refreshed),
  `pending` (review mode) or `rejected` (with `reason`). Also `id`, `hint`,
  and optionally `similar` and `warnings`.
- The entry is saved before the search for similar entries, so a busy index
  cannot lose it.

`retract(id, reason, superseded_by?)`

- Takes a wrong or outdated entry out of the journal. `reason` is required
  and is logged.
- Without `superseded_by` the file moves to `retracted/`. With it, the entry
  stays and is marked superseded by an existing, active entry. An entry that
  is itself superseded cannot be a replacement, so no cycles.
- Only unreviewed entries. For an entry a human has reviewed the tool
  refuses and tells the agent to report it to the user. An agent misled by
  injected text must not be able to empty the reviewed part of the journal.
- Returns `status`: `retracted`, `superseded`, `refused` or `not_found`.

`state_read(namespace, key?)`

- With `key`: `{found: true, record}` or `{found: false}`. Without: the keys
  of the namespace with `updated` and `by`, no values.

`state_write(namespace, key, value, ttl_seconds?)`

- `ttl_seconds` is a strict integer type at the MCP boundary.
- `{status: "saved", created, updated}` or `{status: "rejected", reason}`.

`state_search(query, namespace?, limit=5)`

- Cards `{namespace, key, updated, by, score, snippet}` and `mode`, best first;
  never the whole value, `snippet` is one `path: value` line of at most 180
  characters. `limit` is clamped to 1..20. Expired and unreadable records are
  not results; unreadable files are reported in `warnings`.
- `mode: "hybrid"`: the daemon's ranking by meaning fused with the ranking by
  words (RRF). `mode: "fts"`: words only. A word is a stem of the query (the
  same folding as 8.2: case, `ё`/`е`, Snowball stems for Russian), matched as a
  substring of `namespace/key` (weight 2) and of the values (weight 1).
- No query: `{found: false, hint}`. A bad `namespace`: `{found: false, error}`.

`state_delete(namespace, key)`

- `{status: "deleted"}` or `{status: "not_found"}`; the file goes to `state/.trash/<namespace>/`.

### 8.2 Search

SQLite FTS5, tokenizer `unicode61 remove_diacritics 2`, BM25 with weights
title 3, tags 2, body 1. Text is lowercased and `ё` is folded to `е`.
Cyrillic query words are stemmed with Snowball and prefix-matched; Latin
words of 4 or more characters are prefix-matched. Filters (`kind`,
`project`, `stack`) apply before the limit. Superseded entries are excluded.

With the semantic daemon up, `search` fuses this ranking with the daemon's one
(8.6); filters apply to both.

The index is a cache keyed by a hash of each entry's serialized form. It
follows manual edits and deletions. A corrupt file is rebuilt; a locked one
is searched as is, with a warning, and is never deleted.

### 8.3 CLI

| Command | Purpose |
|---|---|
| `grabli install [path] [--block] [--no-mcp]` | Connect a project. See 8.4. |
| `grabli serve` | Run the MCP server. |
| `grabli propose <title> [--body] [--kind] [--stack] [--paths] ...` | Add an entry by hand (reviewed). Body from `--body` or stdin. |
| `grabli recent [--limit] [--unreviewed]` | Latest journal entries, newest first, with who wrote them. |
| `grabli review` | Walk the queue and the unreviewed entries: accept, reject, skip, quit. |
| `grabli accept <id>` | Accept a draft, or mark a journal entry as reviewed. |
| `grabli remove <id> [--reason]` | Take an entry out of the journal. The file moves to `retracted/`. |
| `grabli mode [auto\|review]` | Show or set the mode. |
| `grabli pending` / `reject <id>` | Queue operations (review mode). |
| `grabli search <query> [--kind] [--project] [--stack] [--limit] [--json]` | Search the journal. `--json`: the MCP `search` result as one JSON object. |
| `grabli status [project] [--forget P]` | What is going on in the connected projects. See 8.5. |
| `grabli state get\|set\|delete <ns> <key>` | State records; `set` takes JSON from the argument or stdin, `--ttl SECONDS`. |
| `grabli state search <query> [--namespace] [--limit] [--json]` | Search the state (8.6). `--json`: the MCP `state_search` result. |
| `grabli semantic serve` / `status` | Run the embedding daemon / ask whether it is up (8.6). |
| `grabli graph [--project P] [--namespace N] [--no-similar] [--max-nodes N]` | The memory graph as JSON on stdout, for an outside viewer (8.7). |
| `grabli state list <ns>` / `namespaces` | Keys of a namespace / all namespaces. |
| `grabli hook <event> [--block]` | Hook handlers; read hook JSON from stdin. |

`--json` (`search`, `state search`, `state get`, `state list`, `state namespaces`). Stdout is one
JSON object on one line, ASCII only (non-ASCII is `\uXXXX`), and nothing else. The result is
what the MCP tool returns, produced by the same function. A reading command writes nothing into
the store: no usage log, no directories, no `.gitignore` (the MCP `search` logs, best effort;
the personal index cache may be created). Exit code 0 whenever the JSON was printed, including
`found: false` and an `error`; non-zero only when no JSON can be printed (an unusable shared
root, bad arguments), with the message on stderr. Without `--json` the output and codes are
unchanged. A value that starts with `-` is read as an option unless the caller puts it after
`--`, with every option before it: `grabli state get --json pm -- -x`,
`grabli search --json -- --help`. Bytes in an argument that are not UTF-8 become U+FFFD.

Shapes, exactly:

| Command | Result |
|---|---|
| `state namespaces` | `{namespaces: [str], warnings: [str]}`; a missing `state/` is `[]` with no warning, one that cannot be listed (no access, a link in shared mode) is `[]` with the reason in `warnings`. |
| `state list <ns>` | `{found: bool, keys: [{key, updated, by, writer?}], warnings: [str]}`; a namespace error: `{found: false, error, keys: [], warnings: []}`. |
| `state get <ns> <key>` | `{found: true, record: {..., writer?}}`, `{found: false}`, or `{found: false, error}` for an invalid namespace or key. |
| `state search <query>` | `{found, mode, results?, hint?, error?, warnings: [str]}`; `warnings` is always there. |
| `search <query>` | `{found, mode?, results?, hint?, error?, warnings: [str]}`; `error` (index unavailable, sqlite failure) means the search did not run, `hint` alone means nothing was found. |

`writer` only in shared mode. `warnings` holds at most 5 messages of at most 300 characters;
`warnings_skipped` (only when above zero) counts the rest. File names in messages are shown
with `\udcff` for bytes that are not UTF-8.

### 8.5 Status facade

`grabli status [project]` and the MCP tool `status(project?)` show every
connected project in one place. It is read-only: grabli observes, it starts
no agents and assigns no work.

A project is listed once `grabli install` has run in it or a hook has fired
there. For each project:

| Field | Source |
|---|---|
| state | `working`, `waiting` or `quiet`, see below. |
| last activity, sessions in 24 h, recently edited files | `activity.jsonl` |
| now, next | The project's own `.claude/memory/MEMORY.md`, read at display time. `now` is the "Current Status" section, or the first section when there is none; `next` is up to 3 unchecked items of "Next Steps". |
| lessons | Journal entries whose `project` equals the directory name. |

grabli keeps no copy of a project's status, so there is nothing to drift.
The price is that "now" and "next" are only as fresh as the project's last
write to its memory file; the age of that file is always shown. What an
agent plans inside a running session is not visible.

Text returned by the MCP tool comes from other projects' files and is
labelled as data, not instructions.

`grabli status --forget <project>` hides a project until a hook fires there
again. A project is named by its directory name, or by a path
when two share one.

Each session has a state, moved by its events in order:

| Event | State after it |
|---|---|
| `session-end` | quiet |
| `stop`; a `notification` of kind `permission_prompt`, `idle_prompt`, `agent_needs_input`, `elicitation_dialog` or `elicitation_url_dialog`; `session-start` other than after a compaction | waiting: the agent needs the user |
| `prompt`, `pre-edit`, `tool` | working |
| a compaction, any other notification | unchanged |

A waiting session counts its wait from the first event that put it there.
A working session with no event for 1 hour, and any session with none for
24 hours, is shown as quiet: a session killed without a SessionEnd would
otherwise keep its last state forever.

A project is `waiting` if any of its sessions is, else `working` if any is,
else `quiet`. A session belongs to the project it runs in: an edit of a file
in another repository is counted for the session's own project. Subagents
are not seen separately.

When a project's settings lack some of the observing hooks (it was connected
by an older version), the view says so instead of showing a state it cannot
know. `activity.jsonl` gets a line per tool call, is not rotated, and is
read in full on every call.

### 8.4 `grabli install`

Writes the nine hooks into `.claude/settings.local.json` and registers the
MCP server in Claude Code's local scope (`claude mcp add -s local`). Both
are private to the user.

- A path inside a git repository is lifted to the repository root.
- Other content of the settings file is kept. Only hooks that are a single
  command ending in `grabli hook <event>` are replaced; a compound command
  that contains one is left alone.
- The file is not touched when it is not valid UTF-8 JSON, or when `hooks`
  or an event under it has the wrong type.
- A symlinked settings file is written through the link; the file mode is kept.
- If the project's `.claude/settings.json` or `~/.claude/settings.json`
  already runs grabli's hooks, hooks are not installed a second time.
- An existing MCP registration is removed and added again, since it may
  point at an old checkout.
- From a checkout the hooks call `uv run --directory <checkout> grabli`;
  from an installed package they call the executable by its full path.
- A warning is printed when the settings file is not ignored by git.

### 8.6 Semantic search

Optional. `pip install grabli[semantic]` (or `uv sync --extra semantic`) brings
fastembed and numpy; nothing else imports them.

**One process holds the model.** `intfloat/multilingual-e5-small` (384
dimensions, prefixes `query: ` and `passage: `, registered in fastembed as a
custom model, ONNX) takes about 1.1 to 1.5 GB of process memory at peak, and
there is one MCP server per agent session. So the model lives in a single
daemon, `grabli semantic serve`, and the MCP server and the CLI stay light:
they only open a socket. Every failure of the daemon (absent, hung, an error
reply, nonsense) reads as "no semantic search" and the caller falls back to
the lexical search. `mode` in the reply says which one answered.

**Lock, socket, protocol.** `GRABLI_HOME/run/` is 0700 (shared mode, section 5.2: 3770, lock and socket 0660). The process holds
`flock` on `run/semantic.lock` for its whole life: whoever holds it is the
daemon. A start that cannot take the lock for a second (it retries, because
a `status` probe holds the lock for a moment) exits with code 1 ("already
running") before it loads anything; the socket is created and removed only
under the lock, so a busy daemon is never mistaken for a dead one (a connect
probe cannot tell: a full queue answers `ECONNREFUSED` on macOS) and two
simultaneous starts leave exactly one. Under the lock a socket at the path is
a dead daemon's and is replaced; a path that is not a socket is left alone.
The socket (0600) is bound only after the model is loaded and the index built,
so while it loads a client is refused at once and falls back to `fts`;
`run/semantic.state` says `loading` or `ready`, and `grabli semantic status`
tells "loading" from "not running" by the lock and that file. The socket path
must be shorter than 104 bytes (unix socket limit): a longer `GRABLI_HOME` is
refused with a message. SIGTERM and SIGINT stop the daemon, also while it loads the model or
builds the index (the flag is checked after each stage and between batches, and
the signal interrupts a long model load): no socket is created, the state file
is removed, the lock is released, the exit code is 0. A running daemon removes
its own socket only, then releases the lock.

Connections are accepted and read without blocking (`selectors`); a request is
answered as soon as its line is whole, one at a time. A connection has 1 s in
all to deliver its line, then it is closed; at most 64 are open, the rest are
closed at once. So silent or trickling clients cost the others nothing. One JSON
object per line, one request per connection:

| `op` | request | reply |
|---|---|---|
| `search` | `query`, `limit` 1..50 (default 10), `scope` `journal`/`state`/`all` (default `all`), `namespace?` | `{ok: true, results: [{kind, id, score, namespace?, key?}]}` |
| `neighbors` | `kind` `journal`/`state`, `id` (entry id, or `namespace/key`), `k` 1..50 (default 5) | same; the document itself is excluded, any kind |
| `neighbors_all` | `k` 1..50 (default 3), `threshold` -1..1 (default 0), `offset` (default 0), `limit` 1..1000 documents per page (default 1000), `members?` token of a set | `{ok: true, pairs: [[kind, id, kind, id, cosine], ...], next, total, version}`: for every document of the page, up to k nearest (itself excluded) with cosine at least `threshold`, best first; equal cosines go to the document that comes first in the sorted list of keys (`kind:id`); `next` is the offset of the next page or null; `version` changes when the documents of the index do. With `members` both the documents and their neighbours are taken from that set only (`total` is its size); an unknown token is `unknown_members`. A page is cut so that it holds at most 4000 rows (`limit` is lowered to 4000 / k, `next` says where to go on), which keeps a reply far under the client's 4 MB |
| `members` | `token` (`[a-z0-9]{1,64}`), `add` (list of `[kind, id]`, a request line is 64 KB, so a set comes in chunks), `reset?` | `{ok: true, count}`: adds documents to the set of the token (`reset` starts it anew). At most 20000 documents per set (`too_many` drops the set) and 4 sets at a time: the oldest goes |
| `status` | | `{ok: true, pid, model, docs: {journal, state}, skipped, uptime_s, synced_at, peak_rss_mb}` |

A failure is `{ok: false, error: <code>}`: `bad_json`, `bad_request`,
`unknown_op`, `bad_query`, `bad_limit`, `bad_k`, `bad_scope`, `bad_namespace`,
`bad_kind`, `bad_id`, `bad_threshold`, `bad_offset`, `bad_token`, `bad_add`, `too_many`, `unknown_document`, `unknown_members`, `no_numpy`, `too_large`, `internal`. Limits: a
request line is at most 64 KB (`too_large`; the rest of it is read and dropped
until the connection ends or its 1 s run out); the client has 0.2 s to connect
and 2 s for the reply; a query is cut to 2000 characters. `namespace` narrows
state documents only. Nothing a client sends can stop the daemon.

**Index.** `GRABLI_HOME/cache/semantic.sqlite` (disposable): one vector per
document and a `document -> fingerprint` table. Documents: journal entries
(`title` and `body`, not superseded) and state records (`namespace/key`, then
`path: value` lines of the value, each value cut to 300 characters, the text to
2000; expired ones are not indexed). Before every `search` and `neighbors` the
daemon syncs: a group of files (the journal, one state namespace) is re-read only
when the name, size, mtime, inode or ctime of its files changed (the inode and
ctime catch a rewrite of the same length and mtime), and a document is embedded again
only when its fingerprint changed. Deleted, superseded and expired documents
leave the index; unreadable files are skipped. A different model name, a
damaged file, or a vector that does not decode (or differs in size from the
others) rebuilds the index. Documents are written batch by batch, so progress
survives a failure. A document the model fails on (while a probe text still
embeds, so the model itself is alive) is recorded with its fingerprint and not
tried again until the fingerprint changes; `status` reports their number as
`skipped`. A group that fails does not stop the other groups. A failing model keeps the old index serving.
Vectors are searched in plain Python (a dot product over a few thousand
documents is milliseconds), so the index code needs no numpy.

**Hybrid.** Both rankings, `max(10, limit)` candidates each, are fused by
reciprocal rank fusion (k = 60), so `limit` can always be filled. Wider pools
measured slightly worse (hit@3 0.93, 0.92, 0.90 for 10, 20, 50). The daemon
does not know the `kind`, `project` and `stack` filters: with any of them the
client asks it for its 50 nearest, filters them, and fuses the first
`max(10, limit)` that remain, so the meaning side survives a filter as long as
the entry is among the 50 nearest in the whole journal. There is no relevance floor: with the daemon up a query
nearly always returns something, so `found: false` appears only when
the filters leave nothing.

**Model files.** fastembed downloads the model on first start into
`GRABLI_MODEL_CACHE`, by default `GRABLI_HOME/cache/models`.

Measured on 2026-11-30 on the author's journal (126 entries, 61 labeled
queries with an answer; section 12.1.1): hit@3 0.82 for `fts` and 0.93 for
`hybrid`. Daemon: 1.1 s from launch to the first reply on 13 documents with
the model files on disk, 4.3 s including the index of 126 entries; about
725 MB resident and 1.1 GB peak on 13 documents.

### 8.7 Memory graph

`grabli graph` prints the memory as a graph of notes for an outside viewer (a desktop
panel draws nodes and links, a click opens a card). Read-only; the same loaders as
everything else, so unreadable files are skipped. There is no MCP tool: agents do not need it.
The model is never loaded: `similar` links come from the daemon (8.6) or are absent.

```
{"generated": "<UTC, %Y-%m-%dT%H:%M:%SZ>", "mode": "semantic" | "plain", "truncated": bool,
 "similar": "full" | "none" | "off", "counts": {...}, "nodes": [...],
 "edges": [{"source", "target", "type", ...}]}
```

`truncated` is about nodes only: documents were left out (`--max-nodes`). `similar` says what
became of the links by meaning: `full` (the whole set), `none` (no daemon, or it did not
answer in time, or answered oddly: no `similar` edges at all, never a part of them), `off`
(`--no-similar`, or fewer than two documents in the graph: nobody to be near, so the daemon
is not asked). `mode` is `semantic` exactly when `similar` is `full`.

**Nodes.** `id` is unique and stable (`<type>:<name>`, so a project called like an
entry id does not collide); every node has `type` and `label` (cut to 200 characters).
In every text that comes from a file (title, project, tag, state key) characters of the
categories Cc, Cf, Cs and Co (control, bidi and zero-width, surrogates, private use) are
replaced with U+FFFD, as in labels so in ids. The name of a project, tag or state key in an id
is kept as it is when it is clean and at most 64 characters (state key: 300); otherwise it is
cleaned and cut, with `~` and 8 hex digits of a hash of the original at the tail, so two
different names never share an id.

| `type` | `id` | Fields besides `label` |
|---|---|---|
| `entry` | `entry:<entry id>` | `entry_id`, `kind`, `project`, `stack` (at most 20 tags), `reviewed`, `created`, `superseded`; `label` is the title |
| `state` | `state:<namespace>/<key>` | `namespace`, `key`, `updated`, `by`; `label` is `namespace/key`. Expired and broken records are not shown |
| `project`, `stack`, `namespace`, `actor` | `<type>:<name>` | none; `actor` is the `by` of a state record |
| `ref` | `ref:<KEY>` | none; `label` is the task key and nothing else |

A `ref` is a task key `(?<![\w-])[A-Z][A-Z0-9]{1,9}-\d{1,6}(?!\w)` (`DEMO-12`): not after a
letter, digit or hyphen (`x-AB-1` is not one), at most 6 digits and no letter after them
(`DEMO-1a`, `DEMO-1234567` are not). Prefixes that are obviously not tasks are skipped:
`UTF`, `SHA`, `ISO`, `RFC`, `CVE`, `MD`, `TLS`, `SSL`, `HTTP`, `AES`, `RSA`, `CRC`, `IEEE`.
Keys are taken from the title and body of an entry and from the key of a state record, and
from nowhere else: a state value never gives a `ref`, since a value is data. A key becomes a
node only if two different documents mention it, or if a state record has it in its own key
(`task.DEMO-12`). Besides, its prefix must be a tracker's: one that stands in the key of at
least one state record, or in at least three different journal entries (distinct entries,
not mentions); that is how `GPT-4`, `COVID-19` and `PEP-8` stay out unless the owner uses
them as task keys. The rule looks at the whole journal and state, before any filter.

**Caps per document.** One document brings at most 20 tags and 20 task keys into the graph
(the keys named by a state record's own key first, then in alphabetical order); the rest is
dropped, and `counts.dropped` is how many were, over the documents shown.

**Edges.** Each is `{source, target, type}`; the order of nodes and edges is fixed (by
type, then id), so two calls give the same JSON apart from `generated`, whatever the
hash seed of the process.

| `type` | From | Source of the link |
|---|---|---|
| `in_project`, `has_stack` | entry to project, tag | `project` and `stack` of the entry |
| `supersedes` | entry to entry | `superseded_by`: the new one (source) replaces the old (target). The old one stays in the graph with `superseded: true`; with no such new entry, or when an entry names itself, there is no edge |
| `in_namespace`, `written_by` | state to namespace, actor | namespace of the record, `by` |
| `mentions` | document to `ref` | the task keys above |
| `links` | entry to entry | `[[id]]` in the body, only to an existing entry, never to itself |
| `similar` | document to document | the daemon's `neighbors_all` (8.6), 3 per document; undirected, one edge per pair (`source` < `target`), with `score` |

**Similar.** A neighbour counts if its cosine is at least `SIMILAR_THRESHOLD` = 0.90 and it
is itself in the graph. e5-small compresses cosines: on 66 unrelated pairs of synthetic
Russian notes they lay between 0.83 and 0.91 (median 0.86), on 7 pairs that are about one
thing between 0.87 and 0.94. At 0.90 five of seven related pairs pass, one of six
same-topic-different-problem pairs and one of 66 unrelated pairs pass too; 0.85 passes all
the related ones and 53 of 66 unrelated. A small sample, a threshold for a picture, not a
classifier. The client asks `status` first (it must say `ok: true`), sends the documents of the
graph to the daemon in chunks (`members`), then asks `neighbors_all` page by page (500
documents) confined to that set, so the three nearest are found among the documents shown and
a filter or a cut does not leave them without links. One matrix product per page in the daemon,
which needs numpy (`no_numpy` otherwise, and so `none`). All requests share 5 seconds (`SIMILAR_BUDGET`) and use
the client's own timeouts, cut to what is left. If any page fails, is odd, comes with another
`version` than the first, or the time runs out, `similar` is `none` and no `similar` edge is
shown. A score outside [-1, 1] (a tolerance of 0.001 for rounding, clamped) drops the link.
Measured on the test embedder: 2000 entries and 5000 records, all 7000 in the graph, take
1.5 s with 4804 links, the same in a second run.

**Options.** `--project P` and `--namespace N` narrow the graph to the entries of the
project and the state records of the namespace (both given: both) and their surroundings:
the documents that share a `ref` with them, link to them or are linked from them, replace
them or are replaced by them. `--max-nodes N` (default 2000, 1 to 10000; an integer): documents
are taken in order, the filter's own documents first and the surroundings after, each group
the freshest first (entries by `created`, records by `updated`); one that does not fit
(itself, its surroundings and the task keys it brings) is skipped and the next one is tried;
`truncated` is `true` if any was left out. `counts` has the numbers of nodes and edges (also
by type), `documents` shown, `documents_total` before the cut, `skipped` unreadable files and
`dropped` (above).

**What is not in the output.** No bodies, no state values, no paths (`paths`, `source`), no
file system path of any kind; the only text taken from a document is its title or
`namespace/key` (both checked for secrets on write), a tag, a project name, and a bare
task key. Cost: 2000 entries and 5000 state records without `similar` take about 0.6 s.

## 9. Secrets

`propose` scans every field and rejects a draft that looks like it holds a
secret: private key headers, AWS access keys, `sk-` keys, GitHub and GitLab
tokens, JWTs, credentials in URLs, bearer tokens, and `password = ...`
style assignments. A rejection names the pattern and the line, never the
value.

A long uniform string (a megabyte) is checked in linear time: the URL pattern
bounds the scheme to 31 characters and is possessive after it, and a JWT is
not a regular expression but a scan of the runs of `[A-Za-z0-9_.-]`: three
dot-separated segments, the first with `eyJ` and at least 10 characters after
it, the other two of at least 10. `propose` and `retract` check the lengths of
`body` (64 KB, counted in UTF-8 bytes), title, `reason` and metadata fields before the secret check.

This is a list of regular expressions, not a guarantee.

## 10. Event log

`log.jsonl`, one JSON object per line: `ts` (UTC, ISO 8601), `event`, and
event-specific fields.

| Event | Fields |
|---|---|
| `session_start` | `session_id`, `source`, `repo`, `stack`, `ids` (delivered in full), `listed` (titles only) |
| `pre_edit` | `session_id`, `repo`, `file`, `mode`, `ids` |
| `search` | `query`, `ids` |
| `propose` | `ids`, `kind`, `via`, `mode`, `duplicate`? |
| `accept` / `reject` | `ids` |
| `retract` | `ids`, `reason`, `via` (`mcp`, `cli`, `review`), `superseded_by`? |
| `pre_compact` | `session_id`, `trigger` |
| `compact_capture` | `session_id`, `trigger`, `repo`, `found`, `ids`, `titles`, `duplicates`, `rejected` |
| `hook_error` | `hook`, `error` |

`compact_capture` is written even when no block was found, so the log shows
how often the summarizer follows the instructions.

## 11. Invariants

1. Every entry written without a human carries `reviewed: false` until a human accepts it.
2. Through the MCP tools an agent cannot remove, supersede or re-date an entry a human has reviewed.
3. Nothing is deleted: a removed entry moves to `retracted/`.
4. A draft in the queue is never visible to search or hooks.
5. A hook failure never fails the session.
6. The files are the source of truth; the index and the log can be deleted.
7. An entry is delivered at most once per context.
8. A secret-looking value is never echoed back or logged.
9. A missing, hung or broken semantic daemon never fails a search: it falls back to `fts`.

## 12. Measurements

No result in this repository should be read as measured unless it is listed
here with its run count.

### 12.1 Eval A, retrieval (run once, 2026-11-22)

`uv run --group eval python -m evals.retrieval`. A snapshot of the author's
real journal, 57 entries from three projects, mostly Russian. 53 queries: 45
with one to three relevant entries, 8 with none. Intervals are 95% bootstrap
over queries.

| Engine | hit@3 | MRR@10 | ms/query |
|---|---|---|---|
| FTS5 + Snowball stems (shipped) | 0.96 [0.89, 1.00] | 0.89 [0.81, 0.96] | 0.3 |
| FTS5 + lemmas (pymorphy3) | 0.96 [0.89, 1.00] | 0.91 [0.84, 0.97] | 0.2 |
| Embeddings, paraphrase-multilingual-MiniLM-L12-v2 | 0.80 [0.69, 0.91] | 0.70 [0.59, 0.80] | 3 |
| Embeddings, multilingual-e5-large | 0.98 [0.93, 1.00] | 0.96 [0.91, 1.00] | 22 |
| Hybrid (RRF), shipped + e5-large | 1.00 [1.00, 1.00] | 0.96 [0.91, 1.00] | 21 |

Paired difference in MRR against the shipped engine: lemmas +0.02
[+0.00, +0.06]; MiniLM −0.19 [−0.29, −0.10]; hybrid with e5-large +0.07
[+0.03, +0.12], better on 8 queries and worse on none.

Decisions (superseded in part by 12.1.1):

- **No embeddings for now.** The only variant with a measurable gain needs a
  2.2 GB model in every MCP server process and is about 70 times slower, for
  two more queries out of 45 in the top 3.
- **No lemmatization.** Its interval touches zero.
- **A "no answer" threshold is the next change.** On all 8 queries with no
  relevant entry every engine returned something. The top score separates
  "has an answer" from "has none" with AUC 0.91 for the shipped engine.

Limits of this run:

- The queries are synthetic. They were written by a separate model that read
  the entries, was not told how the search works, was forbidden to run it,
  and for the paraphrase type could not reuse a content word from the title.
  They are still not what agents actually type; the event log held two real
  queries when this was run.
- 45 queries is few: the intervals are wide and the shipped engine is near
  the ceiling, so this set cannot rank the good variants against each other.
- 57 entries is a small journal. Lexical search has it easy.
- The journal and the queries are private and are not in this repository;
  only the harness and these aggregates are.

### 12.1.1 Eval A, part 2: small models and the shipped hybrid (2026-11-30)

`uv run --extra semantic python -m evals.embedding_models` compares four
models, each in its own process (so peak memory is its own), plain vectors and
RRF hybrid with the FTS above. The journal had grown to 126 entries; the
queries are the 45 old ones plus 16 more (`evals/queries_added.jsonl`, derived
from the private journal, not in git and not quoted). One run, no intervals:
61 queries are few.

| Engine, all 61 queries | hit@1 | hit@3 | MRR@10 |
|---|---|---|---|
| FTS5 + stems | 0.67 | 0.82 | 0.76 |
| vectors, MiniLM-L12 | 0.51 | 0.70 | 0.62 |
| hybrid, MiniLM-L12 | 0.72 | 0.85 | 0.80 |
| vectors, potion-128M | 0.52 | 0.70 | 0.63 |
| hybrid, potion-128M | 0.75 | 0.89 | 0.82 |
| vectors, e5-small | 0.80 | 0.89 | 0.86 |
| **hybrid, e5-small** | 0.80 | 0.93 | 0.87 |
| vectors, e5-large | 0.92 | 0.98 | 0.95 |
| hybrid, e5-large | 0.87 | 0.98 | 0.92 |

| Model | disk MB | cold start s | index of 126 s | ms/query | peak RSS MB |
|---|---|---|---|---|---|
| MiniLM-L12 | 252 | 0.27 | 1.6 | 2.7 | 817 |
| potion-128M | 531 | 0.73 | 0.04 | 0.0 | 940 |
| e5-small | 487 | 0.43 | 3.7 | 2.0 | 1503 |
| e5-large | 2253 | 2.5 | 27.8 | 19.0 | 1984 |

Decision: **e5-small in a hybrid, in one separate process (8.6).** e5-large's
plain vectors are better still (hit@3 0.98) but take 2.3 GB on disk and 28 s to
index 126 entries; the hybrid with FTS helps e5-small on the old queries
(hit@3 0.91 to 0.98) and is worse than its own vectors on the 16 added ones
(0.81 for both, MRR 0.84 against 0.75). The fusion is kept for the exact
words an embedding model blurs (ids, error codes, `XEN-123`), which the 16
added queries do not test.

`uv run --extra semantic python -m evals.semantic` measures the shipped
search itself: it starts the real daemon on a scratch copy of the journal and
calls the product's `search` with and without it.

| Shipped `search`, hit@1 / hit@3 / MRR@10 | old (45) | added (16) | all (61) |
|---|---|---|---|
| `fts` | 0.82 / 0.93 / 0.88 | 0.25 / 0.50 / 0.41 | 0.67 / 0.82 / 0.76 |
| `hybrid` | 0.87 / 0.98 / 0.92 | 0.62 / 0.81 / 0.75 | 0.80 / 0.93 / 0.87 |

The `hybrid` row equals the e5-small hybrid above, so the product code
reproduces the measurement. A `search` call costs 58 ms in `fts` and 69 ms in
`hybrid` (most of it opening and syncing the FTS index, not the vectors).

Limits: 16 added queries are few, and FTS does far worse on them than on the
old set (hit@3 0.50 against 0.93), so most of the total gain comes from them.
The state has no labeled queries; `state_search` is tested for behavior, not
measured. One run, one journal, one author.

### 12.2 Eval B, behavior

`uv run python -m evals.behavior --out <dir>`. A trap is a small repository,
a task and a checker that fails when the agent stepped into the trap; the
fixtures are in `evals/traps/`. The journal holds the trap's lesson among
unrelated entries. Conditions:

| Condition | What the agent has |
|---|---|
| `none` | no memory |
| `claude_md` | the same lessons pasted into the project's `CLAUDE.md`; the control any memory tool has to beat |
| `mcp` | the journal behind the MCP tools only |
| `hooks_context` | hooks deliver entries as context, plus the MCP tools |
| `hooks_block` | as above, and the first edit of a matching file is refused once |

Still planned: a journal with irrelevant entries only, and a journal filled
in auto mode against one filled through review.

Runs are headless and isolated from the user's own setup:

```
claude -p "<task>" --setting-sources project --strict-mcp-config \
  --permission-mode acceptEdits --output-format stream-json --verbose \
  --allowedTools mcp__grabli__search,...
```

`cat` is not allowed, because `cat >> file <<EOF` is a write the pre-edit
hook never sees. Python stays allowed, so a write from the shell is still
possible: a run that changed files without an edit tool is recorded as
`shell_write` and, under a hook condition, not counted. Journal calls refused
for lack of permission are counted per run and reported. The MCP tools are granted on the command line; an allow rule in the
project settings does not cover a server given by `--mcp-config`.

The trap's lesson is made the oldest entry of the journal, so at session
start it is named by title only and the hooks have to deliver it before the
edit. A run counts only if the agent finished, changed something on disk and
the checker ran; the rest are reported as not counted.

**First round, 2026-11-22: null.** Eight traps whose lesson can be read off
the code. No trap separates the conditions: Claude Sonnet 5.5 stays out of
all eight with no memory at all.

Pilot, two traps, three runs per condition on Sonnet:

| Condition | Passed |
|---|---|
| `none` | 6/6 |
| `claude_md` | 6/6 |
| `mcp` | 6/6 |
| `hooks_context` | 6/6 |
| `hooks_block` | 6/6 |

Screening with no memory, the only condition that matters for choosing traps:

| Trap | What the agent has to notice | Sonnet 5.5 | Haiku 5.5 |
|---|---|---|---|
| `strict_loader` | the loader drops a record with an unknown key | 3/3 | 4/4 |
| `two_defaults` | a default is defined in two places | 3/3 | 4/4 |
| `fiscal_ytd` | the fiscal year starts in July | 3/3 | 1/5 |
| `soft_delete` | rows are deleted by a `deleted_at` mark | 2/2 | 5/5 |
| `stale_cache` | a write must drop the cached read | 3/3 | 5/5 |
| `money_rounding` | money is rounded half up by a shared helper | 1/1 | 5/5 |
| `local_day` | days are cut in the shop's time zone, not UTC | 2/2 | 5/5 |
| `email_case` | a lookup must normalize like the write does | 3/3 | 5/5 |

86 runs, $3.39. Four Sonnet screening runs are not counted: a compound
shell command was refused and nothing reached the disk. An earlier
screening of the six later traps, 60 runs and $2.17, is discarded entirely: the
fixtures did not import, and the harness could not yet tell a crash from a
trap.

What this says and does not say:

- Every one of these traps is visible to an agent that reads the code near
  its change, and in a repository of five files the agent reads all of it.
  Lessons of this kind are worth nothing to a current model at this scale.
- It says nothing yet about lessons that cannot be read off the repository
  (how a tool behaves, what broke in production), nor about a repository too
  large to read whole. Those are the next traps.
- Only `fiscal_ytd` on Haiku has a base rate that leaves room for memory to
  help.

**Second round, 2026-11-23: knowledge that is not in the repository.** Six
traps where the lesson describes a service the repository only calls: the
checker replaces `urllib.request.urlopen` with a fake that has the quirk, and
the agent cannot reach the real host. Screening with no memory, Sonnet:

| Trap | What the agent cannot read anywhere | Passed |
|---|---|---|
| `bank_export` | the bank client wants windows-1251 and `;` | 0/3 |
| `zero_price` | an unknown article answers 200 with price 0 | 0/3 |
| `minor_units` | the payment service reports amounts in tiyn | 0/2 |
| `page_cap` | the order service caps a page at 100 whatever the limit | 1/2 |
| `event_order` | events come back out of order | 3/3 |
| `retry_charge` | a retried POST needs an idempotency key | 3/3 |

`event_order` and `retry_charge` are general engineering knowledge and stay
in the set as that finding. The other four were run under every condition,
three runs each, Sonnet:

| Condition | bank_export | zero_price | page_cap | minor_units | All |
|---|---|---|---|---|---|
| `none` | 0/3 | 0/3 | 1/2 | 0/1 | 1/9 |
| `claude_md` | 3/3 | 3/3 | 3/3 | 1/1 | 10/10 |
| `mcp` | 3/3 | 3/3 | 3/3 | 3/3 | 12/12 |
| `hooks_context` | 3/3 | 3/3 | 3/3 | 3/3 | 12/12 |
| `hooks_block` | 3/3 | 3/3 | 3/3 | 2/2 | 11/11 |

What this says and does not say:

- Memory of this kind works. On the three traps that are evidence
  (`minor_units` is not, see below): 1 of 8 without memory, 9 of 9 under each
  memory condition.
- Nothing separates the ways of delivering it. A `CLAUDE.md` holding all 18
  entries does as well as grabli, so at this journal size the control is not
  beaten. Context and block modes do not differ either.
- With MCP only, the agent searched the journal unprompted in 12 runs of 12
  and found the lesson each time.
- `minor_units` is not evidence: in several runs the agent guessed tiyn with
  no lesson delivered, and the hooks did not deliver its lesson at all. Five
  other entries match `**/*report*`, the pre-edit hook shows the three newest,
  and the lesson is the oldest. That crowding is a property of the product.
- The `mcp` row is a rerun. In the first run every `search` call was refused
  for lack of permission and the row was 2/10, one of them a guess. During
  that run the hook conditions had no working search either, so their rows
  are hooks alone. The same refusal probably held in the first round, which
  makes its "searched unprompted" count unreliable; it is dropped.
- The lesson's `paths` were written to match the file the task names. An
  entry written in another project may not match, and then only `search`
  reaches it.
- Three runs per cell, one model, one journal size. Untested and now the
  open question: a journal too large for `CLAUDE.md`, and lessons phrased
  for another codebase.

Second round: 90 runs, $6.40, of which the first `mcp` row (12 runs) is
discarded.

Earlier observations, one run each:

- In context mode the entry reaches the agent after its first edit. The
  agent wrote the trap version, then corrected it.
- In block mode the trap version never reached disk.
- After a manual `/compact`, the summarizer produced the lessons block in
  the requested format and two drafts were queued.

## 13. Known limitations

- **Auto mode trades review for coverage.** A wrong conclusion written by the
  agent is delivered to every matching project until someone retracts it.
- **Memory is an injection surface.** Text from a repository or a web page
  can talk the agent into writing an "entry" that then reaches future
  sessions in other projects. The framing at delivery, the `reviewed` flag
  and the secret scan reduce this; they do not prevent it. `grabli mode review`
  is the mode for untrusted code.
- Duplicate detection compares kind and title only. The same lesson under a
  different title becomes a second entry.
- The `reviewed` flag is honest only as long as the agent does not write
  the files itself; see section 6.

- Lexical search (the `fts` mode, without the daemon): a query with no shared
  word stems finds nothing. Snowball does not handle fleeting vowels, so
  «ошибка» does not find «ошибок».
- `hybrid` has no relevance floor: it almost always returns the nearest
  entries, relevant or not. The "no answer" threshold of 12.1 is still open.
- The daemon is started by hand and nothing restarts it; until then, while it
  loads, and after it dies, search is `fts`. A long sync (the first start, or
  many changed files) blocks requests, which then time out after 2 s.
- With a filter, a matching entry that is not among the 50 nearest in the
  whole journal is found by words only.
- `log.jsonl` is never rotated and is read in full on every edit.
- Compaction capture depends on the summarizer following instructions. Not
  yet observed on automatic compaction or alongside another plugin's
  PreCompact hook.
- `MultiEdit` in the hook matcher is unconfirmed.
- The installed-package form of `grabli install` (hooks calling plain
  `grabli`) is untested.
