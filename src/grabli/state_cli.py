"""`grabli state ...`: the same rules as the MCP tools, from a terminal."""

from __future__ import annotations

import argparse
import json
import sys

from . import shared
from .state import State, StateError
from .store import Store


def _get(args: argparse.Namespace) -> int:
    record = State().get(args.namespace, args.key)
    if record is None:
        print("Нет такой записи.", file=sys.stderr)
        return 1
    if shared.enabled():  # the unix owner of the file; `by` is only what the writer claimed
        shown = {**record.model_dump(mode="json"), "writer": record.writer}
        print(json.dumps(shown, ensure_ascii=False, indent=2))
    else:
        print(record.model_dump_json(indent=2))
    return 0


def _set(args: argparse.Namespace) -> int:
    raw = args.json if args.json not in (None, "-") else sys.stdin.read()
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StateError(f"value не JSON: {exc}") from exc
    except RecursionError:
        raise StateError("value вложен слишком глубоко") from None
    record, created = State().set(args.namespace, args.key, value, args.ttl)
    print(f"{'Создано' if created else 'Обновлено'}: {args.namespace}/{record.key}")
    return 0


def _list(args: argparse.Namespace) -> int:
    records, errors = State().list(args.namespace)
    for message in errors:
        print(f"пропущен файл: {message}", file=sys.stderr)
    if not records:
        print("Записей нет.")
    for record in records:
        owner = f"  {record.writer}" if shared.enabled() else ""
        print(f"{record.key}  {record.updated.isoformat()}  {record.by or '-'}{owner}")
    return 0


def _delete(args: argparse.Namespace) -> int:
    if not State().delete(args.namespace, args.key):
        print("Нет такой записи.", file=sys.stderr)
        return 1
    print(f"Перенесено в state/.trash: {args.namespace}/{args.key}")
    return 0


def _search(args: argparse.Namespace) -> int:
    from .state_search import do_state_search

    result = do_state_search(Store(), args.query, args.namespace, max(1, args.limit))
    if "error" in result:
        raise StateError(result["error"])
    for message in result.get("warnings", []):
        print(f"пропущен файл: {message}", file=sys.stderr)
    if result.get("mode") == "hybrid":
        print("режим: hybrid (слова и смысл)", file=sys.stderr)
    if not args.query.strip():
        print(result.get("hint", "Передай запрос."), file=sys.stderr)
        return 1
    if not result["found"]:
        print("Ничего не найдено.")
    for card in result.get("results", []):
        print(f"{card['namespace']}/{card['key']}  {card['score']:.3g}  {card['by'] or '-'}")
        print(f"    {card['snippet']}")
    return 0


def _namespaces(_: argparse.Namespace) -> int:
    names = State().namespaces()
    print("\n".join(names) if names else "Namespace-ов нет.")
    return 0


def add_parser(commands: argparse._SubParsersAction) -> None:
    state = commands.add_parser("state", help="рабочее состояние агентов: записи по ключу")
    actions = state.add_subparsers(dest="state_command", required=True)
    for name, handler, text in (
        ("get", _get, "прочитать запись"),
        ("set", _set, "записать JSON-объект (из аргумента или stdin)"),
        ("list", _list, "ключи namespace"),
        ("delete", _delete, "перенести запись в state/.trash"),
    ):
        action = actions.add_parser(name, help=text)
        action.add_argument("namespace")
        if name != "list":
            action.add_argument("key")
        if name == "set":
            action.add_argument("json", nargs="?", help="JSON-объект; без него или `-` — stdin")
            action.add_argument("--ttl", type=int, metavar="SECONDS", help="срок жизни, секунды")
        action.set_defaults(run=handler)
    find = actions.add_parser("search", help="поиск по ключам и значениям")
    find.add_argument("query")
    find.add_argument("--namespace")
    find.add_argument("--limit", type=int, default=5)
    find.set_defaults(run=_search)
    actions.add_parser("namespaces", help="список namespace").set_defaults(run=_namespaces)
