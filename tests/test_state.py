from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from grabli import state as state_module
from grabli.cli import main
from grabli.server import (
    build_server,
    do_propose,
    do_retract,
    do_state_delete,
    do_state_read,
    do_state_write,
)
from grabli.state import State, StateError, decode_key, encode_key
from grabli.store import find_secret

JWT = "eyJ" + "a" * 900 + "." + "b" * 900 + "." + "c" * 700  # about 2.5 KB


@pytest.fixture(autouse=True)
def _no_actor(monkeypatch):
    monkeypatch.delenv("GRABLI_ACTOR", raising=False)


def _ns(store, namespace="pm") -> Path:
    return store.root / "state" / namespace


def test_key_encoding_roundtrip_and_safety():
    for key in ["task.XEN-123", "person.xentra/pm", "a b", "ключ", "~x", "%41", "a..b", ".lock"]:
        name = encode_key(key)
        assert "/" not in name and decode_key(name) == key
    assert encode_key("person.xentra/pm") == "person.xentra%2Fpm"
    assert encode_key("%41") == "%2541"


@pytest.mark.parametrize(
    "key",
    [
        "",
        ".",
        "..",
        "a\nb",
        "a\x00b",
        "x" * 201,
        "я" * 150,
        "a\u202eb",  # bidi override
        "a\u200bb",  # zero-width space
        "a\ufeffb",
        "AKIAABCDEFGHIJKLMNOP",
    ],
)
def test_bad_keys_rejected(store, key):
    result = do_state_write(store, "pm", key, {"a": 1})
    assert result["status"] == "rejected"
    assert "AKIAABCDEFGHIJKLMNOP" not in result["reason"]


@pytest.mark.parametrize("namespace", ["", "Pm", "-a", "a/b", "a" * 65, ".trash"])
def test_bad_namespaces_rejected(store, namespace):
    assert do_state_write(store, namespace, "k", {"a": 1})["status"] == "rejected"
    assert do_state_read(store, namespace, "k")["found"] is False


def test_write_read_overwrite_keeps_created(store):
    first = do_state_write(store, "mail", "mail.t/1", {"n": 1})
    assert first["status"] == "saved" and first["created"] is True
    record = do_state_read(store, "mail", "mail.t/1")["record"]
    assert record["value"] == {"n": 1} and record["by"] is None and record["expires"] is None
    assert do_state_write(store, "mail", "mail.t/1", {"n": 2})["created"] is False
    again = do_state_read(store, "mail", "mail.t/1")["record"]
    assert again["value"] == {"n": 2} and again["created"] == record["created"]
    assert (_ns(store, "mail") / "mail.t%2F1.json").is_file()


def test_value_must_be_object(store):
    for bad in ([1], "x", 5, None):
        assert do_state_write(store, "pm", "k", bad)["status"] == "rejected"


def test_missing_and_list_without_values(store):
    assert do_state_read(store, "pm", "none") == {"found": False}
    do_state_write(store, "pm", "a", {"hidden": "v"})
    do_state_write(store, "pm", "b", {"x": 1})
    listing = do_state_read(store, "pm")
    assert {item["key"] for item in listing["keys"]} == {"a", "b"}
    assert all(set(item) == {"key", "updated", "by"} for item in listing["keys"])
    assert "hidden" not in json.dumps(listing)


# --- 1: depth ---


def _nested(levels: int) -> dict:
    value: dict = {"leaf": 1}
    for _ in range(levels - 1):
        value = {"n": value}
    return value  # `levels` containers deep


def test_depth_boundary_is_written_and_read_back(store):
    assert do_state_write(store, "pm", "deep", _nested(64))["status"] == "saved"
    record = do_state_read(store, "pm", "deep")
    assert record["found"] is True and record["record"]["value"] == _nested(64)
    assert do_state_write(store, "pm", "deeper", _nested(65))["status"] == "rejected"


@pytest.mark.parametrize("levels", [200, 255, 256, 5000])
def test_too_deep_is_rejected_and_never_replaces_a_file(store, levels):
    do_state_write(store, "pm", "k", {"a": 1})
    assert do_state_write(store, "pm", "k", _nested(levels))["status"] == "rejected"
    assert do_state_read(store, "pm", "k")["record"]["value"] == {"a": 1}


def test_cli_absurd_depth_is_an_error_not_a_traceback(store, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("[" * 100_000))
    assert main(["state", "set", "pm", "k"]) == 1
    assert "Ошибка" in capsys.readouterr().err
    assert main(["state", "set", "pm", "k", '{"a":' * 300 + "1" + "}" * 300]) == 1


# --- 8: actor ---


def test_actor_from_env_only(store, monkeypatch):
    monkeypatch.setenv("GRABLI_ACTOR", "xentra/pm")
    do_state_write(store, "pm", "k", {"a": 1})
    assert do_state_read(store, "pm", "k")["record"]["by"] == "xentra/pm"
    with pytest.raises(TypeError):
        do_state_write(store, "pm", "k", {"a": 1}, by="evil")  # type: ignore[call-arg]
    tools = asyncio.run(build_server(store).list_tools())
    write = next(t for t in tools if t.name == "state_write")
    assert "by" not in write.input_schema["properties"]


def test_bad_actor_blocks_writes_but_not_reads(store, monkeypatch):
    do_state_write(store, "pm", "k", {"a": 1})
    monkeypatch.setenv("GRABLI_ACTOR", "Bad Actor")
    assert do_state_write(store, "pm", "k2", {"a": 1})["status"] == "rejected"
    assert do_state_read(store, "pm", "k")["found"] is True
    assert [i["key"] for i in do_state_read(store, "pm")["keys"]] == ["k"]
    assert main(["state", "get", "pm", "k"]) == 0
    assert do_state_delete(store, "pm", "k")["status"] == "rejected"  # a delete is a write
    assert do_state_read(store, "pm", "k")["found"] is True


# --- 11: ttl ---


def test_ttl_expiry(store, monkeypatch):
    assert do_state_write(store, "pm", "k", {"a": 1}, ttl_seconds=60)["status"] == "saved"
    assert do_state_read(store, "pm", "k")["found"] is True
    later = datetime.now(UTC) + timedelta(seconds=120)
    monkeypatch.setattr(state_module, "_now", lambda: later.replace(microsecond=0))
    assert do_state_read(store, "pm", "k") == {"found": False}
    assert do_state_read(store, "pm")["keys"] == []
    assert (_ns(store) / "k.json").is_file()  # not deleted on read
    assert do_state_write(store, "pm", "k", {"a": 2})["created"] is True  # expired: new
    for bad in (0, -5, 10**12):
        assert do_state_write(store, "pm", "z", {"a": 1}, ttl_seconds=bad)["status"] == "rejected"


@pytest.mark.parametrize("ttl", [True, "60", 60.0, 60.5])
def test_ttl_must_be_a_strict_integer(store, ttl):
    assert do_state_write(store, "pm", "z", {"a": 1}, ttl_seconds=ttl)["status"] == "rejected"
    server = build_server(store)
    with pytest.raises(Exception):  # noqa: B017, PT011 - the SDK's own validation error
        asyncio.run(
            server.call_tool(
                "state_write", {"namespace": "pm", "key": "z", "value": {}, "ttl_seconds": ttl}
            )
        )
    assert not (_ns(store) / "z.json").exists()


# --- secrets (3, 4, 5) ---


@pytest.mark.parametrize(
    "value",
    [
        {"note": "key AKIAABCDEFGHIJKLMNOP"},
        {"a": {"b": [{"c": "-----BEGIN RSA PRIVATE KEY-----"}]}},
        {"password": "hunter2hunter2hunter2"},
        {"password": 123456789012345},
        {"password": ["hunter2hunter2hunter2"]},
        {"password": {"prod": "hunter2hunter2hunter2"}},
        {"password": {"prod": {"primary": "Abcdef1234567xyz"}}},
        {"token": [{"a": [{"b": "Abcdef1234567xyz"}]}]},
        {"x": {"api_key": {"y": {"z": 1234567890123}}}},
        {"api_key": 1234567890123.5},
        {"https://u:pass1234@host/x": 1},
        {"jwt": JWT},
        {"pad": "x" * 5000 + " " + JWT},
    ],
)
def test_secrets_rejected_without_echo_or_write(store, value):
    result = do_state_write(store, "pm", "k", value)
    assert result["status"] == "rejected" and "секрет" in result["reason"]
    for fragment in ("AKIAABCDEFGHIJKLMNOP", "hunter2", "pass1234", "BEGIN RSA", "123456789012345"):
        assert fragment not in result["reason"]
    assert not (_ns(store) / "k.json").exists()


@pytest.mark.parametrize("value", [{"count": 123456789012345}, {"t": ["a", "b"], "n": {"x": 1}}])
def test_ordinary_values_pass(store, value):
    assert do_state_write(store, "pm", "k", value)["status"] == "saved"


@pytest.mark.parametrize("offset", [0, 700, 768, 5000, 100_000])
def test_secret_inside_long_string_is_found_at_any_offset(store, offset):
    text = "x" * offset + " AKIAABCDEFGHIJKLMNOP " + "y" * 3000
    assert do_state_write(store, "pm", "k", {"t": text})["status"] == "rejected"


# --- 2: speed ---


@pytest.mark.parametrize(
    "text",
    [
        "a" * 10**6,
        "0123456789abcdef" * 62_500,
        "eyJ" * 350_000,
        "a://" * 250_000,
        "a://b:" * 160_000,
        " " * 10**6,
        "password:" * 110_000,
        "bearer " * 140_000,
        "a://" + "b" * 10**6,
        "eyJ" + "a" * 20 + "." + "b" * 10**6,
        "-eyJ" * 250_000,
        "eyJa-" * 200_000,
        "eyJaaaaaaaaaa." * 66_000,
        "a." * 500_000,
        "=a://u:" * 150_000,
    ],
)
def test_secret_check_is_linear_on_uniform_input(text):
    start = time.monotonic()
    find_secret(text)
    assert time.monotonic() - start < 1


def test_propose_and_retract_stay_fast_on_big_input(store):
    start = time.monotonic()
    result = do_propose(store, "mistake", "Заголовок записи", "0123456789abcdef" * 4096)
    assert result["status"] in {"pending", "saved"}
    big = do_propose(store, "mistake", "Заголовок два", "x" * (64 * 1024 + 1))
    assert big["status"] == "rejected" and "64" in big["reason"]
    assert do_propose(store, "mistake", "a" * 100_000, "тело")["status"] == "rejected"
    assert do_propose(store, "mistake", "Заголовок", "тело", project="a" * 100_000)["status"] == (
        "rejected"
    )
    assert do_retract(store, "m-abc123", "a" * 200_000)["status"] == "refused"
    assert time.monotonic() - start < 2


from grabli.store import _has_jwt as _jwt_found  # noqa: E402

_JWT_BODY = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r"


@pytest.mark.parametrize(
    "text",
    [
        f"Bearer {_JWT_BODY}",
        f"auth={_JWT_BODY}",
        f"token: {_JWT_BODY}",
        f"abc-{_JWT_BODY}",
        f"/path/{_JWT_BODY}/x",
        f"https://x.test/cb?jwt={_JWT_BODY}&a=1",
        f'{{"t": "{_JWT_BODY}"}}',
        f"some text before {_JWT_BODY} and after",
        f"x\n{_JWT_BODY}\ny",
        "-eyJ" * 100 + "-" + _JWT_BODY,
    ],
)
def test_jwt_is_caught_in_every_position(text):
    assert find_secret(text) is not None
    assert _jwt_found(text)


@pytest.mark.parametrize(
    "text",
    [
        "eyJabcdefghij.klmnopqrst",  # two segments
        "eyJabc.klmnopqrstu.vwxyzabcdefg",  # head too short
        "eyJabcdefghij.klmno.vwxyzabcdefg",  # middle too short
        "just text, eyJ alone",
    ],
)
def test_jwt_check_has_no_false_positives_on_short_shapes(text):
    assert find_secret(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "1postgres://admin:S3cretPw@db",
        "-postgres://admin:S3cretPw@db",
        ".postgres://admin:S3cretPw@db",
        "+postgres://admin:S3cretPw@db",
        "x" * 80 + "postgres://admin:S3cretPw@db",
        "see:postgres://admin:S3cretPw@db/x",
    ],
)
def test_url_credentials_are_caught_after_any_prefix(text):
    assert find_secret(text) == "credentials in URL on line 1"


def test_old_patterns_still_catch_what_they_caught():
    for text in [
        "https://user:secret1@example.com/x",
        "git+ssh://user:pw123@host",
        "token eyJabcdefghij.klmnopqrstu.vwxyzabcdefg",
        "x eyJabcdefghij.klmnopqrstu.vwxyzabcdefg",
    ]:
        assert find_secret(text), text


# --- size (9) ---


def test_size_limit(store):
    assert do_state_write(store, "pm", "big", {"t": "x" * (200 * 1024)})["status"] == "saved"
    assert do_state_write(store, "pm", "huge", {"t": "x" * (257 * 1024)})["status"] == "rejected"


def test_size_is_measured_on_the_file_actually_written(store):
    # Compact JSON is about 200 KB, the indented file is far bigger.
    value = {"items": list(range(60_000)) and [[1] * 3] * 25_000}
    result = do_state_write(store, "pm", "wide", value)
    assert result["status"] == "rejected"
    assert not (_ns(store) / "wide.json").exists()


# --- trash (6, 12) ---


def test_delete_moves_to_trash_per_namespace(store):
    do_state_write(store, "pm", "a/b", {"a": 1})
    assert do_state_delete(store, "pm", "a/b") == {"status": "deleted"}
    assert do_state_read(store, "pm", "a/b") == {"found": False}
    assert do_state_delete(store, "pm", "a/b") == {"status": "not_found"}
    trashed = list((store.root / "state" / ".trash" / "pm").iterdir())
    assert len(trashed) == 1 and trashed[0].name.endswith("__a%2Fb.json")
    assert State(store).namespaces() == ["pm"]


def test_broken_file_can_be_deleted(store):
    do_state_write(store, "pm", "good", {"a": 1})
    (_ns(store) / "bad.json").write_text("{not json", encoding="utf-8")
    assert do_state_delete(store, "pm", "bad") == {"status": "deleted"}
    assert not (_ns(store) / "bad.json").exists()
    assert do_state_delete(store, "pm", "bad") == {"status": "not_found"}
    assert len(list((store.root / "state" / ".trash" / "pm").iterdir())) == 1
    assert do_state_read(store, "pm", "good")["found"] is True


def test_longest_allowed_key_can_be_written_and_deleted(store):
    longest = ""
    for size in range(1, 201):
        probe = "/" * size
        if do_state_write(store, "pm", probe, {"a": 1})["status"] == "rejected":
            break
        do_state_delete(store, "pm", probe)
        longest = probe
    assert len(longest) > 50
    cyrillic = max(
        (c for c in ("я" * n for n in range(1, 120)) if len(encode_key(c)) + 5 <= 231), key=len
    )
    for key in (longest, cyrillic):
        assert do_state_write(store, "pm", key, {"a": 1})["status"] == "saved"
        assert do_state_delete(store, "pm", key) == {"status": "deleted"}
    assert do_state_read(store, "pm") == {"found": False, "keys": [], "warnings": []}


def test_delete_of_expired_record_cleans_the_file(store, monkeypatch):
    do_state_write(store, "pm", "k", {"a": 1}, ttl_seconds=1)
    later = datetime.now(UTC) + timedelta(seconds=30)
    monkeypatch.setattr(state_module, "_now", lambda: later)
    assert do_state_delete(store, "pm", "k") == {"status": "not_found"}
    assert not (_ns(store) / "k.json").exists()
    assert len(list((store.root / "state" / ".trash" / "pm").iterdir())) == 1


def test_filesystem_errors_do_not_leak_paths(store):
    (store.root / "state").mkdir(parents=True)
    (store.root / "state" / "pm").write_text("a file, not a directory")
    for result in (
        do_state_write(store, "pm", "k", {"a": 1}),
        do_state_delete(store, "pm", "k"),
        do_state_read(store, "pm"),
    ):
        assert str(store.root) not in json.dumps(result, ensure_ascii=False)
        assert len(result.get("reason", result.get("error", ""))) <= 300


# --- log (10) ---


def test_state_log_is_separate_and_has_no_values_or_reads(store, monkeypatch):
    monkeypatch.setenv("GRABLI_ACTOR", "xentra/pm")
    do_state_write(store, "pm", "k", {"hidden": "needle"})
    do_state_read(store, "pm", "k")
    do_state_read(store, "pm")
    do_state_delete(store, "pm", "k")
    text = (store.root / "state" / ".log.jsonl").read_text()
    assert "needle" not in text
    events = [json.loads(line) for line in text.splitlines()]
    assert [e["event"] for e in events] == ["state_write", "state_delete"]
    assert all(
        e["namespace"] == "pm" and e["key"] == "k" and e["by"] == "xentra/pm" for e in events
    )
    journal_log = store.root / "log.jsonl"
    assert not journal_log.exists() or "state_" not in journal_log.read_text()


def test_gitignore_hides_state_log_but_not_state(store):
    do_state_write(store, "pm", "k", {"a": 1})
    lines = {line.strip() for line in (store.root / ".gitignore").read_text().splitlines()}
    assert "state/.log.jsonl" in lines
    assert not lines & {"state", "state/", "state/*", "/state"}


# --- 7: no leaks in errors ---


def test_corrupt_file_reports_name_and_kind_only(store):
    do_state_write(store, "pm", "good", {"a": 1})
    (_ns(store) / "bad.json").write_text('{"value": "needle-content", "x": 1', encoding="utf-8")
    (_ns(store) / "bad2.json").write_text(
        '{"namespace":"pm","key":"bad2","value":"needle-content"}', encoding="utf-8"
    )
    listing = do_state_read(store, "pm")
    assert [i["key"] for i in listing["keys"]] == ["good"]
    blob = json.dumps(listing, ensure_ascii=False) + json.dumps(do_state_read(store, "pm", "bad"))
    assert "needle-content" not in blob and str(store.root) not in blob
    assert "bad.json" in blob and "error" in do_state_read(store, "pm", "bad")
    assert do_state_write(store, "pm", "bad", {"a": 2})["status"] == "saved"


def test_unreadable_file_reports_without_path(store):
    do_state_write(store, "pm", "k", {"a": 1})
    path = _ns(store) / "k.json"
    path.chmod(0)
    try:
        result = do_state_read(store, "pm", "k")
        listing = do_state_read(store, "pm")
    finally:
        path.chmod(0o644)
    if os.geteuid() != 0:
        assert "PermissionError" in json.dumps(result) + json.dumps(listing)
    assert str(store.root) not in json.dumps(result) + json.dumps(listing)


def test_file_gone_between_check_and_read_is_absence(store, monkeypatch):
    do_state_write(store, "pm", "k", {"a": 1})
    real = Path.read_text

    def vanish(self, *args, **kwargs):
        if self.name == "k.json":
            raise FileNotFoundError(str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", vanish)
    assert do_state_read(store, "pm", "k") == {"found": False}
    assert do_state_read(store, "pm") == {"found": False, "keys": [], "warnings": []}
    assert do_state_delete(store, "pm", "k") == {"status": "not_found"}


# --- case collisions (12) ---


def _alias(store, name: str, target: str) -> None:
    path = _ns(store)
    if not (path / name).exists():  # case-sensitive disk: make the alias by hand
        (path / name).hardlink_to(path / target)


def test_case_colliding_key_does_not_clobber_a_live_record(store):
    do_state_write(store, "pm", "Key", {"a": 1})
    _alias(store, "key.json", "Key.json")
    assert do_state_read(store, "pm", "key") == {"found": False}
    assert do_state_write(store, "pm", "key", {"a": 2})["status"] == "rejected"
    assert do_state_read(store, "pm", "Key")["record"]["value"] == {"a": 1}


def test_expired_record_does_not_block_the_other_case(store, monkeypatch):
    do_state_write(store, "pm", "Key", {"a": 1}, ttl_seconds=1)
    _alias(store, "key.json", "Key.json")
    later = datetime.now(UTC) + timedelta(seconds=30)
    monkeypatch.setattr(state_module, "_now", lambda: later.replace(microsecond=0))
    assert do_state_write(store, "pm", "key", {"a": 2})["status"] == "saved"
    assert do_state_read(store, "pm", "key")["record"]["value"] == {"a": 2}
    trashed = [p.name for p in (store.root / "state" / ".trash" / "pm").iterdir()]
    assert len(trashed) == 1 and trashed[0].endswith("__Key.json")  # its own name, not "key"
    events = [json.loads(x) for x in (store.root / "state" / ".log.jsonl").read_text().splitlines()]
    assert {"event": "state_delete", "key": "Key"}.items() <= next(
        e for e in events if e["event"] == "state_delete"
    ).items()


def test_stale_tmp_files_are_swept_on_write(store):
    do_state_write(store, "pm", "k", {"a": 1})
    old, fresh = _ns(store) / ".write-old.tmp", _ns(store) / ".write-new.tmp"
    old.write_text("x")
    fresh.write_text("x")
    long_ago = time.time() - 2 * 3600
    os.utime(old, (long_ago, long_ago))
    do_state_write(store, "pm", "k2", {"a": 1})
    assert not old.exists() and fresh.exists()


# --- 13: updated after the lock ---


def test_updated_is_taken_after_the_lock_is_acquired(store):
    state = State(store)
    result: dict = {}
    started = int(time.time())
    with state._locked("pm"):
        worker = threading.Thread(
            target=lambda: result.update(rec=State(store).set("pm", "k", {"a": 1})[0])
        )
        worker.start()
        time.sleep(2.2)
    worker.join(10)
    assert result["rec"].updated.timestamp() >= started + 2


# --- 14: concurrency ---


def _writer(args: tuple[str, int]) -> None:
    home, worker = args
    os.environ["GRABLI_HOME"] = home
    state = State()
    for i in range(15):
        state.set("shared", f"w{worker}.k{i}", {"worker": worker, "i": i})
        state.set("shared", "hot", {"worker": worker, "i": i, "pad": "x" * 5000})


def _reader(args: tuple[str, int]) -> tuple[int, int]:
    home, _ = args
    os.environ["GRABLI_HOME"] = home
    path = Path(home) / "state" / "shared" / "hot.json"
    good = bad = 0
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        try:
            json.loads(path.read_text(encoding="utf-8"))
            good += 1
        except FileNotFoundError:
            continue
        except json.JSONDecodeError:
            bad += 1
    return good, bad


def _increment(args: tuple[str, int]) -> None:
    home, times = args
    os.environ["GRABLI_HOME"] = home
    state = State()
    for _ in range(times):
        state.update("counter", "n", lambda v: {"n": (v or {"n": 0})["n"] + 1})


def test_readers_never_see_a_partial_file_while_writers_run(tmp_path):
    home = str(tmp_path / "home")
    os.environ["GRABLI_HOME"] = home
    State().set("shared", "hot", {"pad": "x" * 5000})  # exists before the readers start
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(6) as pool:
        readers = pool.map_async(_reader, [(home, 0)] * 2)
        pool.map(_writer, [(home, n) for n in range(4)])
        results = readers.get(timeout=60)
    assert all(good > 50 for good, _ in results), results
    assert all(bad == 0 for _, bad in results), results
    records, errors = State().list("shared")
    assert not errors
    assert {f"w{n}.k{i}" for n in range(4) for i in range(15)} <= {r.key for r in records}
    assert not list((tmp_path / "home" / "state" / "shared").glob(".write-*"))


def test_read_modify_write_loses_no_update_across_processes(tmp_path):
    home = str(tmp_path / "home")
    os.environ["GRABLI_HOME"] = home
    State().set("counter", "n", {"n": 0})
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(5) as pool:
        pool.map(_increment, [(home, 25)] * 5)
    record = State().get("counter", "n")
    assert record is not None and record.value == {"n": 125}


def test_cli_roundtrip(store, capsys, monkeypatch):
    assert main(["state", "set", "pm", "pm.state", '{"focus": "x"}', "--ttl", "3600"]) == 0
    assert main(["state", "get", "pm", "pm.state"]) == 0
    assert json.loads(capsys.readouterr().out.split("\n", 1)[1])["value"] == {"focus": "x"}
    assert main(["state", "list", "pm"]) == 0
    assert "pm.state" in capsys.readouterr().out
    assert main(["state", "namespaces"]) == 0
    assert capsys.readouterr().out.strip() == "pm"
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"a": 2}'))
    assert main(["state", "set", "pm", "k2"]) == 0
    assert main(["state", "set", "pm", "k3", "[1]"]) == 1
    assert main(["state", "set", "pm", "k3", "not json"]) == 1
    assert main(["state", "set", "pm", "k3", '{"p": "AKIAABCDEFGHIJKLMNOP"}']) == 1
    assert main(["state", "delete", "pm", "k2"]) == 0
    assert main(["state", "delete", "pm", "k2"]) == 1
    assert main(["state", "get", "pm", "k2"]) == 1
    assert main(["state", "list", "nope"]) == 0


def test_state_errors_type(store):
    with pytest.raises(StateError):
        State(store).set("pm", "k", [1])


@pytest.mark.parametrize(
    "text",
    [
        "com.company.surveyJsonService.SurveyJsonServiceImpl.processRequestHandler",
        "config.keyJsonSerializer.configurationOptions.defaultValueProvider",
        "at com.example.surveyJsonService.SurveyJsonServiceImpl.process(Impl.java:42)",
        "at org.acme.keyJsonSerializer.configurationOptions.DefaultProvider.get(Default.java:7)",
        "foo_eyJabcdefghijkl.klmnopqrstuvw.vwxyzabcdefghi",  # after a word character
        "1eyJabcdefghijkl.klmnopqrstuvw.vwxyzabcdefghi",
        "aeyJ" * 200_000,  # linear: no valid start anywhere
        "x.aeyJabcdefghijkl.klmnopqrstuvw.vwxyzabcdefghi",
    ],
)
def test_camel_case_identifiers_and_stack_traces_are_not_a_jwt(text):
    assert find_secret(text) is None
    assert not _jwt_found(text)


def test_a_jwt_after_a_camel_case_neighbour_is_still_caught():
    text = "surveyJsonService " + _JWT_BODY
    assert find_secret(text) == "JWT on line 1"
    assert _jwt_found("a.surveyJson." + _JWT_BODY)
