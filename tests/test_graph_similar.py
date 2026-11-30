"""`grabli graph`, the links by meaning: the daemon's batch, all-or-nothing, scale."""

from __future__ import annotations

import json
import sys
import time
from datetime import date

import pytest

from grabli import graph, graph_similar, semantic
from grabli.state import State
from tests.semantic_kit import add_entry
from tests.test_graph import _edges, _ids, _same
from tests.test_graph_limits import _bulk

BUDGET = graph_similar.SIMILAR_BUDGET  # read before any test patches it
CAR = "Автомобиль не заводился"  # the fake model reads "автомобиль" and "машина" as one word


def _similar(result):
    return [e for e in result["edges"] if e["type"] == "similar"]


def test_the_budget_is_five_seconds():
    assert BUDGET == 5.0


def test_without_a_daemon_there_are_no_similar_links(store):
    add_entry(store, "Машина", "x")
    add_entry(store, "Машина", "y")
    result = graph.build_graph(store)
    assert (result["mode"], result["similar"], result["truncated"]) == ("plain", "none", False)
    assert _similar(result) == []
    assert len(_ids(result, "entry")) == 2


def test_no_similar_option_says_off(short_home, start_daemon):
    add_entry(short_home, CAR, "Сел аккумулятор.")
    start_daemon()
    result = graph.build_graph(short_home, similar=False)
    assert (result["mode"], result["similar"]) == ("plain", "off")


def test_similar_links_from_the_daemon(short_home, start_daemon):
    store = short_home
    car1 = add_entry(store, CAR, "Сел аккумулятор.")
    car2 = add_entry(store, "Машина не заводился", "Сел аккумулятор.")
    money = add_entry(store, "Платёж ушёл дважды", "Нет идемпотентности.")
    State(store).set("pm", "garage", {"text": "ремонт машины", "x": "Сел аккумулятор"})
    start_daemon()
    result = graph.build_graph(store)
    assert (result["mode"], result["similar"], result["truncated"]) == ("semantic", "full", False)
    similar = _similar(result)
    pair = tuple(sorted((f"entry:{car1.id}", f"entry:{car2.id}")))
    assert pair in {(e["source"], e["target"]) for e in similar}
    assert len({(e["source"], e["target"]) for e in similar}) == len(similar)  # no duplicates
    for edge in similar:
        assert edge["source"] < edge["target"]
        assert graph_similar.SIMILAR_THRESHOLD <= edge["score"] <= 1.0
    assert not any(f"entry:{money.id}" in (e["source"], e["target"]) for e in similar)
    assert result["counts"]["edge_types"]["similar"] == len(similar)


def _near(store, n, project, created=date(2026, 11, 1)):
    return [
        add_entry(
            store,
            f"{CAR} зимой",
            "сел аккумулятор стартер генератор клемма заряд зима",
            project=project,
            created=created,
        )
        for _ in range(n)
    ]


def test_a_filter_finds_neighbours_inside_the_graph(short_home, start_daemon):
    """The three nearest are looked for among the documents shown, not in the whole journal."""
    mine = _near(short_home, 3, "a")
    _near(short_home, 8, "b")  # as near as mine, and many: they would fill every top three
    start_daemon()
    result = graph.build_graph(short_home, project="a")
    assert _ids(result, "entry") == {f"entry:{e.id}" for e in mine}
    assert result["similar"] == "full"
    assert len(_similar(result)) == 3  # every pair of the three
    assert len(_similar(graph.build_graph(short_home))) > 3


def test_a_cut_finds_neighbours_among_the_documents_kept(short_home, start_daemon):
    for day in range(1, 9):
        _near(short_home, 1, f"p{day}", created=date(2026, 10, day))
    start_daemon()
    result = graph.build_graph(short_home, max_nodes=6)  # three entries and three projects
    assert result["truncated"] is True and len(_ids(result, "entry")) == 3
    assert len(_similar(result)) == 3


def test_fewer_than_two_documents_do_not_wake_the_daemon(store, monkeypatch):
    calls = _fake_daemon(monkeypatch)
    empty = graph.build_graph(store)
    add_entry(store, "Единственная", "x")
    single = graph.build_graph(store)
    assert calls == []
    for result in (empty, single):
        assert (result["mode"], result["similar"], result["truncated"]) == ("plain", "off", False)
    assert len(_ids(single, "entry")) == 1


def test_the_documents_go_to_the_daemon_in_chunks(store, monkeypatch):
    entries = [add_entry(store, f"Запись {n}", "x") for n in range(30)]
    calls = _fake_daemon(monkeypatch)
    monkeypatch.setattr(graph_similar, "CHUNK_BYTES", 200)
    graph.build_graph(store)
    sent = [c[0] for c in calls if c[0]["op"] == "members"]
    assert len(sent) > 3
    assert [p["reset"] for p in sent] == [True] + [False] * (len(sent) - 1)
    assert len({p["token"] for p in sent}) == 1
    assert all(len(json.dumps(p["add"], ensure_ascii=False).encode()) <= 200 + 30 for p in sent)
    assert sorted(i for p in sent for _, i in p["add"]) == sorted(e.id for e in entries)
    pages = [c[0] for c in calls if c[0]["op"] == "neighbors_all"]
    assert {p["members"] for p in pages} == {sent[0]["token"]}


def test_a_set_the_daemon_lost_is_none(store, monkeypatch):
    add_entry(store, "Раз", "x")
    add_entry(store, "Два", "x")
    _fake_daemon(monkeypatch, [{"ok": False, "error": "unknown_members"}])
    assert graph.build_graph(store)["similar"] == "none"


def test_the_batch_agrees_with_one_by_one_neighbours(short_home, start_daemon):
    for n in range(7):
        add_entry(short_home, f"{CAR} {n % 3}", f"Текст {n % 2} сел аккумулятор")
    State(short_home).set("pm", "a", {"text": "ремонт машины"})
    start_daemon()
    root = short_home.root
    got: dict[tuple[str, str], list[float]] = {}
    offset = 0
    while offset is not None:
        reply = semantic.request(
            root, {"op": "neighbors_all", "k": 3, "threshold": 0.5, "offset": offset, "limit": 3}
        )
        assert reply["ok"] is True and reply["total"] == 8
        for kind, ident, _, _, score in reply["pairs"]:
            got.setdefault((kind, ident), []).append(score)
        offset = reply["next"]
    expected: dict[tuple[str, str], list[float]] = {}
    for kind, ident in [("journal", e.id) for e in short_home.load()[0]] + [("state", "pm/a")]:
        for item in semantic.neighbors(root, kind, ident, k=3):
            if item["score"] >= 0.5:
                expected.setdefault((kind, ident), []).append(item["score"])
    # equal vectors tie, and which of equal documents comes first may differ: scores are compared
    assert got == expected and got


@pytest.mark.parametrize(
    "extra,code",
    [
        ({"k": 0}, "bad_k"),
        ({"k": 51}, "bad_k"),
        ({"threshold": 2}, "bad_threshold"),
        ({"threshold": "x"}, "bad_threshold"),
        ({"threshold": True}, "bad_threshold"),
        ({"offset": -1}, "bad_offset"),
        ({"offset": 1.5}, "bad_offset"),
        ({"limit": 0}, "bad_limit"),
        ({"limit": 1001}, "bad_limit"),
    ],
)
def test_batch_arguments_are_checked(short_home, start_daemon, extra, code):
    start_daemon()
    reply = semantic.request(short_home.root, {"op": "neighbors_all", **extra})
    assert reply == {"ok": False, "error": code}


def test_batch_edges_of_the_index(short_home, start_daemon):
    start_daemon()  # nothing indexed
    root = short_home.root
    empty = semantic.request(root, {"op": "neighbors_all"})
    assert empty["pairs"] == [] and empty["next"] is None and empty["total"] == 0
    add_entry(short_home, CAR, "x")
    one = semantic.request(root, {"op": "neighbors_all"})
    assert one["pairs"] == [] and one["total"] == 1  # nobody to be near
    past = semantic.request(root, {"op": "neighbors_all", "offset": 50})
    assert past["pairs"] == [] and past["next"] is None


def test_without_numpy_the_batch_says_so_and_the_graph_has_no_links(
    short_home, start_daemon, monkeypatch
):
    add_entry(short_home, CAR, "x")
    add_entry(short_home, "Машина не заводился", "x")
    start_daemon()
    monkeypatch.setitem(sys.modules, "numpy", None)
    reply = semantic.request(short_home.root, {"op": "neighbors_all"})
    assert reply == {"ok": False, "error": "no_numpy"}
    result = graph.build_graph(short_home)
    assert (result["similar"], result["mode"]) == ("none", "plain")
    assert len(_ids(result, "entry")) == 2


# --- the daemon is slow, odd or gone ---------------------------------------------------


def _fake_daemon(monkeypatch, pages=None, delay=0.0, status=None):
    """A daemon stand-in. `pages` are replies to `neighbors_all`, taken in turn."""
    calls = []
    queue = list(pages or [])

    def request(root, payload, *, connect_timeout, reply_timeout):
        calls.append((payload, connect_timeout, reply_timeout))
        if payload["op"] == "status":
            return status if status is not None else {"ok": True}
        if payload["op"] == "members":
            return {"ok": True, "count": len(payload["add"])}
        time.sleep(min(delay, reply_timeout))
        return queue.pop(0) if queue else {"ok": True, "pairs": [], "next": None, "version": 1}

    monkeypatch.setattr(graph_similar.semantic, "request", request)
    return calls


def _page(rows, following=None, version=1):
    return {"ok": True, "pairs": rows, "next": following, "total": 9, "version": version}


def _row(a, b, score=0.95):
    return ["journal", a.id, "journal", b.id, score]


def test_a_slow_daemon_gives_no_links_at_all_not_some(store, monkeypatch):
    entries = [add_entry(store, f"Запись {n}", "x") for n in range(10)]
    pages = [_page([_row(entries[n], entries[n + 1])], n + 1) for n in range(9)]
    _fake_daemon(monkeypatch, pages, delay=0.15)
    monkeypatch.setattr(graph_similar, "SIMILAR_BUDGET", 0.5)
    monkeypatch.setattr(graph_similar, "PAGE", 1)
    started = time.monotonic()
    result = graph.build_graph(store)
    assert time.monotonic() - started < 2
    assert (result["similar"], result["mode"], result["truncated"]) == ("none", "plain", False)
    assert _similar(result) == []  # pages did arrive, none of them is shown
    assert len(_ids(result, "entry")) == 10


def test_all_pages_in_time_give_the_whole_set(store, monkeypatch):
    entries = [add_entry(store, f"Запись {n}", "x") for n in range(4)]
    pages = [_page([_row(entries[n], entries[n + 1])], n + 1 if n < 2 else None) for n in range(3)]
    calls = _fake_daemon(monkeypatch, pages)
    result = graph.build_graph(store)
    assert result["similar"] == "full" and len(_similar(result)) == 3
    offsets = [c[0]["offset"] for c in calls if c[0]["op"] == "neighbors_all"]
    assert offsets == [0, 1, 2]


def test_a_daemon_that_goes_away_in_the_middle(store, monkeypatch):
    entries = [add_entry(store, f"Запись {n}", "x") for n in range(3)]
    calls = _fake_daemon(monkeypatch, [_page([_row(entries[0], entries[1])], 1)])

    def request(root, payload, *, connect_timeout, reply_timeout):
        calls.append(payload)
        if payload["op"] == "status" or len(calls) == 2:
            return (
                _page([_row(entries[0], entries[1])], 1)
                if payload["op"] != "status"
                else {"ok": True}
            )
        return None

    monkeypatch.setattr(graph_similar.semantic, "request", request)
    result = graph.build_graph(store)
    assert result["similar"] == "none" and _similar(result) == []


def test_pages_of_different_versions_do_not_fit_together(store, monkeypatch):
    entries = [add_entry(store, f"Запись {n}", "x") for n in range(3)]
    pages = [_page([_row(entries[0], entries[1])], 1, version=1), _page([], None, version=2)]
    _fake_daemon(monkeypatch, pages)
    assert graph.build_graph(store)["similar"] == "none"


def test_requests_carry_the_remaining_time_as_timeouts(store, monkeypatch):
    add_entry(store, "Запись", "x")
    add_entry(store, "Другая", "x")
    calls = _fake_daemon(monkeypatch)
    monkeypatch.setattr(graph_similar, "SIMILAR_BUDGET", 0.05)
    graph.build_graph(store)
    assert calls and all(c <= 0.05 and r <= 0.05 for _, c, r in calls)


def test_status_that_is_not_ok_is_plain(store, monkeypatch):
    add_entry(store, "Запись", "x")
    add_entry(store, "Другая", "x")
    calls = _fake_daemon(monkeypatch, status={"ok": False, "error": "internal"})
    result = graph.build_graph(store)
    assert (result["mode"], result["similar"]) == ("plain", "none")
    assert [c[0]["op"] for c in calls] == ["status"]


@pytest.mark.parametrize("bad_reply", [{"ok": False, "error": "no_numpy"}, {"ok": True}, None])
def test_a_failed_page_is_none(store, monkeypatch, bad_reply):
    add_entry(store, "Запись", "x")
    add_entry(store, "Другая", "x")
    _fake_daemon(monkeypatch, [bad_reply])
    assert graph.build_graph(store)["similar"] == "none"


def test_scores_out_of_range_and_garbage_are_dropped(store, monkeypatch):
    a, b, c, d = (add_entry(store, f"Запись {n}", "x") for n in range(4))
    rows = [
        _row(a, b, 1.5),  # out of range
        _row(a, c, -1.5),
        _row(a, d, float("inf")),
        _row(b, c, "0.9"),
        _row(b, d, True),
        _row(c, d, 1.0004),  # rounding overshoot: clamped
        _row(a, a, 0.99),  # itself
        ["journal", a.id, "journal", "m-nothere", 0.99],  # not in the graph
        ["journal", a.id, "nope", b.id, 0.99],
        ["journal", [a.id], "journal", b.id, 0.99],
        ["journal", a.id, "journal"],
        7,
    ]
    _fake_daemon(monkeypatch, [_page(rows)])
    result = graph.build_graph(store)
    assert result["similar"] == "full"
    assert [(e["source"], e["target"], e["score"]) for e in _similar(result)] == [
        tuple(sorted((f"entry:{c.id}", f"entry:{d.id}"))) + (1.0,)
    ]


def test_the_pair_seen_from_both_sides_is_one_edge_with_the_best_score(store, monkeypatch):
    a, b = add_entry(store, "Раз", "x"), add_entry(store, "Два", "x")
    _fake_daemon(monkeypatch, [_page([_row(a, b, 0.91), _row(b, a, 0.93)])])
    similar = _similar(graph.build_graph(store))
    assert len(similar) == 1 and similar[0]["score"] == 0.93


# --- scale and determinism -------------------------------------------------------------


def test_two_thousand_entries_and_five_thousand_records_with_the_daemon(short_home, start_daemon):
    _bulk(short_home, 2000, 5000)
    start_daemon()
    runs = []
    for _ in range(2):
        started = time.monotonic()
        result = graph.build_graph(short_home, max_nodes=graph.MAX_NODES_LIMIT)
        runs.append((time.monotonic() - started, result))
    for took, result in runs:
        assert result["similar"] == "full" and result["mode"] == "semantic"
        assert took < graph_similar.SIMILAR_BUDGET
        assert result["counts"]["documents"] == 7000
        assert len(_similar(result)) > 1000
    assert _same(runs[0][1], runs[1][1])
    print(
        "\nSCALE",
        [(round(t, 2), len(_similar(r))) for t, r in runs],
        "docs",
        runs[0][1]["counts"]["documents"],
    )


def test_two_calls_with_a_daemon_give_the_same_json(short_home, start_daemon):
    for n in range(6):
        body = f"сел аккумулятор стартер генератор клемма заряд зима утро двор гараж {n}"
        add_entry(short_home, f"{CAR} зимой", body, created=date(2026, 10, 1 + n))
    start_daemon()
    one, two = graph.build_graph(short_home), graph.build_graph(short_home)
    assert _similar(one) and json.dumps(_similar(one)) == json.dumps(_similar(two))
    assert _same(one, two)
    assert _edges(one, "similar")
