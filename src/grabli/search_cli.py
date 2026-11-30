"""`grabli search`: the journal search from a terminal, or as JSON for another program."""

from __future__ import annotations

import argparse
import sys

from . import cli_json
from .index import Index
from .search_tool import do_search
from .store import Store


def _run(args: argparse.Namespace) -> int:
    if args.as_json:
        return cli_json.emit(
            do_search(
                Store(),
                args.query,
                kind=args.kind,
                project=args.project,
                stack=args.stack,
                limit=args.limit,
                log=False,
            )
        )
    with Index(Store()) as index:
        hits, mode = index.find(
            args.query,
            kind=args.kind,
            project=args.project,
            stack=args.stack,
            limit=max(1, args.limit),
        )
        for message in index.errors:
            print(f"пропущен файл: {message}", file=sys.stderr)
    if mode == "hybrid":
        print("режим: hybrid (слова и смысл)", file=sys.stderr)
    if not hits:
        print("Ничего не найдено.")
        return 0
    for hit in hits:
        print(f"{hit.id}  {hit.kind:<8}  {hit.score:>9.3g}  {hit.title}")
        print(f"    {hit.snippet}")
    return 0


def add_parser(commands: argparse._SubParsersAction) -> None:
    search = commands.add_parser("search", help="поиск по журналу")
    search.add_argument("query")
    search.add_argument("--kind", choices=["mistake", "decision"])
    search.add_argument("--project")
    search.add_argument("--stack", action="append")
    search.add_argument("--limit", type=int, default=5)
    cli_json.add_flag(search)
    search.set_defaults(run=_run, clean=True)
