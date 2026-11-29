"""Eval A, part 2: which small multilingual embedding model is worth shipping?

Measures quality (FTS, vectors, RRF hybrid) and cost (disk, cold start, latency,
indexing time, peak memory) per model, each model in its own process so that
peak RSS is its own. Reads the private journal and queries under GRABLI_HOME,
plus evals/queries_added.jsonl. Prints aggregates only.

    uv run --group eval python -m evals.embedding_models [--details FILE]
"""

from __future__ import annotations

import argparse
import json
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from evals.retrieval import (
    BASELINE,
    METRICS,
    fuse,
    load_queries,
    shipped,
)
from grabli.store import Store, home

HERE = Path(__file__).parent
CACHE = Path(tempfile.gettempdir()) / "fastembed_cache"

# name -> (fastembed id, e5 prefixes?)
MODELS: dict[str, tuple[str, bool]] = {
    "minilm-l12": ("sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2", False),
    "potion-128M": ("minishlab/potion-multilingual-128M", False),
    "e5-small": ("intfloat/multilingual-e5-small", True),
    "e5-large": ("intfloat/multilingual-e5-large", True),
}


def disk_mb(needle: str) -> float:
    total = 0
    for path in CACHE.glob(f"models--*{needle}*"):
        total += sum(
            f.stat().st_size for f in path.rglob("*") if f.is_file() and not f.is_symlink()
        )
    return total / 1e6


# --- worker: one model, one process ----------------------------------------


def worker(name: str, journal: Path, queries_files: list[Path], out: Path) -> None:
    import numpy as np
    from fastembed import TextEmbedding

    model, e5 = MODELS[name]
    with tempfile.TemporaryDirectory() as scratch:
        shutil.copytree(journal / "entries", Path(scratch) / "entries")
        entries, _ = Store(Path(scratch)).load()
    entries = [e for e in entries if e.superseded_by is None]
    queries = [q for f in queries_files for q in load_queries(f) if q["relevant"]]

    started = time.perf_counter()
    if name == "e5-small":  # not in fastembed's list: register the upstream ONNX export
        from fastembed.common.model_description import ModelSource, PoolingType

        TextEmbedding.add_custom_model(
            model=model,
            pooling=PoolingType.MEAN,
            normalization=True,
            sources=ModelSource(hf=model),
            dim=384,
            model_file="onnx/model.onnx",
        )
    encoder = TextEmbedding(model, cache_dir=str(CACHE))
    list(encoder.embed(["warm"]))  # first call builds the ORT session lazily
    cold = time.perf_counter() - started
    after_load = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6

    docs = [f"{'passage: ' if e5 else ''}{e.title}\n{e.body}" for e in entries]
    started = time.perf_counter()
    matrix = np.array(list(encoder.embed(docs, batch_size=8)))
    index_s = time.perf_counter() - started
    after_index = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
    ids = [e.id for e in entries]

    def rank(text: str) -> list[str]:
        vec = np.array(next(iter(encoder.embed([f"{'query: ' if e5 else ''}{text}"]))))
        scores = matrix @ (vec / np.linalg.norm(vec))
        return [ids[i] for i in np.argsort(-scores)[:10]]

    rankings = {q["id"]: rank(q["query"]) for q in queries}
    sample = [q["query"] for q in queries[:20]]
    times = []
    for text in sample:
        t = time.perf_counter()
        rank(text)
        times.append(time.perf_counter() - t)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6  # bytes on macOS
    out.write_text(
        json.dumps(
            {
                "rankings": rankings,
                "cold_start_s": cold,
                "index_s": index_s,
                "entries": len(entries),
                "query_ms_median": 1000 * statistics.median(times),
                "peak_rss_mb": peak,
                "dim": int(matrix.shape[1]),
                "rss_after_load_mb": after_load,
                "rss_after_index_mb": after_index,
            }
        )
    )


# --- orchestrator -----------------------------------------------------------


def metrics_for(rankings: dict[str, list[str]], queries: list[dict]) -> dict[str, list[float]]:
    return {
        name: [metric(rankings[q["id"]], set(q["relevant"])) for q in queries]
        for name, metric in METRICS.items()
    }


def mean(values: list[float]) -> float:
    return statistics.fmean(values) if values else float("nan")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--journal", type=Path, default=home())
    parser.add_argument("--worker")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--models", nargs="*", default=list(MODELS))
    parser.add_argument("--details", type=Path, help="per-query output; private")
    args = parser.parse_args()
    old_file = args.journal / "eval" / "queries.jsonl"
    new_file = HERE / "queries_added.jsonl"
    if args.worker:
        worker(args.worker, args.journal, [old_file, new_file], args.out)
        return 0

    old = [q for q in load_queries(old_file)]
    new = load_queries(new_file)
    with tempfile.TemporaryDirectory() as scratch:
        shutil.copytree(args.journal / "entries", Path(scratch) / "entries")
        store = Store(Path(scratch))
        entries, _ = store.load()
        entries = [e for e in entries if e.superseded_by is None]
        live = {e.id for e in entries}
        search = shipped(store)
        fts = {q["id"]: [i for i, _ in search(q["query"])] for q in old + new}
    for q in old + new:
        q["relevant"] = [i for i in q["relevant"] if i in live]
    old = [q for q in old if q["relevant"]]
    new = [q for q in new if q["relevant"]]
    sets = {"old": old, "added": new, "all": old + new}
    print(f"entries {len(entries)}; queries old {len(old)}, added {len(new)}")

    runs: dict[str, dict] = {}
    for name in args.models:
        with tempfile.NamedTemporaryFile(suffix=".json") as tmp:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "evals.embedding_models",
                    "--worker",
                    name,
                    "--journal",
                    str(args.journal),
                    "--out",
                    tmp.name,
                ],
                check=True,
            )
            runs[name] = json.loads(Path(tmp.name).read_text())
        runs[name]["disk_mb"] = disk_mb(MODELS[name][0].split("/")[-1].replace("onnx", ""))

    engines: dict[str, dict[str, list[str]]] = {BASELINE: fts}
    for name, run in runs.items():
        engines[f"vec:{name}"] = run["rankings"]
        engines[f"hyb:{name}"] = {
            qid: [i for i, _ in fuse([fts[qid], vec])[:10]] for qid, vec in run["rankings"].items()
        }

    for label, qs in sets.items():
        print(f"\n## queries: {label} ({len(qs)})\n")
        print("| engine | hit@1 | hit@3 | MRR@10 |\n|---|---|---|---|")
        for eng, rk in engines.items():
            m = metrics_for(rk, qs)
            print(
                f"| {eng} | {mean(m['hit@1']):.2f} | {mean(m['hit@3']):.2f} "
                f"| {mean(m['mrr@10']):.2f} |"
            )

    print("\n## cost\n")
    print(
        "| model | dim | disk MB | cold s | index s | ms/query | peak RSS MB |\n"
        "|---|---|---|---|---|---|---|"
    )
    for name, r in runs.items():
        print(
            f"| {name} | {r['dim']} | {r['disk_mb']:.0f} | {r['cold_start_s']:.2f} "
            f"| {r['index_s']:.2f} | {r['query_ms_median']:.1f} | {r['peak_rss_mb']:.0f} |"
        )

    print(
        "\n## disagreement vs FTS (queries where hit@3 / MRR differ; better/worse), all queries\n"
    )
    print(
        "| engine | hit@3 better/worse | MRR better/worse | queries differing in MRR |\n"
        "|---|---|---|---|"
    )
    base = metrics_for(fts, sets["all"])
    for eng, rk in engines.items():
        if eng == BASELINE:
            continue
        m = metrics_for(rk, sets["all"])
        h = [a - b for a, b in zip(m["hit@3"], base["hit@3"], strict=True)]
        r = [a - b for a, b in zip(m["mrr@10"], base["mrr@10"], strict=True)]
        print(
            f"| {eng} | {sum(x > 0 for x in h)}/{sum(x < 0 for x in h)} | "
            f"{sum(x > 0 for x in r)}/{sum(x < 0 for x in r)} | {sum(x != 0 for x in r)} |"
        )
    if args.details:
        args.details.write_text(json.dumps({"fts": fts, "runs": runs}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
