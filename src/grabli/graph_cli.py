"""`grabli graph`: the memory graph as JSON on stdout, for an outside viewer."""

from __future__ import annotations

import argparse
import json

from . import graph
from .store import Store


def _max_nodes(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"не число: {text!r}") from None
    if not 1 <= value <= graph.MAX_NODES_LIMIT:
        raise argparse.ArgumentTypeError(f"от 1 до {graph.MAX_NODES_LIMIT}")
    return value


def _run(args: argparse.Namespace) -> int:
    result = graph.build_graph(
        Store(),
        project=args.project,
        namespace=args.namespace,
        similar=not args.no_similar,
        max_nodes=args.max_nodes,
    )
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


def add_parser(commands: argparse._SubParsersAction) -> None:
    command = commands.add_parser(
        "graph", help="граф памяти (JSON в stdout) для внешнего просмотра"
    )
    command.add_argument("--project", help="документы проекта и их окружение")
    command.add_argument("--namespace", help="записи состояния namespace и их окружение")
    command.add_argument("--no-similar", action="store_true", help="без связей по смыслу")
    command.add_argument(
        "--max-nodes",
        type=_max_nodes,
        default=graph.DEFAULT_MAX_NODES,
        help=f"предел узлов (по умолчанию {graph.DEFAULT_MAX_NODES}, максимум "
        f"{graph.MAX_NODES_LIMIT}); сверх него остаются самые свежие документы",
    )
    command.set_defaults(run=_run)
