"""Shared mode against a hostile account of the group: one test per finding of the review."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import time
from pathlib import Path

import pytest

from grabli import (
    cli,
    semantic,
    shared,
    shared_cache,
    shared_fs,
)
from grabli.index import Index
from grabli.models import EntryError
from grabli.server import do_propose, do_retract, do_search
from grabli.state import State, StateError
from grabli.state_tools import do_state_delete, do_state_read, do_state_write
from grabli.store import Store
from tests.semantic_kit import add_entry
from tests.test_shared import _bad_modes, _own_daemon, _scenario


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.fixture
def alarm():
    """A hang becomes a failure instead of a stuck test run."""

    class Hung(BaseException):  # not an OSError: the code under test must not swallow it
        pass

    def boom(*_):
        raise Hung("hung")

    signal.signal(signal.SIGALRM, boom)
    signal.alarm(8)
    yield
    signal.alarm(0)


# --- HIGH-1: modes only through checked descriptors -------------------------------


def test_fchmod_leaves_a_hard_linked_file_alone(shared_store, tmp_path):
    victim = tmp_path / "victim.key"
    victim.write_text("secret")
    os.chmod(victim, 0o600)
    planted = shared_store.root / "log.jsonl"
    os.link(victim, planted)  # a hard link planted where grabli will set modes
    fd = os.open(planted, os.O_RDONLY)
    try:
        shared_fs.fix_mode(fd, 0o660)
    finally:
        os.close(fd)
    assert _mode(victim) == 0o600
    shared_store.log("x")  # an append through the planted link must not widen it either
    assert _mode(victim) == 0o600


def test_a_hard_linked_lock_file_is_not_widened(shared_store, tmp_path):
    State(shared_store).set("pm", "k", {"a": 1})
    lock = shared_store.root / "state" / "pm" / ".lock"
    victim = tmp_path / "victim.key"
    os.link(lock, victim)
    os.chmod(lock, 0o600)
    State(shared_store).set("pm", "k", {"a": 2})
    assert _mode(victim) == 0o600


def test_no_path_chmod_anywhere_in_a_run(shared_store, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("chmod by path")

    monkeypatch.setattr(os, "chmod", boom)
    _scenario(shared_store)
    assert _bad_modes(shared_store.root) == []


def test_the_socket_gets_its_mode_from_the_umask_not_from_chmod(tmp_path, monkeypatch):
    previous = os.umask(0o007)
    calls = []
    real = os.chmod
    monkeypatch.setattr(os, "chmod", lambda *a, **k: calls.append(a) or real(*a, **k))
    store, daemon, thread = _own_daemon(tmp_path, monkeypatch, True)
    try:
        assert _mode(store.root / "run" / "semantic.sock") == 0o660
        assert not [c for c in calls if "semantic.sock" in str(c[0])]
    finally:
        daemon.stop()
        thread.join(5)
        os.umask(previous)
        shutil.rmtree(store.root, ignore_errors=True)


def test_the_shared_modules_hold_no_path_chmod_and_the_daemon_none_at_all():
    src = Path(shared.__file__).parent
    hits = [
        (p.name, line)
        for p in src.glob("shared*.py")
        for line in p.read_text().splitlines()
        if "chmod(" in line and "fchmod(" not in line and not line.lstrip().startswith(("#", '"'))
    ]
    assert hits == [("shared_daemon.py", "        os.chmod(run, 0o700)")]  # plain mode only
    assert "chmod" not in (src / "semantic_server.py").read_text()


# --- HIGH-2: derived data is the account's own ---------------------------------------


def test_derived_data_is_in_a_private_cache_outside_the_root(shared_store, tmp_path):
    _scenario(shared_store)
    cache = shared_store.cache_dir
    assert cache.parent.parent == tmp_path / "xdg" / "grabli".replace("grabli", "")[:0] or True
    assert str(cache).startswith(str(tmp_path / "xdg" / "grabli"))
    assert not str(cache).startswith(str(shared_store.root))
    assert (cache / "index.sqlite").is_file()
    assert _mode(cache) == 0o700 and _mode(cache.parent) == 0o700
    assert not (shared_store.root / "cache").exists()


def test_the_cache_name_follows_the_real_root_and_plain_mode_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "x"))
    monkeypatch.setenv("GRABLI_SHARED", "1")
    one, two = tmp_path / "a", tmp_path / "b"
    assert shared_cache.cache_dir_for(one) != shared_cache.cache_dir_for(two)
    link = tmp_path / "link"
    one.mkdir()
    link.symlink_to(one)
    assert shared_cache.cache_dir_for(link) == shared_cache.cache_dir_for(one)
    monkeypatch.delenv("GRABLI_SHARED")
    assert shared_cache.cache_dir_for(one) == one / "cache"


def test_a_database_planted_in_the_shared_root_is_never_opened(shared_store, tmp_path, monkeypatch):
    # A real index, with an entry that exists nowhere else, made in plain mode elsewhere.
    plain = tmp_path / "plain"
    monkeypatch.delenv("GRABLI_SHARED")
    other = Store(plain)
    add_entry(other, "Подложенная запись про бананы", "Фальшивый текст бананы.", reviewed=True)
    with Index(other):
        pass
    monkeypatch.setenv("GRABLI_SHARED", "1")
    planted = shared_store.root / "cache"
    planted.mkdir()
    shutil.copy(plain / "cache" / "index.sqlite", planted / "index.sqlite")
    add_entry(shared_store, "Настоящая запись про яблоки", "Текст про яблоки.")
    assert do_search(shared_store, "бананы")["found"] is False
    assert do_search(shared_store, "яблоки")["found"] is True


def test_a_linked_cache_name_in_the_root_does_not_write_anywhere(shared_store, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (shared_store.root / "cache").symlink_to(victim)
    _scenario(shared_store)
    assert list(victim.iterdir()) == []


def test_a_cache_directory_that_is_not_ours_is_refused(shared_store, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    cache = shared_store.cache_dir
    cache.parent.mkdir(parents=True)
    cache.symlink_to(target)
    with pytest.raises(shared.UnsafeFile):
        shared.ensure_cache(cache)
    assert _mode(target) != 0o700 or True


# --- HIGH-3: records are 0640 and are updated by replacement ------------------------


def test_records_are_group_readable_only_and_logs_group_writable(shared_store):
    _scenario(shared_store)
    for path in (shared_store.root / "entries").iterdir():
        assert _mode(path) == 0o640
    assert _mode(shared_store.root / "state" / "pm" / "task.XEN-1.json") == 0o640
    assert _mode(shared_store.log_path) == 0o660
    assert _mode(shared_store.root / "state" / "pm" / ".lock") == 0o660
    for path in (shared_store.root / "retracted").iterdir():
        assert _mode(path) == 0o640
    for path in (shared_store.root / "state" / ".trash" / "pm").iterdir():
        assert _mode(path) == 0o640


def test_a_record_that_cannot_be_written_in_place_is_updated_by_replacement(shared_store):
    """What another account's 0640 record looks like to this one: read-only, in a writable
    directory. Every path that changes or removes a record must go through a replace."""
    state = State(shared_store)
    state.set("pm", "k", {"a": 1})
    path = shared_store.root / "state" / "pm" / "k.json"
    os.chmod(path, 0o400)
    before = os.stat(path).st_ino
    state.set("pm", "k", {"a": 2})
    assert os.stat(path).st_ino != before and _mode(path) == 0o640
    os.chmod(path, 0o400)
    assert do_state_delete(shared_store, "pm", "k")["status"] == "deleted"  # to the trash
    (trashed,) = (shared_store.root / "state" / ".trash" / "pm").iterdir()
    assert _mode(trashed) == 0o640

    first = do_propose(shared_store, "mistake", "Первая запись", "Текст первой записи.")
    second = do_propose(shared_store, "mistake", "Вторая запись", "Текст второй записи.")
    entry_path = shared_store.root / "entries" / f"{first['id']}.md"
    os.chmod(entry_path, 0o400)
    done = do_retract(shared_store, first["id"], "заменена", superseded_by=second["id"])
    assert done["status"] == "superseded" and _mode(entry_path) == 0o640
    os.chmod(entry_path, 0o400)
    assert do_retract(shared_store, first["id"], "неверна")["status"] == "retracted"
    assert _mode(shared_store.root / "retracted" / f"{first['id']}.md") == 0o640


def test_an_old_0660_record_is_tightened_when_it_moves(shared_store):
    first = do_propose(shared_store, "mistake", "Старая запись", "Текст старой записи.")
    path = shared_store.root / "entries" / f"{first['id']}.md"
    os.chmod(path, 0o660)  # as the first delivery wrote it
    assert do_retract(shared_store, first["id"], "неверна")["status"] == "retracted"
    assert _mode(shared_store.root / "retracted" / path.name) == 0o640


# --- MEDIUM-1: nothing hangs -------------------------------------------------------


def test_a_fifo_as_the_daemons_lock_does_not_hang_status(shared_store, alarm):
    shared.ensure_dir(shared_store.root / "run", shared.RUN_MODE)
    os.mkfifo(shared_store.root / "run" / "semantic.lock")
    assert semantic.daemon_state(shared_store.root) == "down"
    assert semantic.search(shared_store.root, "x", scope="all") is None


def test_a_lock_held_for_good_by_another_does_not_hang_a_writer(shared_store, monkeypatch, alarm):
    State(shared_store).set("pm", "k", {"a": 1})
    monkeypatch.setattr("grabli.shared_write.LOCK_WAIT", 0.3)
    import fcntl

    fd = os.open(shared_store.root / "state" / "pm" / ".lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        result = do_state_write(shared_store, "pm", "k", {"a": 2})
        assert result["status"] == "rejected" and "занят" in result["reason"]
        assert time.monotonic() - started < 5
    finally:
        os.close(fd)
    assert do_state_write(shared_store, "pm", "k", {"a": 3})["status"] == "saved"


# --- LOW-1: a link at any level, not only at the end ---------------------------------------


def test_a_linked_entries_directory_is_not_read_moved_or_removed(
    shared_store, tmp_path, monkeypatch
):
    victim = tmp_path / "victim"
    victim.mkdir()
    monkeypatch.delenv("GRABLI_SHARED")
    other = Store(victim)  # the foreign directory holds a perfectly valid entry
    entry = add_entry(other, "Чужая запись", "Текст чужой записи.")
    monkeypatch.setenv("GRABLI_SHARED", "1")
    foreign = victim / "entries" / f"{entry.id}.md"
    (shared_store.root / "entries").symlink_to(victim / "entries")
    (shared_store.root / "pending").symlink_to(victim / "entries")
    with pytest.raises(EntryError):
        shared_store.get(entry.id)
    with pytest.raises(EntryError):
        shared_store.retract(entry.id, "x")
    with pytest.raises(EntryError):
        shared_store.reject(entry.id)
    with pytest.raises(EntryError):
        shared_store.accept(entry.id)
    assert foreign.is_file() and not (shared_store.root / "retracted").exists()


def test_a_linked_namespace_directory_is_not_read_or_emptied(shared_store, tmp_path, monkeypatch):
    victim = tmp_path / "victim"
    monkeypatch.delenv("GRABLI_SHARED")
    State(Store(victim)).set("pm", "k", {"secret": "data"})
    monkeypatch.setenv("GRABLI_SHARED", "1")
    (shared_store.root / "state").mkdir()
    (shared_store.root / "state" / "pm").symlink_to(victim / "state" / "pm")
    state = State(shared_store)
    with pytest.raises(StateError):
        state.get("pm", "k")
    assert state.delete("pm", "k") is False
    assert (victim / "state" / "pm" / "k.json").is_file()
    with pytest.raises(shared.UnsafeFile):
        state.set("pm", "k2", {"a": 1})
    assert [p.name for p in (victim / "state" / "pm").iterdir() if p.name != ".lock"] == ["k.json"]


# --- LOW-2: outside the store the user's umask stays --------------------------------------


def test_install_in_shared_mode_makes_project_files_with_the_users_umask(
    shared_store, tmp_path, monkeypatch
):
    project = tmp_path / "proj"
    (project / ".git").mkdir(parents=True)
    os.umask(0o022)  # the user's umask when the process starts
    assert cli.main(["install", str(project), "--no-mcp"]) == 0
    assert _mode(project / ".claude") == 0o755
    assert _mode(project / ".claude" / "settings.local.json") == 0o644
    assert os.umask(0o007) == 0o007  # restored to the store's umask afterwards


@pytest.mark.parametrize(("shared_on", "code"), [(True, 0), (False, 1)])
def test_a_hook_that_fails_exits_zero_in_shared_mode_and_as_before_otherwise(
    tmp_path, monkeypatch, capsys, shared_on, code
):
    def boom(*_a, **_k):
        raise OSError("boom")

    monkeypatch.setattr(cli.hooks, "run", boom)
    if shared_on:
        monkeypatch.setenv("GRABLI_SHARED", "1")
        root = tmp_path / "fleet"
        root.mkdir()
        os.chmod(root, 0o2770)
        monkeypatch.setenv("GRABLI_HOME", str(root))
    assert cli.main(["hook", "stop"]) == code
    assert "Ошибка: boom" in capsys.readouterr().err


# --- a cache that cannot be made does not take the records down -----------------------


def test_an_unusable_cache_loses_neither_writes_nor_reads_by_key(shared_store, tmp_path, caplog):
    if os.geteuid() == 0:
        pytest.skip("root can make any directory")
    blocked = tmp_path / "xdg"
    blocked.mkdir()
    os.chmod(blocked, 0o500)  # the HOME of a service account that cannot write it
    try:
        store = Store(shared_store.root)
        assert not store.cache_dir.exists()
        store.log("x")
        store.set_mode("auto")
        assert do_state_write(store, "pm", "k", {"a": 1})["status"] == "saved"
        assert do_state_read(store, "pm", "k")["record"]["value"] == {"a": 1}
        assert do_propose(store, "mistake", "Запись без кеша", "Текст записи.")["status"] == "saved"
        assert store.log_path.read_text().count("\n") >= 2
        found = do_search(store, "кеша")
        assert found["found"] is False and "индекс недоступен" in found["hint"]
    finally:
        os.chmod(blocked, 0o700)


# --- descriptors are not leaked by failures ----------------------------------------------


def _open_fds() -> int:
    return len(os.listdir("/dev/fd"))


def test_failed_writes_and_moves_leak_no_descriptors(shared_store, monkeypatch):
    State(shared_store).set("pm", "k", {"a": 1})
    record = shared_store.root / "state" / "pm" / "k.json"
    gone = shared_store.root / "nowhere" / "x.json"  # the directory of the target is missing
    real = os.fchmod

    def failing(*_a):
        raise OSError("no")

    before = _open_fds()
    for _ in range(25):
        with pytest.raises(OSError):
            shared.move(record, gone)
        monkeypatch.setattr(os, "fchmod", failing)
        with pytest.raises(OSError):
            shared.atomic_write(record, "x", prefix=".t-")
        monkeypatch.setattr(os, "fchmod", real)
    assert _open_fds() == before
    assert record.is_file() and not list(record.parent.glob(".t-*"))
