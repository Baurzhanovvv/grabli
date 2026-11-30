"""`grabli semantic serve|status`: run the embedding daemon, ask whether it is up."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path

from . import semantic, shared
from .semantic import SemanticError
from .semantic_server import Daemon
from .store import Store


def _embedder_factory(store: Store):
    cache = Path(os.environ.get("GRABLI_MODEL_CACHE") or store.cache_dir / "models")

    def make():
        from .semantic_embed import FastEmbedder

        try:
            return FastEmbedder(cache)
        except ImportError as exc:  # fastembed is imported inside, to keep this module light
            raise SemanticError(
                "нет fastembed и numpy: поставь extra `semantic` (uv sync --extra semantic)"
            ) from exc

    return make


def _serve(_: argparse.Namespace) -> int:
    store = Store()
    daemon = Daemon(store, _embedder_factory(store))
    daemon.acquire()  # a second daemon fails here, before the model is loaded

    def on_signal(*_: object) -> None:
        daemon.stop()
        if not daemon.ready.is_set():
            raise KeyboardInterrupt  # still loading or indexing: do not wait for it to finish

    names = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    previous = {name: signal.signal(name, on_signal) for name in names}
    started = time.monotonic()
    print(
        f"грабли semantic: загружаю модель; сокет {daemon.path.name} появится, когда всё готово",
        file=sys.stderr,
        flush=True,
    )
    try:
        daemon.serve_forever()  # its `finally` removes the socket, the state file and the lock
    except KeyboardInterrupt:
        pass
    finally:
        for name, handler in previous.items():
            signal.signal(name, handler)
    print(f"грабли semantic: остановлен через {time.monotonic() - started:.0f} с", file=sys.stderr)
    return 0


def _status(_: argparse.Namespace) -> int:
    unusable = shared.daemon_unusable()
    if unusable:
        print(f"Демон не используется: {unusable}. Поиск идёт только по словам (fts).")
        return 1
    reply = semantic.request(Store().root, {"op": "status"})
    if reply is None or reply.get("ok") is not True:
        why = semantic.daemon_state(Store().root)
        if why == "loading":
            print("Демон грузит модель и строит индекс: пока поиск идёт только по словам (fts).")
        elif why == "busy":
            print("Демон запущен, но не отвечает: пока поиск идёт только по словам (fts).")
        else:
            print("Демон не запущен: поиск идёт только по словам (fts).")
        return 1
    docs = reply.get("docs") or {}
    print(f"Демон работает: pid {reply.get('pid')}, модель {reply.get('model')}")
    print(f"  документов: журнал {docs.get('journal', 0)}, состояние {docs.get('state', 0)}")
    if docs_skipped := reply.get("skipped"):
        print(f"  пропущено (модель на них падает): {docs_skipped}")
    print(f"  синхронизация: {reply.get('synced_at')}, работает {reply.get('uptime_s')} с")
    print(f"  пик памяти процесса: {reply.get('peak_rss_mb')} МБ")
    return 0


def add_parser(commands: argparse._SubParsersAction) -> None:
    group = commands.add_parser("semantic", help="семантический поиск: демон с моделью")
    actions = group.add_subparsers(dest="semantic_command", required=True)
    actions.add_parser("serve", help="запустить демон (один на всех)").set_defaults(run=_serve)
    actions.add_parser("status", help="работает ли демон").set_defaults(run=_status)
