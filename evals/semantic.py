"""Eval A, part 3: the search that ships, lexical against hybrid, measured through the product.

Unlike `evals.retrieval` this does not reimplement any engine. It copies the private journal
into two scratch homes, starts the real daemon (the real model) on one of them, and calls the
product's own `do_search` on both: no socket there is `fts`, the daemon there is `hybrid`.
Reads the private queries under GRABLI_HOME/eval plus evals/queries_added.jsonl. Prints
aggregates only.

    uv run --extra semantic python -m evals.semantic [--model-cache DIR] [--details FILE]
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import tempfile
import threading
import time
from pathlib import Path

from evals.retrieval import METRICS, load_queries
from grabli.semantic_embed import FastEmbedder
from grabli.semantic_server import Daemon
from grabli.server import do_search
from grabli.store import Store, home

HERE = Path(__file__).parent
DEPTH = 10
SHOWN = ("hit@1", "hit@3", "mrr@10")


def _ranked(store: Store, query: str, expect: str) -> list[str]:
    """Entry ids the product's `search` returns, best first. Fails if the mode is not `expect`."""
    result = do_search(store, query=query, limit=DEPTH)
    if result["mode"] != expect:
        raise RuntimeError(f"expected mode {expect!r}, the product answered {result['mode']!r}")
    return [card["id"] for card in result.get("results", [])]


def _scores(rankings: dict[str, list[str]], queries: list[dict]) -> dict[str, float]:
    return {
        name: statistics.fmean(metric(rankings[q["id"]], set(q["relevant"])) for q in queries)
        for name, metric in METRICS.items()
        if name in SHOWN
    }


def _start(store: Store, cache: Path | None) -> tuple[Daemon, threading.Thread, float]:
    started = time.perf_counter()
    daemon = Daemon(store, lambda: FastEmbedder(cache))
    thread = threading.Thread(target=daemon.serve_forever, daemon=True)
    thread.start()
    while not daemon.ready.is_set():
        if not thread.is_alive():
            raise RuntimeError("the daemon died while starting")
        time.sleep(0.05)
    return daemon, thread, time.perf_counter() - started


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--journal", type=Path, default=home())
    parser.add_argument("--model-cache", type=Path, help="where the model files are or go")
    parser.add_argument("--details", type=Path, help="per-query rankings; private")
    args = parser.parse_args(argv)
    old = load_queries(args.journal / "eval" / "queries.jsonl")
    added = load_queries(HERE / "queries_added.jsonl")

    with tempfile.TemporaryDirectory(prefix="gr") as scratch:
        stores = {}
        for mode in ("fts", "hybrid"):  # a copy each: the eval never writes into the journal
            shutil.copytree(args.journal / "entries", Path(scratch) / mode / "entries")
            stores[mode] = Store(Path(scratch) / mode)
        entries, _ = stores["fts"].load()
        live = {e.id for e in entries if e.superseded_by is None}
        sets = {"old": old, "added": added}
        for queries in sets.values():
            for q in queries:
                q["relevant"] = [i for i in q["relevant"] if i in live]
        sets = {name: [q for q in qs if q["relevant"]] for name, qs in sets.items()}
        sets["all"] = sets["old"] + sets["added"]

        daemon, thread, startup = _start(stores["hybrid"], args.model_cache)
        try:
            rankings = {
                mode: {q["id"]: _ranked(stores[mode], q["query"], mode) for q in sets["all"]}
                for mode in stores
            }
            timings = {}
            for mode in stores:
                started = time.perf_counter()
                for q in sets["all"][:20]:
                    _ranked(stores[mode], q["query"], mode)
                timings[mode] = 1000 * (time.perf_counter() - started) / len(sets["all"][:20])
        finally:
            daemon.stop()
            thread.join(10)

    print(f"entries {len(live)}; daemon ready in {startup:.1f} s (model load and index build)")
    for label, queries in sets.items():
        print(f"\n## queries: {label} ({len(queries)})\n")
        print("| mode | hit@1 | hit@3 | MRR@10 |\n|---|---|---|---|")
        for mode, ranked in rankings.items():
            s = _scores(ranked, queries)
            print(f"| {mode} | {s['hit@1']:.2f} | {s['hit@3']:.2f} | {s['mrr@10']:.2f} |")
    print("\n| mode | ms per `search` call |\n|---|---|")
    for mode, ms in timings.items():
        print(f"| {mode} | {ms:.1f} |")
    if args.details:
        args.details.write_text(json.dumps(rankings, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
