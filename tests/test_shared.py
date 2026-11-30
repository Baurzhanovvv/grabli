"""Shared mode (`GRABLI_SHARED=1`): one store for several accounts of one group.

There is one account in these tests, so what they prove is the modes of what grabli makes, the
refusal of a bad root, and the reading of hostile files. What needs two accounts is listed in
the delivery report, not faked here.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import stat
import tempfile
import threading
import time
from pathlib import Path

import pytest

from grabli import cli, graph, semantic, shared
from grabli.index import Index
from grabli.semantic_server import Daemon
from grabli.server import do_propose, do_retract, do_search
from grabli.state import State
from grabli.state_search import do_state_search
from grabli.state_tools import do_state_delete, do_state_read, do_state_write
from grabli.store import Store
from tests.semantic_kit import FakeEmbedder, add_entry

_LOGS = {"log.jsonl", "activity.jsonl", ".log.jsonl", ".lock", "semantic.lock", "semantic.state"}


def _expected(root, path) -> int:
    """The mode the SPEC gives this path: records 0640, shared logs and locks 0660."""
    if os.path.isdir(path):
        return 0o3770 if os.path.basename(path) == "run" else 0o2770
    if os.path.basename(path) in _LOGS or os.path.basename(path) == "semantic.sock":
        return 0o660
    return 0o640


def _bad_modes(root) -> list[str]:
    """Every file and directory whose mode is not the one the SPEC gives it."""
    bad = []
    for directory, names, files in os.walk(root):
        for name in [".", *files, *names]:
            path = os.path.normpath(os.path.join(directory, name))
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                continue
            want = _expected(root, path)
            got = stat.S_IMODE(info.st_mode)
            if got != want:
                bad.append(f"{os.path.relpath(path, root)}: {oct(got)} != {oct(want)}")
    return sorted(set(bad))


def _names(root) -> set[str]:
    return {os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs}


# --- the root ------------------------------------------------------------------


def test_only_the_exact_value_one_turns_shared_mode_on(monkeypatch):
    for value in (None, "", "0", "true", "yes", "11", " 1"):
        if value is None:
            monkeypatch.delenv("GRABLI_SHARED", raising=False)
        else:
            monkeypatch.setenv("GRABLI_SHARED", value)
        assert shared.enabled() is False
    monkeypatch.setenv("GRABLI_SHARED", "1")
    assert shared.enabled() is True


def test_a_missing_root_is_refused_and_not_created(tmp_path, monkeypatch):
    root = tmp_path / "nope"
    monkeypatch.setenv("GRABLI_HOME", str(root))
    monkeypatch.setenv("GRABLI_SHARED", "1")
    with pytest.raises(shared.SharedError, match="не существует"):
        shared.check_root(root)
    with pytest.raises(shared.SharedError):
        Store(root).log("x")
    with pytest.raises(shared.SharedError):
        State(Store(root)).set("pm", "k", {"a": 1})
    assert not root.exists()
    assert cli.main(["state", "namespaces"]) == 1
    assert not root.exists()


def test_a_root_that_is_not_a_directory_or_is_a_link_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("GRABLI_SHARED", "1")
    afile = tmp_path / "file"
    afile.write_text("x")
    with pytest.raises(shared.SharedError, match="не каталог"):
        shared.check_root(afile)
    real = tmp_path / "real"
    real.mkdir()
    os.chmod(real, 0o2770)
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setenv("GRABLI_HOME", str(link))
    with pytest.raises(shared.SharedError, match="ссылка"):
        shared.check_root(link)
    with pytest.raises(shared.SharedError):
        Store(link)._ensure()


@pytest.mark.parametrize("bits", [0o700, 0o750, 0o770 & ~0o020, 0o707])
def test_a_root_without_group_rwx_is_refused(tmp_path, monkeypatch, bits):
    monkeypatch.setenv("GRABLI_SHARED", "1")
    root = tmp_path / "r"
    root.mkdir()
    os.chmod(root, bits)
    monkeypatch.setenv("GRABLI_HOME", str(root))
    with pytest.raises(shared.SharedError, match="групп"):
        shared.check_root(root)
    with pytest.raises(shared.SharedError):
        Store(root).log("x")
    assert os.listdir(root) == []


def test_the_plain_mode_does_not_look_at_the_root(tmp_path, monkeypatch):
    monkeypatch.delenv("GRABLI_SHARED", raising=False)
    root = tmp_path / "plain"  # does not exist, and plain mode creates it, as it always did
    monkeypatch.setenv("GRABLI_HOME", str(root))
    shared.check_root(root)
    Store(root).log("x")
    assert (root / "log.jsonl").is_file()


def test_enter_sets_the_umask_and_checks(tmp_path, monkeypatch):
    root = tmp_path / "r"
    root.mkdir()
    os.chmod(root, 0o2770)
    monkeypatch.setenv("GRABLI_SHARED", "1")
    previous = os.umask(0o022)
    try:
        shared.enter(root)
        assert os.umask(0o022) == 0o007
        os.umask(0o022)
        with pytest.raises(shared.SharedError):
            shared.enter(tmp_path / "gone")
    finally:
        os.umask(previous)


def test_a_failing_hook_still_exits_zero_in_shared_mode(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GRABLI_HOME", str(tmp_path / "gone"))
    monkeypatch.setenv("GRABLI_SHARED", "1")
    assert cli.main(["hook", "stop"]) == 0
    assert "не существует" in capsys.readouterr().err


# --- modes of everything grabli makes ------------------------------------------


def _scenario(store) -> None:
    """Every kind of write: journal, queue, state, trash, logs, indexes, graph, mode file."""
    first = do_propose(store, "mistake", "Отчёт без периода", "Период передавать явно.")
    assert first["status"] == "saved", first
    do_propose(store, "decision", "Дедлайн отчётов", "Считаем по календарю.", project="p1")
    drop = do_propose(store, "mistake", "Лишнее", "Неверное наблюдение.")
    assert do_retract(store, drop["id"], "ошибся")["status"] == "retracted"
    assert do_search(store, "период")["found"] is True
    assert do_state_write(store, "pm", "task.XEN-1", {"focus": "отчёт"})["status"] == "saved"
    assert do_state_write(store, "pm", "task.XEN-2", {"focus": "дедлайн"}, 60)["status"] == "saved"
    do_state_write(store, "pm", "task.XEN-1", {"focus": "отчёт v2"})
    assert do_state_delete(store, "pm", "task.XEN-2")["status"] == "deleted"
    do_state_write(store, "ops", "k", {"a": 1})
    assert do_state_search(store, "отчёт")["found"] is True
    store.set_mode("auto")
    store.activity("session_start", store.root, session_id="s1")
    store.log("x")
    assert graph.build_graph(store, similar=False)["counts"]["nodes"] > 0
    with Index(store):
        pass


def test_every_file_and_directory_has_group_modes(shared_store):
    _scenario(shared_store)
    names = _names(shared_store.root)
    # The scenario really reached every place that writes.
    assert {
        "log.jsonl",
        "activity.jsonl",
        "mode",
        ".gitignore",
        os.path.join("state", ".log.jsonl"),
        os.path.join("state", "pm", ".lock"),
        os.path.join("state", "pm", "task.XEN-1.json"),
    } <= names
    assert any(n.startswith(os.path.join("entries", "m-")) for n in names)
    assert any(n.startswith(os.path.join("retracted", "m-")) for n in names)
    assert any(n.startswith(os.path.join("state", ".trash", "pm")) for n in names)
    assert _bad_modes(shared_store.root) == []
    # Derived data is not in the shared root at all (SPEC 5.2): no cache, no sqlite.
    assert not (shared_store.root / "cache").exists()
    assert not [n for n in names if ".sqlite" in n]
    assert (shared_store.cache_dir / "index.sqlite").is_file()


def test_a_record_replaced_in_place_keeps_group_modes(shared_store):
    """`mkstemp` makes 0600 and `os.replace` brings that file in: it must be fixed first."""
    State(shared_store).set("pm", "k", {"a": 1})
    for _ in range(3):
        State(shared_store).set("pm", "k", {"a": 2})
    do_propose(shared_store, "mistake", "Одна запись", "Текст записи.")
    (entry,) = shared_store.load()[0]
    shared_store.save(entry.model_copy(update={"reviewed": True}))
    assert _bad_modes(shared_store.root) == []
    # No temporary file is left behind.
    assert not [n for n in _names(shared_store.root) if n.endswith(".tmp")]


def test_files_of_older_modes_are_brought_to_group_modes_on_the_next_write(shared_store):
    shared_store.log("first")
    os.chmod(shared_store.log_path, 0o600)
    shared_store.log("second")
    assert stat.S_IMODE(os.stat(shared_store.log_path).st_mode) == 0o660


def _own_daemon(tmp_path, monkeypatch, shared_mode):
    """A daemon thread on a short home, started after the environment is set, as in life."""
    home = Path(tempfile.mkdtemp(prefix="gr")).resolve()
    os.chmod(home, 0o2770 if shared_mode else 0o700)
    monkeypatch.setenv("GRABLI_HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    if shared_mode:
        monkeypatch.setenv("GRABLI_SHARED", "1")
        monkeypatch.setenv("GRABLI_DAEMON_USER", pwd.getpwuid(os.geteuid()).pw_name)
    else:
        monkeypatch.delenv("GRABLI_SHARED", raising=False)
    store = Store(home)
    add_entry(store, "Отчёт без периода", "Период передавать явно.")
    State(store).set("pm", "task.XEN-1", {"focus": "отчёт"})
    daemon = Daemon(store, FakeEmbedder)
    thread = threading.Thread(target=daemon.serve_forever, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not daemon.ready.is_set() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert daemon.ready.is_set()
    return store, daemon, thread


def test_the_daemon_makes_a_sticky_run_directory_and_group_files(tmp_path, monkeypatch):
    previous = os.umask(0o007)
    store, daemon, thread = _own_daemon(tmp_path, monkeypatch, True)
    try:
        assert semantic.search(store.root, "отчёт", scope="all"), "same account must reach it"
        run = store.root / "run"
        assert stat.S_IMODE(os.lstat(run).st_mode) == 0o3770
        for name in ("semantic.sock", "semantic.lock", "semantic.state"):
            assert stat.S_IMODE(os.lstat(run / name).st_mode) == 0o660
        assert (store.cache_dir / "semantic.sqlite").is_file()
        assert not (store.root / "cache").exists()
        assert _bad_modes(store.root) == []
    finally:
        daemon.stop()
        thread.join(5)
        os.umask(previous)
        shutil.rmtree(store.root, ignore_errors=True)


def test_the_plain_daemon_keeps_its_private_modes(short_home, start_daemon, monkeypatch):
    monkeypatch.delenv("GRABLI_SHARED", raising=False)
    start_daemon()
    run = short_home.root / "run"
    assert stat.S_IMODE(os.lstat(run).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(run / "semantic.sock").st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(run / "semantic.lock").st_mode) == 0o600
    assert (short_home.root / "cache" / "semantic.sqlite").is_file()


def test_a_lock_file_this_account_may_only_read_still_serializes(shared_store):
    State(shared_store).set("pm", "k", {"a": 1})
    lock = shared_store.root / "state" / "pm" / ".lock"
    os.chmod(lock, 0o440)
    if os.access(lock, os.W_OK):
        pytest.skip("root can write anything")
    with shared.exclusive_lock(lock):
        pass
    State(shared_store).set("pm", "k", {"a": 2})  # a writer is not turned away by the mode


def test_the_directory_of_the_state_is_not_created_outside_the_root(tmp_path, monkeypatch):
    root = tmp_path / "r"
    root.mkdir()
    os.chmod(root, 0o2770)
    monkeypatch.setenv("GRABLI_SHARED", "1")
    monkeypatch.setenv("GRABLI_HOME", str(root))
    with pytest.raises(shared.UnsafeFile):
        shared.ensure_dir(tmp_path / "other" / "x")
    assert not (tmp_path / "other").exists()


# --- writer --------------------------------------------------------------------


def test_the_writer_is_the_unix_owner_of_the_file(shared_store):
    me = pwd.getpwuid(os.getuid()).pw_name
    do_state_write(shared_store, "pm", "task.XEN-1", {"focus": "x"})
    one = do_state_read(shared_store, "pm", "task.XEN-1")
    assert one["record"]["writer"] == me and one["record"]["by"] == "dev-1"
    listed = do_state_read(shared_store, "pm")
    assert [(k["key"], k["writer"]) for k in listed["keys"]] == [("task.XEN-1", me)]


def test_the_writer_follows_the_file_not_the_claimed_actor(shared_store, monkeypatch):
    do_state_write(shared_store, "pm", "k", {"a": 1})
    monkeypatch.setenv("GRABLI_ACTOR", "someone-else")
    record = State(shared_store).get("pm", "k")
    assert record.by == "dev-1"  # `by` is whatever the writer claimed
    monkeypatch.setattr(
        "grabli.shared_fs.pwd.getpwuid", lambda uid: (_ for _ in ()).throw(KeyError(uid))
    )
    assert do_state_read(shared_store, "pm", "k")["record"]["writer"] == str(os.getuid())


def test_the_writer_is_in_graph_nodes_of_both_kinds(shared_store):
    me = pwd.getpwuid(os.getuid()).pw_name
    add_entry(shared_store, "Отчёт без периода", "Период передавать явно.")
    State(shared_store).set("pm", "task.XEN-1", {"focus": "x"})
    nodes = graph.build_graph(shared_store, similar=False)["nodes"]
    typed = {n["type"]: n for n in nodes if n["type"] in ("entry", "state")}
    assert typed["entry"]["writer"] == me and typed["state"]["writer"] == me


def test_a_forged_writer_in_a_file_is_not_believed(shared_store):
    State(shared_store).set("pm", "k", {"a": 1})
    path = shared_store.root / "state" / "pm" / "k.json"
    text = path.read_text(encoding="utf-8").replace('"by"', '"writer": "root", "by"', 1)
    path.write_text(text, encoding="utf-8")
    result = do_state_read(shared_store, "pm", "k")
    assert result["found"] is False and "повреждён" in result["error"]  # extra field: refused


def test_the_plain_mode_has_no_writer(store, monkeypatch):
    monkeypatch.delenv("GRABLI_SHARED", raising=False)
    add_entry(store, "Отчёт без периода", "Период передавать явно.")
    State(store).set("pm", "k", {"a": 1})
    assert "writer" not in do_state_read(store, "pm", "k")["record"]
    assert all("writer" not in row for row in do_state_read(store, "pm")["keys"])
    assert all("writer" not in node for node in graph.build_graph(store, similar=False)["nodes"])


def test_the_state_cli_shows_the_writer_in_shared_mode_only(shared_store, capsys, monkeypatch):
    me = pwd.getpwuid(os.getuid()).pw_name
    State(shared_store).set("pm", "k", {"a": 1})
    assert cli.main(["state", "get", "pm", "k"]) == 0
    assert json.loads(capsys.readouterr().out)["writer"] == me
    assert cli.main(["state", "list", "pm"]) == 0
    assert capsys.readouterr().out.split()[-1] == me
    monkeypatch.delenv("GRABLI_SHARED")
    assert cli.main(["state", "get", "pm", "k"]) == 0
    assert "writer" not in json.loads(capsys.readouterr().out)
    assert cli.main(["state", "list", "pm"]) == 0
    assert me not in capsys.readouterr().out
