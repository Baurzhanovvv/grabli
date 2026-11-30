"""`grabli graph`: the memory graph for an outside viewer."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from grabli import cli, graph
from grabli.graph_docs import find_refs
from grabli.state import State
from grabli.state_checks import SUFFIX, encode_key
from tests.semantic_kit import add_entry


def _build(store, **options):
    options.setdefault("similar", False)
    return graph.build_graph(store, **options)


def _ids(result, kind):
    return {n["id"] for n in result["nodes"] if n["type"] == kind}


def _edges(result, kind):
    return {(e["source"], e["target"]) for e in result["edges"] if e["type"] == kind}


def _actor(monkeypatch, name="dev-1"):
    monkeypatch.setenv("GRABLI_ACTOR", name)


@pytest.fixture
def populated(store, monkeypatch):
    _actor(monkeypatch)
    old = add_entry(store, "Старое решение", "Тело.", project="alpha", kind="decision")
    new = add_entry(
        store,
        "YTD без привязки DEMO-1",
        f"Тело. См. [[{old.id}]] и [[m-zzzzzz]] и [[{'m-aaaaaa'}]].",
        project="alpha",
        stack=["nestjs", "postgres"],
        reviewed=False,
    )
    store.save(old.model_copy(update={"superseded_by": new.id}))
    State(store).set("pm", "task.DEMO-1", {"focus": "добить DEMO-1", "n": 5})
    return old, new


def test_every_node_and_edge_type(populated, store):
    old, new = populated
    result = _build(store)
    types = {n["type"] for n in result["nodes"]}
    assert types == {"entry", "state", "project", "stack", "namespace", "actor", "ref"}
    kinds = {e["type"] for e in result["edges"]}
    assert kinds == set(graph.EDGE_TYPES) - {"similar"}
    assert len({n["id"] for n in result["nodes"]}) == len(result["nodes"])

    node = next(n for n in result["nodes"] if n["id"] == f"entry:{new.id}")
    assert node == {
        "id": f"entry:{new.id}",
        "type": "entry",
        "label": "YTD без привязки DEMO-1",
        "entry_id": new.id,
        "kind": "mistake",
        "project": "alpha",
        "stack": ["nestjs", "postgres"],
        "reviewed": False,
        "created": "2026-11-01",
        "superseded": False,
    }
    state = next(n for n in result["nodes"] if n["type"] == "state")
    assert state["id"] == "state:pm/task.DEMO-1"
    assert state["label"] == "pm/task.DEMO-1"
    assert (state["namespace"], state["key"], state["by"]) == ("pm", "task.DEMO-1", "dev-1")
    assert state["updated"].endswith("+00:00")
    assert "value" not in state

    assert _edges(result, "in_project") == {
        (f"entry:{old.id}", "project:alpha"),
        (f"entry:{new.id}", "project:alpha"),
    }
    assert _edges(result, "has_stack") == {
        (f"entry:{new.id}", "stack:nestjs"),
        (f"entry:{new.id}", "stack:postgres"),
    }
    assert _edges(result, "supersedes") == {(f"entry:{new.id}", f"entry:{old.id}")}
    assert next(n for n in result["nodes"] if n["id"] == f"entry:{old.id}")["superseded"] is True
    assert _edges(result, "links") == {(f"entry:{new.id}", f"entry:{old.id}")}
    assert _edges(result, "in_namespace") == {("state:pm/task.DEMO-1", "namespace:pm")}
    assert _edges(result, "written_by") == {("state:pm/task.DEMO-1", "actor:dev-1")}
    assert _edges(result, "mentions") == {
        (f"entry:{new.id}", "ref:DEMO-1"),
        ("state:pm/task.DEMO-1", "ref:DEMO-1"),
    }


def test_result_shape(populated, store):
    result = _build(store, now=datetime(2026, 11, 30, 12, 0, 7, tzinfo=UTC))
    assert list(result) == ["generated", "mode", "truncated", "similar", "counts", "nodes", "edges"]
    assert result["generated"] == "2026-11-30T12:00:07Z"
    assert (result["mode"], result["truncated"], result["similar"]) == ("plain", False, "off")
    counts = result["counts"]
    assert counts["nodes"] == len(result["nodes"])
    assert counts["edges"] == len(result["edges"])
    assert counts["node_types"]["entry"] == 2
    assert counts["edge_types"]["mentions"] == 2
    assert counts["documents"] == counts["documents_total"] == 3
    json.dumps(result)


# --- refs ------------------------------------------------------------------------------


def test_ref_needs_two_documents_or_a_key_that_names_it(store):
    add_entry(store, "Одна ссылка ONE-1", "Тело.")
    add_entry(store, "Две ссылки TWO-2", "Тело TWO-2 снова в том же документе.")  # one document
    add_entry(store, "Первая", "Тело THREE-3.")
    add_entry(store, "Вторая", "Тело THREE-3 тут тоже.")
    add_entry(store, "Третья", "Тело THREE-9.")  # the third entry with this prefix
    State(store).set("pm", "task.KEYED-9", {"text": "одинокий"})  # the key names it
    State(store).set("pm", "task.ONE-1", {"x": 1})  # the key is the second mention
    State(store).set("pm", "lonely", {"n": 7, "text": "ALONE-4"})
    assert _ids(_build(store), "ref") == {"ref:ONE-1", "ref:THREE-3", "ref:KEYED-9"}


def test_a_prefix_is_a_tracker_only_if_a_state_key_or_three_entries_use_it(store):
    for n in (4, 5):  # two entries: not enough
        add_entry(store, f"Про GPT-{n}", f"Модель GPT-{n} {n}")
    add_entry(store, "Про GPT-4 ещё", "GPT-4 и GPT-5")
    for n in (1, 2, 3):  # three entries
        add_entry(store, f"Ковид {n}", "COVID-19 здесь COVID-19")
    for n in (7, 8):  # two entries and a state key with the prefix
        add_entry(store, f"Про PEP {n}", "PEP-8 снова")
    State(store).set("pm", "task.PEP-1", {"a": 1})
    for n in (1, 2):  # two entries, no key
        add_entry(store, f"Про RAND {n}", "RAND-5 тут RAND-5")
    refs = _ids(_build(store), "ref")
    assert "ref:COVID-19" in refs  # three entries mention the prefix COVID
    assert "ref:PEP-8" in refs  # a state key has the prefix PEP
    assert "ref:PEP-1" in refs
    assert "ref:GPT-4" in refs  # GPT: three entries mention it (4, 5, 4+5)
    assert "ref:RAND-5" not in refs  # two entries, no key: not a tracker


def test_the_prefix_rule_looks_at_distinct_entries_not_mentions(store):
    add_entry(store, "Один", "GPT-4 GPT-5 GPT-6 GPT-7 GPT-4 GPT-5")  # one entry, many mentions
    add_entry(store, "Два", "GPT-4 GPT-5")
    assert _ids(_build(store), "ref") == set()


def test_task_keys_in_state_values_are_never_read(store):
    State(store).set("pm", "a", {"text": "pin SBERCARD-4276 MARKERVALUE", "DEMO-1": "x"})
    State(store).set("pm", "b", {"text": "pin SBERCARD-4276", "list": ["DEMO-1"]})
    add_entry(store, "Про SBERCARD-4276", "Тело DEMO-1.")
    result = _build(store)
    assert _ids(result, "ref") == set()
    assert "MARKERVALUE" not in json.dumps(result)


def test_ref_node_carries_only_the_key(store):
    add_entry(store, "Первая", "DEMO-12 MARKERVALUE")
    add_entry(store, "Вторая", "DEMO-12 other")
    add_entry(store, "Третья", "DEMO-13")
    node = next(n for n in _build(store)["nodes"] if n["type"] == "ref")
    assert node == {"id": "ref:DEMO-12", "type": "ref", "label": "DEMO-12"}


@pytest.mark.parametrize(
    "text,found",
    [
        ("DEMO-12", True),
        ("(DEMO-12)", True),
        ("task.DEMO-12:", True),
        ("x-AB-1", False),  # preceded by a hyphen
        ("aDEMO-1", False),
        ("DEMO-1a", False),
        ("DEMO-1234567", False),  # more than 6 digits
        ("DEMO-123456", True),
        ("D-1", False),  # one letter
        ("ABCDEFGHIJK-1", False),  # eleven characters
        ("UTF-8", False),
        ("SHA-256", False),
        ("ISO-8601", False),
        ("RFC-7231", False),
        ("CVE-2026", False),
        ("TLS-13", False),
        ("MD-5", False),
        ("HTTP-2", False),
        ("XEN-5", True),
    ],
)
def test_task_key_boundaries_and_stop_list(text, found):
    assert bool(find_refs(text)) is found


def test_link_to_a_missing_entry_gives_no_edge_and_self_link_none(store):
    entry = add_entry(store, "Ссылки", "[[m-zzzzzz]] и [[d-yyyyyy]]")
    own = add_entry(store, "Сам на себя", "x")
    store.save(own.model_copy(update={"body": f"[[{own.id}]]"}))
    result = _build(store)
    assert _edges(result, "links") == set()
    assert entry.id in {n["entry_id"] for n in result["nodes"] if n["type"] == "entry"}


def test_supersedes_to_a_missing_entry_keeps_the_flag_only(store):
    entry = add_entry(store, "Заменена", "x")
    store.save(entry.model_copy(update={"superseded_by": "m-zzzzzz"}))
    result = _build(store)
    assert _edges(result, "supersedes") == set()
    assert next(n for n in result["nodes"] if n["type"] == "entry")["superseded"] is True


# --- expired and broken ----------------------------------------------------------------


def test_expired_and_broken_records_are_not_shown(store):
    State(store).set("pm", "live", {"a": 1})
    State(store).set("pm", "old", {"a": 1})
    path = store.root / "state" / "pm" / f"{encode_key('old')}{SUFFIX}"
    record = json.loads(path.read_text())
    record["expires"] = "2020-01-01T00:00:00Z"
    path.write_text(json.dumps(record))
    (store.root / "state" / "pm" / "broken.json").write_text("{not json")
    (store.root / "entries" / "m-broken.md").write_text("no frontmatter")
    add_entry(store, "Живая", "x")
    result = _build(store)
    assert _ids(result, "state") == {"state:pm/live"}
    assert len(_ids(result, "entry")) == 1
    assert result["counts"]["skipped"] == 2
    assert "broken" not in json.dumps(result)


# --- filters ---------------------------------------------------------------------------


def _world(store):
    a = add_entry(store, "Альфа", "Тело DEMO-1.", project="alpha", stack=["x"])
    b = add_entry(store, "Бета", "Тело.", project="beta", stack=["y"])
    c = add_entry(store, "Гамма про альфу", "Тело DEMO-1 тоже.", project="gamma")
    d = add_entry(store, "Дельта", f"Ссылка [[{b.id}]].", project="delta")
    State(store).set("pm", "task.DEMO-1", {"t": "DEMO-1"})
    State(store).set("dev", "other", {"t": "nothing"})
    return a, b, c, d


def test_project_filter_takes_the_project_and_its_surroundings(store):
    a, b, c, d = _world(store)
    result = _build(store, project="alpha")
    # alpha, plus the two documents that share DEMO-1 with it; beta and delta are far away
    assert _ids(result, "entry") == {f"entry:{a.id}", f"entry:{c.id}"}
    assert _ids(result, "state") == {"state:pm/task.DEMO-1"}
    assert _ids(result, "project") == {"project:alpha", "project:gamma"}
    assert result["counts"]["documents"] == 3
    result = _build(store, project="beta")
    assert _ids(result, "entry") == {f"entry:{b.id}", f"entry:{d.id}"}  # delta links to beta
    assert _ids(result, "state") == set()


def test_namespace_filter(store):
    a, _, c, _ = _world(store)
    result = _build(store, namespace="pm")
    assert _ids(result, "state") == {"state:pm/task.DEMO-1"}
    assert _ids(result, "entry") == {f"entry:{a.id}", f"entry:{c.id}"}
    assert _ids(result, "namespace") == {"namespace:pm"}
    assert _ids(_build(store, namespace="dev"), "entry") == set()


def test_filter_matching_nothing_is_an_empty_graph(store):
    _world(store)
    result = _build(store, project="nope")
    assert result["nodes"] == [] and result["edges"] == []
    with pytest.raises(Exception, match="namespace"):
        _build(store, namespace="Bad Name")


# --- max nodes -------------------------------------------------------------------------


def test_max_nodes_keeps_the_freshest(store):
    for day in range(1, 21):
        add_entry(store, f"Запись {day}", "x", project=f"p{day}", created=date(2026, 10, day))
    result = _build(store, max_nodes=10)
    assert result["truncated"] is True
    assert len(result["nodes"]) <= 10
    kept = sorted(n["created"] for n in result["nodes"] if n["type"] == "entry")
    assert kept == [f"2026-10-{day:02d}" for day in range(16, 21)]  # 5 entries + 5 projects
    assert result["counts"]["documents"] == 5
    assert result["counts"]["documents_total"] == 20
    assert all(e["source"] in {n["id"] for n in result["nodes"]} for e in result["edges"])
    assert len(_build(store, max_nodes=1)["nodes"]) == 0
    assert _build(store, max_nodes=40)["truncated"] is False


def test_max_nodes_is_validated(store):
    for bad in (0, -1, graph.MAX_NODES_LIMIT + 1):
        with pytest.raises(ValueError):
            _build(store, max_nodes=bad)
    assert _build(store, max_nodes=graph.MAX_NODES_LIMIT)["truncated"] is False
    with pytest.raises(SystemExit):
        cli.main(["graph", "--max-nodes", "10001"])
    with pytest.raises(SystemExit):
        cli.main(["graph", "--max-nodes", "x"])


# --- determinism, safety, speed --------------------------------------------------------


def _same(first, second):
    first, second = dict(first), dict(second)
    first.pop("generated"), second.pop("generated")
    return json.dumps(first) == json.dumps(second)


def test_two_calls_give_the_same_json(populated, store, monkeypatch):
    _world(store)
    one = graph.build_graph(store, now=datetime(2026, 1, 1, tzinfo=UTC))
    two = graph.build_graph(store, now=datetime(2026, 2, 2, tzinfo=UTC))
    assert one["generated"] != two["generated"] and _same(one, two)
    assert _same(_build(store, max_nodes=7), _build(store, max_nodes=7))


def test_two_calls_with_a_daemon_give_the_same_json(short_home, start_daemon):
    for n in range(4):
        add_entry(short_home, f"Автомобиль не заводился {n}", "Сел аккумулятор.")
    start_daemon()
    assert _same(graph.build_graph(short_home), graph.build_graph(short_home))


def test_no_values_bodies_or_paths_in_the_output(store, monkeypatch):
    _actor(monkeypatch)
    marker = "ПРИМЕТНАЯСТРОКА"
    add_entry(
        store,
        "Заголовок",
        f"Тело {marker} DEMO-1",
        paths=["**/ПРИМЕТНЫЙПУТЬ/**"],
        source={"repo": "/abs/РЕПО", "commit": "abc123", "found_by": "кто-то"},
    )
    State(store).set(
        "pm", "task.DEMO-1", {"text": f"{marker} DEMO-1", "nested": {"s": [marker]}, "n": 123456}
    )
    State(store).set("pm", "task.K2", {"text": "DEMO-1"})
    result = _build(store)
    text = json.dumps(result, ensure_ascii=False)
    for forbidden in (marker, "ПРИМЕТНЫЙПУТЬ", "РЕПО", "abc123", "123456", str(store.root), "/tmp"):
        assert forbidden not in text
    assert "Тело" not in text
    assert "ref:DEMO-1" in text


def test_labels_are_cut_to_200_characters(store):
    long_key = "k" * 200
    State(store).set("n" * 64, long_key, {"a": 1})
    add_entry(store, "T" * 200, "x", project="p" * 500, stack=["s" * 300])
    result = _build(store)
    assert all(len(n["label"]) <= 200 for n in result["nodes"])
    assert any(n["label"].endswith("…") for n in result["nodes"])
    state = next(n for n in result["nodes"] if n["type"] == "state")
    assert state["key"] == long_key  # a field, not a label, stays whole


# --- the command -----------------------------------------------------------------------


def test_command_prints_json(populated, store, capsys):
    assert cli.main(["graph", "--no-similar", "--max-nodes", "50"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "plain" and result["counts"]["documents"] == 3


def test_command_filters_and_errors(store, capsys):
    _world(store)
    assert cli.main(["graph", "--no-similar", "--namespace", "dev"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert _ids(result, "state") == {"state:dev/other"}
    assert cli.main(["graph", "--namespace", "Bad Name"]) == 1
    assert "namespace" in capsys.readouterr().err
