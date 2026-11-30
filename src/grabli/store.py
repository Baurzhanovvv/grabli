"""File store: entries and pending drafts as markdown files under GRABLI_HOME."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, date, datetime
from pathlib import Path

from . import shared
from .models import Entry, EntryError, Kind, dump, new_id, parse, title_key

_ID_RE = re.compile(r"^[md]-[a-z0-9]{6}$")
_GITIGNORE = "cache/\nrun/\nlog.jsonl\nactivity.jsonl\nstate/.log.jsonl\n"
_SHOWN_EVENTS = {"session_start", "pre_edit"}
_CONTEXT_LOST = {"compact", "clear"}  # SessionStart sources after which earlier context is gone

# Names only: a match is reported by pattern name and line, never by value.
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("API key (sk-...)", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    # Each start costs at most 31 steps, and the second part is possessive: no backtracking.
    (
        "credentials in URL",
        re.compile(r"[a-z][a-z0-9+.-]{0,30}://[^\s/:@]++:[^\s/@]{3,}+@"),
    ),
    ("bearer token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{20,}")),
    (
        "assigned secret",
        re.compile(
            r"(?i)\b(password|passwd|secret|token|api[_-]?key)\b\s*[:=]\s*['\"]?"
            r"(?=[A-Za-z0-9+/_-]*\d)[A-Za-z0-9+/_-]{12,}"
        ),
    ),
]


def home() -> Path:
    return Path(os.environ.get("GRABLI_HOME") or "~/.grabli").expanduser()


MODES = ("auto", "review")


def mode() -> str:
    """`auto`: proposals go straight into the journal. `review`: they wait in the queue.

    `GRABLI_MODE` wins; otherwise the `mode` file in the home directory. The file is what
    reaches hooks and the MCP server, which Claude Code starts in its own environment.
    """
    chosen = os.environ.get("GRABLI_MODE", "").strip().lower()
    if chosen not in MODES:
        try:
            chosen = shared.read_text(home() / "mode", 64).strip().lower()
        except (OSError, UnicodeDecodeError):
            chosen = ""
    return chosen if chosen in MODES else "auto"


_JWT_SERIES = re.compile(r"[A-Za-z0-9_.-]+")
_JWT_MIN = 10


def _jwt_start(head: str) -> int:
    """The first `eyJ` that begins a segment or follows a character that is not a word one, or -1.

    Not `head.find`: `eyJ` inside `surveyJsonService` is a camelCase identifier, not a header.
    One pass: each `find` continues after the previous hit.
    """
    start = head.find("eyJ")
    while start > 0 and (head[start - 1].isalnum() or head[start - 1] == "_"):
        start = head.find("eyJ", start + 1)
    return start


def _has_jwt(line: str) -> bool:
    """Three dot-separated segments: `eyJ` plus 10 characters, then two of 10 or more.

    Not a regular expression: a pattern that may start at every `eyJ` rescans the same run
    from each of them. Here every character is looked at a constant number of times.
    """
    if "eyJ" not in line:
        return False
    for series in _JWT_SERIES.findall(line):
        parts = series.split(".")
        for head, middle, tail in zip(parts, parts[1:], parts[2:], strict=False):
            start = _jwt_start(head)
            if start < 0 or len(head) - start - 3 < _JWT_MIN:
                continue
            if len(middle) >= _JWT_MIN and len(tail) >= _JWT_MIN:
                return True
    return False


def find_secret(text: str) -> str | None:
    """Describe the first thing in text that looks like a credential, or None."""
    for number, line in enumerate(text.splitlines(), start=1):
        for name, pattern in _SECRET_PATTERNS:
            if pattern.search(line):
                return f"{name} on line {number}"
        if _has_jwt(line):
            return f"JWT on line {number}"
    return None


_ID_MISMATCH = "id {} does not match the file name"


def _shown(value: str) -> str:
    """A value from a file in a message: not in shared mode, where the file is not ours."""
    return "(hidden)" if shared.enabled() else repr(value)


def _why(exc: Exception) -> str:
    """What a failed file is reported as: shared mode names the kind of problem only."""
    if not shared.enabled():
        return str(exc)
    if isinstance(exc, EntryError | shared.UnsafeFile):
        return str(exc)  # worded without file content
    return shared.reason(exc) if isinstance(exc, OSError) else type(exc).__name__


class Store:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or home()
        self.entries_dir = self.root / "entries"
        self.pending_dir = self.root / "pending"
        self.cache_dir = shared.cache_dir_for(self.root)  # shared mode: the account's own
        self.retracted_dir = self.root / "retracted"
        self.log_path = self.root / "log.jsonl"
        self.activity_path = self.root / "activity.jsonl"

    def _ensure(self) -> None:
        for directory in (self.entries_dir, self.pending_dir):
            shared.ensure_dir(directory)
        gitignore = self.root / ".gitignore"
        # A journal created by an older version: add what it does not ignore yet.
        try:
            text = shared.read_text(gitignore, 64 * 1024)
        except FileNotFoundError:
            shared.replace_text(gitignore, _GITIGNORE)
            return
        except (UnicodeDecodeError, shared.UnsafeFile):
            return
        present = {line.strip() for line in text.splitlines()}
        missing = [line for line in _GITIGNORE.splitlines() if line not in present]
        if missing:
            joint = "" if text.endswith("\n") or not text else "\n"
            shared.replace_text(gitignore, text + joint + "\n".join(missing) + "\n")

    def _dir(self, pending: bool) -> Path:
        return self.pending_dir if pending else self.entries_dir

    def _path(self, entry_id: str, pending: bool) -> Path:
        if not _ID_RE.fullmatch(entry_id):
            raise EntryError(f"invalid id {entry_id!r}")
        return self._dir(pending) / f"{entry_id}.md"

    def load(self, pending: bool = False) -> tuple[list[Entry], list[str]]:
        """All readable entries plus one message per file that could not be read."""
        entries: list[Entry] = []
        errors: list[str] = []
        directory = self._dir(pending)
        try:
            paths = shared.list_files(directory, ".md")
        except OSError as exc:
            return entries, [f"{directory.name}: {shared.reason(exc)}"]
        for path in paths:
            try:
                entry = self._read(path)
                if entry.id != path.stem:
                    raise EntryError(_ID_MISMATCH.format(_shown(entry.id)))
            except (EntryError, OSError, UnicodeDecodeError, RecursionError) as exc:
                errors.append(f"{shared.safe_name(path.name)}: {_why(exc)}")
                continue
            entries.append(entry)
        return entries, errors

    @staticmethod
    def _read(path: Path) -> Entry:
        """One entry file, through the one reading path (safe in shared mode)."""
        text, writer = shared.read_text_owner(path, shared.ENTRY_MAX_BYTES)
        entry = parse(text)
        entry.mark_writer(writer)
        return entry

    def get(self, entry_id: str, pending: bool = False) -> Entry | None:
        path = self._path(entry_id, pending)
        if not shared.is_file(path) and not shared.enabled():
            return None
        try:
            entry = self._read(path)
        except FileNotFoundError:
            return None
        except shared.UnsafeFile as exc:
            raise EntryError(f"{path.name}: {exc}") from None
        if entry.id != entry_id:
            raise EntryError(f"file {shared.safe_name(path.name)} holds id {_shown(entry.id)}")
        return entry

    def new_id(self, kind: Kind) -> str:
        while True:
            candidate = new_id(kind)
            taken = any(shared.exists(self._path(candidate, p)) for p in (False, True))
            if not taken and not shared.exists(self.retracted_dir / f"{candidate}.md"):
                return candidate

    def save(self, entry: Entry, pending: bool = False) -> Path:
        """Write through a temp file and rename, so a reader never sees half a file."""
        self._ensure()
        path = self._path(entry.id, pending)
        shared.atomic_write(path, dump(entry), prefix=f".{entry.id}.")
        return path

    def accept(self, entry_id: str) -> Entry:
        """Move a pending draft into the journal, stamped as verified today."""
        draft = self.get(entry_id, pending=True)
        if draft is None:
            unreviewed = self.get(entry_id)
            if unreviewed is None or unreviewed.reviewed:
                raise EntryError(f"no pending draft {entry_id!r}")
            # Written in auto mode: accepting it means a human has now read it.
            entry = unreviewed.model_copy(update={"reviewed": True, "last_verified": date.today()})
            self.save(entry)
            self.log("accept", ids=[entry_id])
            return entry
        if shared.exists(self._path(entry_id, pending=False)):
            raise EntryError(f"journal already has an entry {entry_id!r}; not overwriting it")
        entry = draft.model_copy(update={"reviewed": True, "last_verified": date.today()})
        self.save(entry)
        shared.unlink(self._path(entry_id, pending=True))
        self.log("accept", ids=[entry_id])
        return entry

    def reject(self, entry_id: str) -> None:
        path = self._path(entry_id, pending=True)
        if not shared.is_file(path):
            raise EntryError(f"no pending draft {entry_id!r}")
        shared.unlink(path)
        self.log("reject", ids=[entry_id])

    def set_mode(self, chosen: str) -> None:
        if chosen not in MODES:
            raise EntryError(f"unknown mode {chosen!r}")
        self._ensure()
        shared.replace_text(self.root / "mode", chosen + "\n")

    def retract(self, entry_id: str, reason: str, via: str = "cli") -> Path:
        """Take an entry out of the journal. The file moves to `retracted/`, it is not deleted."""
        path = self._path(entry_id, pending=False)
        if not shared.is_file(path):
            raise EntryError(f"no entry {entry_id!r} in the journal")
        shared.ensure_dir(self.retracted_dir)
        target = self.retracted_dir / path.name
        shared.move(path, target)
        self.log("retract", ids=[entry_id], reason=reason, via=via)
        return target

    def find_by_title(self, title: str, kind: Kind) -> Entry | None:
        """The active journal entry of this kind with the same title, if any."""
        key = title_key(title)
        for entry in self.load()[0]:
            same = entry.kind == kind and title_key(entry.title) == key
            if same and entry.superseded_by is None:
                return entry
        return None

    def log(self, event: str, **fields: object) -> None:
        """Append one usage event. The log is what the evals read."""
        self._ensure()
        record = {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "event": event, **fields}
        shared.append_text(self.log_path, json.dumps(record, ensure_ascii=False) + "\n")

    def activity(self, event: str, root: Path | str, **fields: object) -> None:
        """Append one project activity event. Read by `grabli status`.

        Kept apart from `log.jsonl`: this file gets a line per edit, and the log is read
        in full by `shown_ids` on every edit.
        """
        self._ensure()
        record = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "event": event,
            "root": str(Path(root).resolve()),
            **{key: value for key, value in fields.items() if value is not None},
        }
        shared.append_text(self.activity_path, json.dumps(record, ensure_ascii=False) + "\n")

    def shown_ids(self, session_id: str) -> set[str] | None:
        """Entries a hook has already delivered in this session; None when the log cannot be
        read at all (then nothing is known, and a caller must not act on a guess)."""
        shown: set[str] = set()
        if not session_id or not shared.is_file(self.log_path):
            return shown
        try:
            lines = shared.log_lines(self.log_path, errors="replace")  # a bad line is skipped
        except OSError:
            return None  # a link or FIFO in place of the log, no access
        for line in lines:
            record = shared.json_line(line)
            if record is not None:
                self._note_shown(record, session_id, shown)
        return shown

    @staticmethod
    def _note_shown(record: dict, session_id: str, shown: set[str]) -> None:
        if record.get("session_id") != session_id:
            return
        if record.get("event") not in _SHOWN_EVENTS:
            return
        if record.get("source") in _CONTEXT_LOST:
            shown.clear()  # the agent no longer has what was delivered before this
        ids = record.get("ids")
        if isinstance(ids, list):
            shown.update(i for i in ids if isinstance(i, str))
