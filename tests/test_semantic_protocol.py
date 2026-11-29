"""Daemon protocol and connection handling. Fake embedder."""

from __future__ import annotations

import os
import socket
import time

import pytest

from grabli import semantic
from grabli.semantic import MAX_REQUEST, socket_path
from grabli.state import State
from tests.semantic_kit import add_entry, padded_status, raw_request

FAST = {"connect_timeout": 0.3, "reply_timeout": 0.4}


def _ids(found):
    return [item["id"] for item in found]


# --- protocol -----------------------------------------------------------------


def test_search_neighbors_and_status_roundtrip(short_home, start_daemon):
    car = add_entry(short_home, "Автомобиль не заводился", "Сел аккумулятор.")
    money = add_entry(short_home, "Платёж ушёл дважды", "Нет идемпотентности.")
    State(short_home).set("pm", "pm.state", {"focus": "ремонт машины", "next": "ждать запчасти"})
    start_daemon()

    found = semantic.search(short_home.root, "машина", scope="journal")
    assert _ids(found)[0] == car.id
    assert {item["kind"] for item in found} == {"journal"}

    state = semantic.search(short_home.root, "починка авто", scope="state")
    assert state[0] | {"score": 0} == {
        "kind": "state",
        "id": "pm/pm.state",
        "namespace": "pm",
        "key": "pm.state",
        "score": 0,
    }

    everything = semantic.search(short_home.root, "деньги", scope="all", limit=10)
    assert {item["kind"] for item in everything} == {"journal", "state"}
    assert everything[0]["id"] == money.id

    near = semantic.neighbors(short_home.root, "journal", car.id, k=5)
    assert car.id not in _ids(near)  # never itself
    assert _ids(near)[0] == "pm/pm.state"  # the state record about a car repair

    reply = semantic.request(short_home.root, {"op": "status"})
    assert reply["ok"] is True
    assert reply["docs"] == {"journal": 2, "state": 1}
    assert reply["model"] == "fake-bag-of-words"
    assert reply["pid"] == os.getpid()  # the daemon runs in this process in the tests


def test_namespace_narrows_state_documents_only(short_home, start_daemon):
    entry = add_entry(short_home, "Про машину", "Текст.")
    State(short_home).set("pm", "a", {"text": "машина"})
    State(short_home).set("dev", "b", {"text": "машина"})
    start_daemon()
    found = semantic.search(short_home.root, "машина", scope="all", namespace="pm")
    assert set(_ids(found)) == {entry.id, "pm/a"}


@pytest.mark.parametrize(
    "payload,code",
    [
        (b"not json\n", "bad_json"),
        (b"\xff\xfe\x00garbage\n", "bad_json"),
        (b"[" * 50_000 + b"\n", "bad_json"),  # nesting deep enough to hit the recursion limit
        (b"[1, 2]\n", "bad_request"),
        (b'"search"\n', "bad_request"),
        (b'{"op": "drop_table"}\n', "unknown_op"),
        (b'{"op": ["search"]}\n', "unknown_op"),
        (b"{}\n", "unknown_op"),
        (b'{"op": "search"}\n', "bad_query"),
        (b'{"op": "search", "query": "   "}\n', "bad_query"),
        (b'{"op": "search", "query": 5}\n', "bad_query"),
        (b'{"op": "search", "query": "x", "limit": 0}\n', "bad_limit"),
        (b'{"op": "search", "query": "x", "limit": 51}\n', "bad_limit"),
        (b'{"op": "search", "query": "x", "limit": true}\n', "bad_limit"),
        (b'{"op": "search", "query": "x", "limit": "5"}\n', "bad_limit"),
        (b'{"op": "search", "query": "x", "limit": 2.0}\n', "bad_limit"),
        (b'{"op": "search", "query": "x", "scope": "everything"}\n', "bad_scope"),
        (b'{"op": "search", "query": "x", "scope": ["all"]}\n', "bad_scope"),
        (b'{"op": "search", "query": "x", "namespace": "../etc"}\n', "bad_namespace"),
        (b'{"op": "search", "query": "x", "namespace": 7}\n', "bad_namespace"),
        (b'{"op": "neighbors", "kind": "x", "id": "m"}\n', "bad_kind"),
        (b'{"op": "neighbors", "kind": "journal"}\n', "bad_id"),
        (b'{"op": "neighbors", "kind": "journal", "id": "m", "k": 99}\n', "bad_k"),
        (b'{"op": "neighbors", "kind": "journal", "id": "m-aaaaaa"}\n', "unknown_document"),
    ],
)
def test_garbage_gets_an_error_and_the_daemon_survives(short_home, start_daemon, payload, code):
    start_daemon()
    reply = raw_request(short_home.root, payload)
    assert reply == {"ok": False, "error": code}
    assert semantic.request(short_home.root, {"op": "status"})["ok"] is True


def test_limits_accept_the_edges(short_home, start_daemon):
    for index in range(3):
        add_entry(short_home, f"Запись номер {index}", "текст")
    start_daemon()
    for limit in (1, 50):
        assert semantic.search(short_home.root, "запись", scope="all", limit=limit) is not None
    assert len(semantic.search(short_home.root, "запись", scope="all", limit=2)) == 2


def test_request_size_limit_is_exactly_64_kb(short_home, start_daemon):
    start_daemon()
    assert raw_request(short_home.root, padded_status(MAX_REQUEST))["ok"] is True
    assert raw_request(short_home.root, padded_status(MAX_REQUEST + 1)) == {
        "ok": False,
        "error": "too_large",
    }
    # No newline at all and far more than the limit: still an answer, still alive.
    assert raw_request(short_home.root, b"x" * 300_000)["error"] == "too_large"
    assert semantic.request(short_home.root, {"op": "status"})["ok"] is True


def test_a_request_without_newline_counts_after_half_close(short_home, start_daemon):
    start_daemon()
    reply = raw_request(short_home.root, b'{"op": "status"}', half_close=True)
    assert reply["ok"] is True


def test_long_query_is_cut_not_refused(short_home, start_daemon):
    entry = add_entry(short_home, "Про машину", "Текст.")
    daemon = start_daemon()
    found = semantic.search(short_home.root, "машина " + "слово " * 9000, scope="journal")
    assert entry.id in _ids(found)
    assert len(daemon.embedder.queries[-1]) <= semantic.MAX_QUERY_CHARS


def test_two_clients_in_a_row(short_home, start_daemon):
    start_daemon()
    assert semantic.request(short_home.root, {"op": "status"})["ok"] is True
    assert semantic.request(short_home.root, {"op": "status"})["ok"] is True


def _connect(root):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(socket_path(root)))
    return sock


def test_silent_connections_do_not_delay_a_normal_client(short_home, start_daemon):
    add_entry(short_home, "Про машину", "Текст.")
    start_daemon()  # the production deadlines: 1 s per request, 64 connections
    silent = [_connect(short_home.root) for _ in range(10)]
    try:
        started = time.monotonic()
        found = semantic.search(short_home.root, "машина", scope="journal")
        assert found and time.monotonic() - started < 0.5
    finally:
        for sock in silent:
            sock.close()


def test_a_client_that_trickles_bytes_is_dropped_at_the_deadline(short_home, start_daemon):
    start_daemon()
    slow = _connect(short_home.root)
    slow.settimeout(3)
    try:
        started = time.monotonic()
        for _ in range(30):
            slow.sendall(b" ")  # never a newline
            time.sleep(0.05)
            began = time.monotonic()
            assert semantic.request(short_home.root, {"op": "status"})["ok"] is True
            assert time.monotonic() - began < 0.5  # nobody waits for the slow one
            if time.monotonic() - started > 0.7:
                break
        slow.settimeout(0.5)
        with pytest.raises(OSError):  # the daemon has closed it
            for _ in range(50):
                slow.sendall(b" ")
                time.sleep(0.05)
    finally:
        slow.close()


def test_connections_over_the_limit_are_closed_at_once(short_home, start_daemon):
    start_daemon()
    held, refused = [], 0
    try:
        for _ in range(100):
            try:
                held.append(_connect(short_home.root))
            except OSError:
                refused += 1  # the queue was full for a moment: also "not let in"
            time.sleep(0.002)  # let the daemon accept
        time.sleep(0.3)
        closed = 0
        for sock in held:
            sock.settimeout(0.05)
            try:
                if sock.recv(1) == b"":
                    closed += 1
            except OSError:
                pass  # still open and silent
        assert closed + refused >= 100 - semantic.MAX_CONNECTIONS
        assert closed + refused < 100  # and the first ones were let in
    finally:
        for sock in held:
            sock.close()
    time.sleep(1.2)  # the deadline clears the ones that were let in
    assert semantic.request(short_home.root, {"op": "status"})["ok"] is True


def test_a_client_that_leaves_early_does_not_hurt(short_home, start_daemon):
    add_entry(short_home, "Про машину", "Текст.")
    start_daemon()
    for _ in range(5):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(str(socket_path(short_home.root)))
        sock.sendall('{"op": "search", "query": "машина", "scope": "all"}\n'.encode())
        sock.close()  # never reads the reply
    assert semantic.request(short_home.root, {"op": "status"})["ok"] is True
