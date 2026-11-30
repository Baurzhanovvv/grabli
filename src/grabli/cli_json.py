"""`--json` output of the CLI: one JSON object on stdout and nothing else."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any


def add_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="машинный вывод: один JSON-объект в stdout, как у MCP-инструмента. "
        "Значение, начинающееся с `-`, ставь после `--`",
    )


def _clean(text: str) -> str:
    """Bytes that are not UTF-8 reach argv as lone surrogates, which nothing downstream can
    encode (sqlite, the output): they become U+FFFD."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def clean_args(args: argparse.Namespace) -> None:
    """Make the text arguments of a read command safe to search for and to print."""
    for name, value in vars(args).items():
        if isinstance(value, str):
            setattr(args, name, _clean(value))
        elif isinstance(value, list):
            setattr(args, name, [_clean(v) if isinstance(v, str) else v for v in value])


def emit(result: dict[str, Any]) -> int:
    """Print the result as a single line; the exit code is 0 whenever this was possible."""
    # ASCII only: U+2028, U+0085 and a lone surrogate cannot break a line-oriented reader
    sys.stdout.write(json.dumps(result, ensure_ascii=True, separators=(",", ":")) + "\n")
    return 0
