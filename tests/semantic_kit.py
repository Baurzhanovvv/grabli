"""Test kit for semantic search: a deterministic embedder and helpers. No model, no numpy."""

from __future__ import annotations

import hashlib
import json
import math
import re
import socket
import time
from datetime import date
from pathlib import Path
from typing import Any

from grabli.models import Entry
from grabli.semantic import MAX_REQUEST, socket_path
from grabli.store import Store

DIM = 1024
# Words that mean one thing to this "model" and nothing to the lexical search.
CONCEPTS = {
    "машина": "car",
    "автомобиль": "car",
    "машины": "car",
    "машину": "car",
    "авто": "car",
    "ремонт": "fix",
    "починка": "fix",
    "деньги": "money",
    "платёж": "money",
    "платеж": "money",
}


class FakeEmbedder:
    """Bag of words hashed into buckets; synonyms from CONCEPTS share a bucket."""

    name = "fake-bag-of-words"

    def __init__(self) -> None:
        self.embedded: list[str] = []
        self.queries: list[str] = []
        self.broken = False
        self.poison: str | None = None  # a text containing this makes the model fail
        self.fail_if = None  # or any predicate over the batch of texts
        self.delay = 0.0
        self.calls = 0

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * DIM
        for word in re.findall(r"\w+", text.lower().replace("ё", "е")):
            concept = CONCEPTS.get(word, word)
            vector[int(hashlib.sha1(concept.encode()).hexdigest(), 16) % DIM] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    def passages(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        time.sleep(self.delay)
        if self.broken:
            raise RuntimeError("model is down")
        if self.poison and any(self.poison in text for text in texts):
            raise RuntimeError("the model chokes on this text")
        if self.fail_if and self.fail_if(texts):
            raise RuntimeError("the model fails here")
        self.embedded.extend(texts)
        return [self._vector(text) for text in texts]

    def query(self, text: str) -> list[float]:
        self.queries.append(text)
        return self._vector(text)


def add_entry(store: Store, title: str, body: str, **fields: Any) -> Entry:
    kind = fields.pop("kind", "mistake")
    entry = Entry.model_validate(
        {
            "id": store.new_id(kind),
            "kind": kind,
            "title": title,
            "body": body,
            "created": date(2026, 11, 1),
            "last_verified": date(2026, 11, 1),
            **fields,
        }
    )
    store.save(entry)
    return entry


def raw_request(root: Path, data: bytes, *, half_close: bool = False, wait: float = 5.0) -> Any:
    """Send bytes as they are and return the decoded reply line, or None when none came."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(wait)
        sock.connect(str(socket_path(root)))
        try:
            sock.sendall(data)
            if half_close:
                sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass  # the daemon may answer and close before we finish writing
        buffer = b""
        try:
            while b"\n" not in buffer:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buffer += chunk
        except OSError:
            pass
    return json.loads(buffer.split(b"\n", 1)[0]) if buffer.strip() else None


def padded_status(total: int) -> bytes:
    """A valid `status` request line of exactly `total` bytes, newline not counted."""
    base = json.dumps({"op": "status", "pad": ""}).encode()
    assert total >= len(base)
    return base.replace(b'"pad": ""', b'"pad": "' + b"x" * (total - len(base)) + b'"') + b"\n"


assert MAX_REQUEST == 64 * 1024
