"""Entry format: a markdown file with YAML frontmatter."""

from __future__ import annotations

import secrets
import string
from datetime import date
from typing import Literal

import pathspec
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from . import shared

Kind = Literal["mistake", "decision"]

_ID_ALPHABET = string.ascii_lowercase + string.digits
_DELIMITER = "---"


class EntryError(ValueError):
    """A file or a proposal is not a valid entry."""


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str | None = None
    commit: str | None = None
    found_by: str | None = None


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[md]-[a-z0-9]{6}$")
    kind: Kind
    title: str = Field(min_length=3, max_length=200)
    project: str | None = None
    stack: list[str] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)
    source: Source | None = None
    created: date
    last_verified: date
    superseded_by: str | None = None
    # False for entries written without a human: by the agent or by compaction capture.
    reviewed: bool = True
    body: str = Field(min_length=1)
    # Never part of the file: the unix account that owns it, set when it is read (shared mode).
    _writer: str | None = PrivateAttr(default=None)

    @property
    def writer(self) -> str | None:
        return self._writer

    def mark_writer(self, name: str | None) -> None:
        self._writer = name

    @field_validator("stack")
    @classmethod
    def _normalize_stack(cls, value: list[str]) -> list[str]:
        seen: dict[str, None] = {}
        for tag in value:
            tag = tag.strip().lower()
            if tag:
                seen[tag] = None
        return list(seen)

    @field_validator("paths")
    @classmethod
    def _valid_globs(cls, value: list[str]) -> list[str]:
        patterns = [p.strip() for p in value if p.strip()]
        for pattern in patterns:
            try:
                pathspec.PathSpec.from_lines("gitignore", [pattern])
            except Exception as exc:  # pathspec raises its own error types per pattern kind
                raise ValueError(f"invalid glob {pattern!r}: {exc}") from exc
        return patterns

    @field_validator("title", "body", mode="before")
    @classmethod
    def _strip_text(cls, value: object) -> object:
        # Before length checks, so whitespace-only text is rejected instead of saved empty.
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _id_matches_kind(self) -> Entry:
        if self.id[0] != self.kind[0]:
            raise ValueError(f"id {self.id!r} does not match kind {self.kind!r}")
        return self


def new_id(kind: Kind) -> str:
    suffix = "".join(secrets.choice(_ID_ALPHABET) for _ in range(6))
    return f"{kind[0]}-{suffix}"


class _NoAliasLoader(yaml.SafeLoader):
    """`SafeLoader` that refuses an alias while the nodes are composed, before anything expands.

    Nested aliases grow without bound (a few KB of frontmatter can mean gigabytes), and the
    entries grabli writes have none. An anchor alone is harmless. One pass, no second parse.
    """

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise EntryError("frontmatter uses YAML aliases")
        return super().compose_node(parent, index)


def _load_no_aliases(text: str):
    return yaml.load(text, Loader=_NoAliasLoader)  # noqa: S506 - a SafeLoader subclass


def parse(text: str) -> Entry:
    """Parse the text of an entry file. Raises EntryError naming what is wrong."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != _DELIMITER:
        raise EntryError("file does not start with a '---' frontmatter block")
    try:
        end = next(i for i, line in enumerate(lines[1:], start=1) if line.strip() == _DELIMITER)
    except StopIteration:
        raise EntryError("frontmatter block is not closed with '---'") from None
    front = "\n".join(lines[1:end])
    try:
        meta = (_load_no_aliases(front) if shared.enabled() else yaml.safe_load(front)) or {}
    except yaml.YAMLError as exc:
        detail = "" if shared.enabled() else f": {exc}"  # a file of another account: no excerpt
        raise EntryError(f"frontmatter is not valid YAML{detail}") from exc
    except RecursionError:
        raise EntryError("frontmatter is nested too deeply") from None
    if not isinstance(meta, dict):
        raise EntryError("frontmatter must be a mapping")
    return build({**meta, "body": "\n".join(lines[end + 1 :])}, redact=shared.enabled())


def title_key(title: str) -> str:
    """Titles that differ only in case, ё/е or spacing are the same entry."""
    return " ".join(title.lower().replace("ё", "е").split())


def build(fields: dict, redact: bool = False) -> Entry:
    """Validate fields into an Entry. Raises EntryError with field names.

    `redact`: fields that came from a file of another account; the error then names the kind
    of problem and never quotes the message, which may repeat what the file holds.
    """
    try:
        return Entry.model_validate(fields)
    except ValidationError as exc:
        key = "type" if redact else "msg"
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'entry'}: {err[key]}" for err in exc.errors()
        )
        raise EntryError(problems) from exc


class _PlainDumper(yaml.SafeDumper):
    """Equal dates must not become `&id001` / `*id001`: the files are read and edited by hand."""

    def ignore_aliases(self, data: object) -> bool:
        return True


def dump(entry: Entry) -> str:
    """Serialize an entry to file text. Deterministic, so it doubles as a fingerprint source."""
    meta = entry.model_dump(exclude={"body"})
    for optional in ("project", "source"):
        if meta[optional] is None:
            del meta[optional]
    if meta["reviewed"]:
        del meta["reviewed"]  # written only when false; reviewed files stay as they were
    if meta.get("source"):
        meta["source"] = {k: v for k, v in meta["source"].items() if v is not None}
    front = yaml.dump(
        meta, Dumper=_PlainDumper, allow_unicode=True, sort_keys=False, default_flow_style=None
    )
    return f"{_DELIMITER}\n{front}{_DELIMITER}\n{entry.body}\n"
