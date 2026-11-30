"""The daemon's `neighbors_all` and `members`: ties, sets, size of a page, a waiting client."""

from __future__ import annotations

import socket
import threading
import time

from grabli import semantic, semantic_pairs
from grabli.semantic import socket_path
from tests.semantic_kit import FakeEmbedder, add_entry, raw_request


class SameVector(FakeEmbedder):
    """Every text is the same exact vector: all cosines are equal, to the last bit."""

    def _vector(self, text: str) -> list[float]:
        return [0.5, 0.5, 0.5, 0.5, 0.0, 0.0, 0.0, 0.0]


def _all(root, **options):
    return semantic.request(root, {"op": "neighbors_all", **options})


def test_ties_go_to_the_lower_position(short_home, start_daemon):
    entries = [add_entry(short_home, f"Запись {n}", "Текст.") for n in range(7)]
    start_daemon(SameVector())
    reply = _all(short_home.root, k=2, threshold=0.5)
    keys = sorted(e.id for e in entries)
    expected = []
    for key in keys:
        others = [o for o in keys if o != key][:2]  # equal scores: the lowest positions
        expected += [["journal", key, "journal", other, 1.0] for other in others]
    assert reply["pairs"] == expected
    assert _all(short_home.root, k=2, threshold=0.5)["pairs"] == expected  # and again


def test_a_page_never_holds_more_rows_than_the_cap(short_home, start_daemon, monkeypatch):
    for n in range(25):
        add_entry(short_home, f"Запись {n}", "Текст.")
    start_daemon(SameVector())
    monkeypatch.setattr(semantic_pairs, "MAX_ROWS", 30)
    reply = _all(short_home.root, k=3, threshold=0.5, limit=1000)
    assert len(reply["pairs"]) <= 30 and reply["next"] == 10  # 30 rows, 3 each
    seen, offset = 0, 0
    while offset is not None:
        page = _all(short_home.root, k=3, threshold=0.5, offset=offset)
        seen += len(page["pairs"])
        offset = page["next"]
    assert seen == 25 * 3


def test_the_cap_keeps_a_reply_under_the_clients_limit():
    row = ["state", "n" * 64 + "/" + "k" * 200, "state", "n" * 64 + "/" + "k" * 200, 0.999999]
    assert semantic_pairs.MAX_ROWS * len(str(row).encode()) < semantic.MAX_REPLY // 1.5


def _members(root, token, add, **extra):
    return semantic.request(root, {"op": "members", "token": token, "add": add, **extra})


def test_neighbours_inside_a_set(short_home, start_daemon):
    a1 = add_entry(short_home, "Автомобиль не заводился", "Сел аккумулятор.")
    a2 = add_entry(short_home, "Машина не заводился", "Сел аккумулятор.")
    far = add_entry(short_home, "Автомобиль не заводился", "Сел аккумулятор.", kind="decision")
    start_daemon()
    root = short_home.root
    assert _members(root, "t1", [["journal", a1.id]])["count"] == 1
    assert _members(root, "t1", [["journal", a2.id], ["journal", "m-nothere"]])["count"] == 3
    reply = _all(root, k=3, threshold=0.5, members="t1")
    assert reply["total"] == 2  # the missing document is not there
    assert {(p[1], p[3]) for p in reply["pairs"]} == {(a1.id, a2.id), (a2.id, a1.id)}
    assert far.id not in str(reply["pairs"])
    assert _members(root, "t1", [["journal", far.id]], reset=True)["count"] == 1
    assert _all(root, members="t1")["pairs"] == []  # one document: nobody to be near


def test_sets_are_checked_and_old_ones_go(short_home, start_daemon):
    start_daemon()
    root = short_home.root
    for token in ("", "A", "x" * 65, 5, "a b"):
        assert _members(root, token, [])["error"] == "bad_token"
    for bad in ("x", [["journal"]], [["nope", "m-1"]], [["journal", 5]], [["journal", ""]]):
        assert _members(root, "t", bad)["error"] == "bad_add"
    assert _all(root, members="never")["error"] == "unknown_members"
    assert _all(root, members=5)["error"] == "unknown_members"
    for n in range(5):
        assert _members(root, f"set{n}", [])["ok"] is True
    assert _all(root, members="set0")["error"] == "unknown_members"  # pushed out: 4 are kept
    assert _all(root, members="set4")["ok"] is True


def test_a_set_has_a_size_limit(short_home, start_daemon, monkeypatch):
    start_daemon()
    from grabli import semantic_server

    monkeypatch.setattr(semantic_server, "MEMBERS_MAX", 3)
    root = short_home.root
    assert _members(root, "t", [["journal", f"m-{n}"] for n in range(3)])["count"] == 3
    assert _members(root, "t", [["journal", "m-9"]])["error"] == "too_many"
    assert _all(root, members="t")["error"] == "unknown_members"  # dropped with the error


def test_a_request_that_waited_in_a_buffer_is_answered(short_home, start_daemon):
    """The daemon is busy with one request; another, already sent, must not be dropped as late."""
    daemon = start_daemon(request_deadline=0.3)
    real = daemon.handle

    def handle(raw: bytes):
        if b"slow" in raw:
            time.sleep(0.6)
        return real(raw)

    daemon.handle = handle  # type: ignore[method-assign]
    root = short_home.root

    def connect() -> socket.socket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(5)
        sock.connect(str(socket_path(root)))
        return sock

    idle = connect()  # registered, says nothing yet
    first = connect()
    first.sendall(b'{"op": "status", "tag": "slow"}\n')
    time.sleep(0.15)  # the daemon sleeps in the first request
    idle.sendall(b'{"op": "status", "tag": "slow"}\n')  # readable, with a connection behind it
    waiting = connect()
    waiting.sendall(b'{"op": "status"}\n')
    replies = {}

    def read(name: str, sock: socket.socket) -> None:
        replies[name] = sock.recv(65536)

    threads = [
        threading.Thread(target=read, args=item)
        for item in (("first", first), ("idle", idle), ("waiting", waiting))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(8)
    assert all(b'"ok": true' in replies.get(name, b"") for name in ("first", "idle", "waiting"))
    for sock in (idle, first, waiting):
        sock.close()
    assert raw_request(root, b'{"op": "status"}\n')["ok"] is True
