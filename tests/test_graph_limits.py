"""`grabli graph`: heavy documents, caps, filters with a cut, unsafe text, small things."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta

import pytest

from grabli import graph, graph_docs
from grabli.models import Entry
from grabli.state import State, StateRecord
from grabli.state_checks import SUFFIX, encode_key
from tests.semantic_kit import add_entry
from tests.test_graph import _actor, _build, _edges, _ids

# --- heavy documents, caps, filters with a cut -------------------------------------------


def test_a_heavy_fresh_document_does_not_empty_the_graph(store):
    for day in range(1, 30):
        add_entry(store, f"Запись {day}", "x", created=date(2026, 10, day))
    heavy = [f"tag{n}" for n in range(2100)]
    add_entry(store, "Свежая и тяжёлая", "x", stack=heavy, created=date(2026, 11, 20))
    result = _build(store, max_nodes=30)
    assert len(result["nodes"]) <= 30
    assert result["truncated"] is False or len(_ids(result, "entry")) >= 10
    assert len(_ids(result, "entry")) >= 10  # the old ones fill what the heavy one leaves
    heavy_node = next(n for n in result["nodes"] if n["label"] == "Свежая и тяжёлая")
    assert len(heavy_node["stack"]) == graph_docs.MAX_STACK
    assert len(_ids(result, "stack")) == graph_docs.MAX_STACK
    assert result["counts"]["dropped"] == 2100 - graph_docs.MAX_STACK


def test_a_document_that_does_not_fit_is_skipped_not_the_end(store):
    add_entry(
        store, "Свежая, со стеком", "x", stack=["a", "b", "c", "d"], created=date(2026, 11, 3)
    )
    add_entry(store, "Средняя", "x", created=date(2026, 11, 2))
    add_entry(store, "Старая", "x", created=date(2026, 11, 1))
    result = _build(store, max_nodes=3)
    assert {n["label"] for n in result["nodes"] if n["type"] == "entry"} == {"Средняя", "Старая"}
    assert result["truncated"] is True


def test_task_keys_of_one_document_are_capped(store):
    keys = " ".join(f"KEY-{n}" for n in range(1, 101))
    add_entry(store, "Много ключей", keys)
    add_entry(store, "Второй", keys)
    add_entry(store, "Третий", "KEY-1")
    result = _build(store)
    assert len(_ids(result, "ref")) == graph_docs.MAX_REFS
    assert result["counts"]["dropped"] == 2 * (100 - graph_docs.MAX_REFS)


def test_the_fit_agrees_with_the_assembly(store):
    for n in range(40):
        add_entry(
            store,
            f"Запись {n} KEY-{n % 7}",
            f"KEY-{n % 5}",
            project=f"p{n % 6}",
            stack=[f"s{n % 4}", f"t{n % 3}"],
            created=date(2026, 10, 1 + n % 28),
        )
    State(store).set("pm", "task.KEY-3", {"a": 1})
    for limit in range(1, 60, 3):
        assert len(_build(store, max_nodes=limit)["nodes"]) <= limit


def test_filter_documents_come_before_their_surroundings(store):
    alpha = [
        add_entry(store, f"Альфа {n}", "x", project="alpha", created=date(2026, 9, 1 + n))
        for n in range(3)
    ]
    for n in range(10):  # fresher, and linked to alpha through a shared key
        add_entry(store, f"Сосед {n}", "SHARED-1", project=f"o{n}", created=date(2026, 11, 1 + n))
    add_entry(store, "Якорь", "SHARED-1", project="alpha", created=date(2026, 9, 20))
    result = _build(store, project="alpha", max_nodes=10)
    labels = {n["label"] for n in result["nodes"] if n["type"] == "entry"}
    assert {f"Альфа {n}" for n in range(3)} <= labels and "Якорь" in labels
    assert len(result["nodes"]) <= 10
    assert len(alpha) == 3


# --- unsafe characters -----------------------------------------------------------------


def test_control_and_bidi_characters_are_replaced(store):
    evil = "a\x00b\u202ec\u200bd\ue000e\x1bf"
    add_entry(store, "Заголовок " + evil, "x", project="пр" + evil, stack=["т" + evil])
    State(store).set("pm", "ok", {"a": 1})
    path = store.root / "state" / "pm" / "ok.json"
    record = json.loads(path.read_text())
    record["key"] = "ok"
    path.write_text(json.dumps(record))
    result = _build(store)
    text = json.dumps(result, ensure_ascii=False)
    for char in ("\x00", "\u202e", "\u200b", "\ue000", "\x1b"):
        assert char not in text
    assert "\ufffd" in text
    assert len({n["id"] for n in result["nodes"]}) == len(result["nodes"])


def test_state_key_with_control_characters_from_disk(store):
    State(store).set("pm", "plain", {"a": 1})
    path = store.root / "state" / "pm" / "plain.json"
    record = json.loads(path.read_text())
    record["key"] = "x\u202ey"
    (store.root / "state" / "pm" / f"{encode_key(record['key'])}{SUFFIX}").write_text(
        json.dumps(record)
    )
    path.unlink()
    result = _build(store)
    node = next(n for n in result["nodes"] if n["type"] == "state")
    assert "\u202e" not in json.dumps(result, ensure_ascii=False)
    assert node["id"].startswith("state:pm/x\ufffdy~")


def test_long_and_cleaned_names_get_distinct_ids(store):
    long_a, long_b = "n" * 300 + "a", "n" * 300 + "b"
    add_entry(store, "Раз", "x", project=long_a)
    add_entry(store, "Два", "x", project=long_b)
    add_entry(store, "Три", "x", project="p\x00q")
    add_entry(store, "Четыре", "x", project="p\x01q")
    add_entry(store, "Пять", "x", project="pq")
    result = _build(store)
    ids = [n["id"] for n in result["nodes"] if n["type"] == "project"]
    assert len(ids) == 5 == len(set(ids))
    assert all(len(i) <= len("project:") + graph_docs.NAME_ID_MAX for i in ids)
    assert "project:pq" in ids


# --- small things ----------------------------------------------------------------------


def test_an_entry_that_supersedes_itself_has_no_loop(store):
    entry = add_entry(store, "Сама себя", "x")
    store.save(entry.model_copy(update={"superseded_by": entry.id}))
    assert _edges(_build(store), "supersedes") == set()


@pytest.mark.parametrize("bad", [2.5, 3.0, "10", None, True])
def test_max_nodes_must_be_an_integer(store, bad):
    with pytest.raises(ValueError):
        _build(store, max_nodes=bad)


def _run_cli(home, seed):
    code = "from grabli.cli import main; raise SystemExit(main(['graph', '--no-similar']))"
    env = {**os.environ, "GRABLI_HOME": str(home), "PYTHONHASHSEED": str(seed)}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, check=True)
    result = json.loads(out.stdout)
    result.pop("generated")
    return out.stdout, result


def test_output_is_the_same_under_different_hash_seeds(store, monkeypatch):
    _actor(monkeypatch)
    for n in range(30):
        add_entry(
            store,
            f"Запись {n} KEY-{n % 9}",
            f"KEY-{n % 4} [[m-aaaaaa]]",
            project=f"p{n % 5}",
            stack=[f"s{n % 7}", f"t{n % 3}", f"u{n % 2}"],
            created=date(2026, 10, 1 + n % 5),
        )
    for n in range(20):
        State(store).set(f"ns{n % 3}", f"task.KEY-{n % 9}.{n}", {"a": n})
    runs = [_run_cli(store.root, seed) for seed in (1, 2, 12345)]
    assert runs[0][1] == runs[1][1] == runs[2][1]
    assert runs[0][1]["edges"] and runs[0][1]["nodes"]


def _bulk(store, entries: int, records: int) -> None:
    for n in range(entries):
        store.save(
            Entry(
                id=store.new_id("mistake"),
                kind="mistake",
                title=f"Ошибка {n} DEMO-{n % 300}",
                project=f"p{n % 20}",
                stack=["python", "nestjs"],
                created=date(2026, 11, 1) + timedelta(days=n % 28),
                last_verified=date(2026, 11, 1),
                body="Тело\n" * 20 + f"[[m-aaaaaa]] DEMO-{n % 300}",
            )
        )
    now = datetime.now(UTC).replace(microsecond=0)
    for n in range(records):
        namespace = f"ns{n % 10}"
        record = StateRecord(
            namespace=namespace,
            key=f"key.{n}",
            value={"focus": f"XEN-{n % 700}", "text": "x" * 50},
            created=now,
            updated=now - timedelta(seconds=n),
            by="dev-1",
        )
        directory = store.root / "state" / namespace
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{encode_key(record.key)}{SUFFIX}").write_text(record.model_dump_json())


def test_two_thousand_entries_and_five_thousand_records_in_three_seconds(store):
    _bulk(store, 2000, 5000)
    for limit in (graph.DEFAULT_MAX_NODES, graph.MAX_NODES_LIMIT):
        started = time.monotonic()
        result = _build(store, max_nodes=limit)
        assert time.monotonic() - started < 3.0
        assert len(result["nodes"]) <= limit
    assert result["truncated"] is False
    assert result["counts"]["documents"] == 7000


def test_the_model_is_not_loaded():
    code = (
        "import sys, grabli.graph, grabli.graph_cli, grabli.cli;"
        "bad = [m for m in ('fastembed', 'numpy', 'onnxruntime') if m in sys.modules];"
        "sys.exit(1 if bad else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
