"""The memory graph for an outside viewer: documents, their surroundings, and the links.

Read-only. It reads the journal and the state through the same loaders as everything else
(a broken file is skipped), and with the semantic daemon up it adds `similar` links. It
imports nothing heavy: the model is never loaded here. Bodies, state values and paths never
reach the output; a label is a title, `namespace/key`, a tag, or a bare task key.
Documents are in `graph_docs`, the daemon's side is in `graph_similar`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from . import graph_similar
from .graph_docs import Doc, cut, load_docs
from .state_checks import check_namespace
from .store import Store

DEFAULT_MAX_NODES = 2000
MAX_NODES_LIMIT = 10000
NODE_TYPES = ("entry", "state", "project", "stack", "namespace", "actor", "ref")
EDGE_TYPES = (
    "in_project",
    "has_stack",
    "supersedes",
    "in_namespace",
    "written_by",
    "mentions",
    "links",
    "similar",
)
Edge = tuple[str, str, str]  # source, target, type


def qualified_refs(docs: list[Doc]) -> dict[str, set[str]]:
    """Task keys that earn a node, with the documents that mention them: two documents, or a
    state record whose own key names it."""
    mentions: dict[str, set[str]] = {}
    pinned: set[str] = set()
    for doc in docs:
        pinned |= doc.pinned
        for ref in doc.refs:
            mentions.setdefault(ref, set()).add(doc.id)
    return {ref: ids for ref, ids in mentions.items() if len(ids) >= 2 or ref in pinned}


def select(docs: list[Doc], project: str | None, namespace: str | None) -> list[Doc]:
    """The documents of a project or namespace first, then their surroundings: whoever shares a
    task key with them, links to them or is linked from them, replaces them or is replaced by."""
    if project is None and namespace is None:
        return docs
    seeds = {
        doc.id
        for doc in docs
        if (project is not None and doc.project == project)
        or (namespace is not None and doc.namespace == namespace)
    }
    keep = set(seeds)
    for members in qualified_refs(docs).values():
        if members & seeds:
            keep |= members
    for doc in docs:
        related = doc.links | ({doc.superseded_by} if doc.superseded_by else set())
        if doc.id in seeds:
            keep |= related
        elif related & seeds:
            keep.add(doc.id)
    first = [doc for doc in docs if doc.id in seeds]
    return first + [doc for doc in docs if doc.id in keep and doc.id not in seeds]


def assemble(docs: list[Doc]) -> tuple[dict[str, dict], set[Edge]]:
    ids = {doc.id for doc in docs}
    nodes: dict[str, dict] = {}
    edges: set[Edge] = set()
    for doc in docs:
        nodes[doc.id] = doc.node
        for node_id, label, kind in doc.env:
            nodes.setdefault(
                node_id, {"id": node_id, "type": node_id.partition(":")[0], "label": label}
            )
            edges.add((doc.id, node_id, kind))
        if doc.superseded_by in ids:
            edges.add((doc.superseded_by, doc.id, "supersedes"))  # type: ignore[arg-type]
        edges.update((doc.id, target, "links") for target in doc.links if target in ids)
    for ref, members in qualified_refs(docs).items():
        node_id = f"ref:{ref}"
        nodes[node_id] = {"id": node_id, "type": "ref", "label": cut(ref)}  # the key only
        edges.update((member, node_id, "mentions") for member in members)
    return nodes, edges


def fit(docs: list[Doc], max_nodes: int) -> tuple[list[Doc], bool]:
    """Documents taken in the given order while their nodes fit: a document that does not fit is
    skipped, the next one may. The cost of a document is itself, the surroundings nobody has
    brought yet and the task keys that become nodes with it (the same rule as `assemble`)."""
    used = 0
    seen: set[str] = set()
    mentions: dict[str, int] = {}
    pinned: set[str] = set()
    chosen: list[Doc] = []
    for doc in docs:
        fresh = {node_id for node_id, _, _ in doc.env} - seen
        became = sum(
            1
            for ref in doc.refs
            if not (mentions.get(ref, 0) >= 2 or ref in pinned)
            and (mentions.get(ref, 0) + 1 >= 2 or ref in pinned | doc.pinned)
        )
        if used + 1 + len(fresh) + became > max_nodes:
            continue
        used += 1 + len(fresh) + became
        seen |= fresh
        pinned |= doc.pinned
        for ref in doc.refs:
            mentions[ref] = mentions.get(ref, 0) + 1
        chosen.append(doc)
    return chosen, len(chosen) < len(docs)


def _output(nodes: dict[str, dict], edges: set[Edge], extra: list[dict[str, Any]]) -> tuple:
    node_list = sorted(nodes.values(), key=lambda n: (NODE_TYPES.index(n["type"]), n["id"]))
    edge_list = [{"source": s, "target": t, "type": kind} for s, t, kind in edges] + extra
    edge_list.sort(key=lambda e: (EDGE_TYPES.index(e["type"]), e["source"], e["target"]))
    return node_list, edge_list


def _counts(
    nodes: list[dict], edges: list[dict], docs: list[Doc], total: int, skipped: int
) -> dict:
    return {
        "nodes": len(nodes),
        "edges": len(edges),
        "node_types": {t: sum(1 for n in nodes if n["type"] == t) for t in NODE_TYPES},
        "edge_types": {t: sum(1 for e in edges if e["type"] == t) for t in EDGE_TYPES},
        "documents": len(docs),
        "documents_total": total,
        "skipped": skipped,
        "dropped": sum(doc.dropped for doc in docs),  # tags and task keys over the caps
    }


def build_graph(
    store: Store | None = None,
    *,
    project: str | None = None,
    namespace: str | None = None,
    similar: bool = True,
    max_nodes: int = DEFAULT_MAX_NODES,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The graph as a JSON-ready dict. Raises ValueError and StateError on bad arguments."""
    if not isinstance(max_nodes, int) or isinstance(max_nodes, bool):
        raise ValueError("max_nodes: целое число")
    if not 1 <= max_nodes <= MAX_NODES_LIMIT:
        raise ValueError(f"max_nodes: целое от 1 до {MAX_NODES_LIMIT}")
    if namespace is not None:
        check_namespace(namespace)
    store = store or Store()
    docs, skipped = load_docs(store)
    docs = select(docs, project, namespace)
    total = len(docs)
    docs, truncated = fit(docs, max_nodes)
    extra: list[dict[str, Any]] = []
    state = "off"  # also when there are fewer than two documents: nobody to be near, no request
    if similar and len(docs) >= 2:
        extra, state = graph_similar.similar_edges(store.root, docs)
    nodes, edges = assemble(docs)
    node_list, edge_list = _output(nodes, edges, extra)
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "generated": stamp,
        "mode": "semantic" if state == "full" else "plain",
        "truncated": truncated,
        "similar": state,
        "counts": _counts(node_list, edge_list, docs, total, skipped),
        "nodes": node_list,
        "edges": edge_list,
    }
