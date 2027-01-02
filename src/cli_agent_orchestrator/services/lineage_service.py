"""One agent's recorded lineage, as a graph (issue #1667, P0-1).

Every launch writes one ``spawn_edges`` row (Data Foundation P0): which launch
started it, and how. ``walk_lineage`` reads those rows back from one agent, up
through the launches that started it and down through the launches it started.
``GET /terminals/{terminal_id}/lineage`` returns its result, and in-process
callers such as the subtree controls of #1669 call it directly.

The rules are the ones agreed on #1667:

- A node is a launch (``launch_records.id``), never a terminal id. A later agent
  can reuse a terminal id, so a child is matched on its parent's launch and is
  never attached to another launch of the same terminal id.
- ``alive`` is true only for an open launch whose terminal row names it by
  ``launch_uid``. A terminal row without a launch UID uses its newest open launch.
- A launch with no edge of its own (pruned by retention, or recorded before
  ``spawn_edges`` existed) is still that launch, with ``has_edge`` false, so one
  launch has one id from every starting point. Its own parent is not known, so
  the walk up stops there.
- A parent terminal that the child's edge names without a launch is an
  ``unresolved`` node with ``reason`` ``unknown``, and the walk up stops there.
  The parent had no open launch when the child was created. Its terminal id can
  have other launches, before or after.
- A launch whose parent is a workflow run (``parent_source`` ``workflow_run``)
  hangs under a ``run`` node for that run.
- Every primitive in ``SPAWN_PRIMITIVES`` is walked the same way.

Content-free, like the rows it reads: ids, labels and times only.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from cli_agent_orchestrator.clients import database

#: Levels walked in each direction when the caller does not say.
DEFAULT_DEPTH = 10
#: The most levels one call walks in each direction.
MAX_DEPTH = 25
#: The most nodes one call returns. A walk that reaches it stops and sets ``truncated``.
MAX_NODES = 1000

#: Every node carries these keys; a key that does not apply to its kind is ``None``.
NODE_KEYS = (
    "id",
    "parent_id",
    "level",
    "kind",
    "launch_id",
    "launch_uid",
    "terminal_id",
    "run_id",
    "primitive",
    "parent_source",
    "root_reason",
    "session_name",
    "target_name",
    "provider",
    "alive",
    "has_edge",
    "started_at",
    "start_confirmed_at",
    "ended_at",
    "end_reason",
    "reason",
)


class LineageNotFound(LookupError):
    """The terminal id has no launch record, so it has no lineage to walk."""


def walk_lineage(
    terminal_id: str,
    *,
    up: bool = True,
    down: bool = True,
    depth: int = DEFAULT_DEPTH,
) -> Dict[str, Any]:
    """Walk one agent's lineage. Returns ``{"root", "nodes", "truncated"}``. May raise.

    The root is the open launch named by the terminal row. If the named launch
    has ended, use the newest recorded launch for that terminal id, regardless
    of any older open launches. With no row or no launch UID, use the newest
    open launch. If the lookup yields no launch, use the newest recorded launch.

    ``up`` adds the parent, its parent and so on. ``down`` adds the children,
    their children and so on. Each goes at most ``depth`` levels. Siblings are
    never included. ``truncated`` is true when ``depth`` or ``MAX_NODES`` left out
    a node that exists, so a caller that must act on a whole branch can refuse
    instead of acting on part of one.

    Every node has the keys in ``NODE_KEYS``. ``kind`` is ``launch``, ``run`` or
    ``unresolved``. ``level`` is 0 at the root, 1 for its children and -1 for its
    parent. ``parent_id`` names a node in the same result, or is ``None``. Nodes
    are ordered by level, then by launch. Times are ISO 8601 strings, so the
    result is the route's JSON as it is.

    Raises ``LineageNotFound`` when the terminal id has no launch record, and
    ``ValueError`` when ``depth`` is outside 1 to ``MAX_DEPTH``.
    """
    if not 1 <= depth <= MAX_DEPTH:
        raise ValueError(f"depth must be between 1 and {MAX_DEPTH}, got {depth}")
    root = _root_launch(terminal_id)
    walk = _Walk()
    walk.add(root, 0, database.get_spawn_edges_for_launches([root]).get(root))
    if up:
        _walk_up(walk, root, depth)
    if down:
        _walk_down(walk, terminal_id, root, depth)
    return {
        "root": _launch_node_id(root),
        "nodes": _nodes(walk),
        "truncated": walk.truncated,
    }


class _Walk:
    """The launches reached so far, with their levels, parents and edges."""

    def __init__(self) -> None:
        self.levels: Dict[int, int] = {}
        self.parents: Dict[int, Optional[str]] = {}
        self.edges: Dict[int, Optional[Dict[str, Any]]] = {}
        #: The terminal id a child's edge names for a parent launch, used only when
        #: neither the launch record nor the launch's own edge says it.
        self.terminal_hints: Dict[int, Optional[str]] = {}
        #: ``run`` and ``unresolved`` nodes, keyed on their id.
        self.others: Dict[str, Dict[str, Any]] = {}
        self.truncated = False

    def add(
        self,
        launch_id: int,
        level: int,
        edge: Optional[Dict[str, Any]],
        terminal_hint: Optional[str] = None,
    ) -> None:
        self.levels[launch_id] = level
        self.parents.setdefault(launch_id, None)
        self.edges[launch_id] = edge
        self.terminal_hints[launch_id] = terminal_hint

    def add_other(self, child: int, node: Dict[str, Any]) -> None:
        self.others[node["id"]] = node
        self.parents[child] = node["id"]

    def size(self) -> int:
        return len(self.levels) + len(self.others)


def _root_launch(terminal_id: str) -> int:
    open_launch = database.get_newest_open_launch_ids([terminal_id]).get(terminal_id)
    if open_launch is not None:
        return open_launch
    newest = database.get_launch_record(terminal_id)
    if newest is None:
        raise LineageNotFound(terminal_id)
    return int(newest["id"])


def _parent_of(edge: Optional[Dict[str, Any]]) -> Optional[Tuple[str, Any]]:
    """What an edge names as its parent: a launch, a terminal with no launch, a run, or nothing."""
    if edge is None:
        return None
    if edge["parent_launch_id"] is not None:
        return ("launch", int(edge["parent_launch_id"]))
    if edge["parent_terminal_id"] is not None:
        return ("terminal", str(edge["parent_terminal_id"]))
    if edge["parent_source"] == "workflow_run" and edge["run_id"]:
        return ("run", str(edge["run_id"]))
    return None


def _walk_up(walk: _Walk, root: int, depth: int) -> None:
    current = root
    for level in range(-1, -depth - 1, -1):
        edge = walk.edges[current]
        parent = _parent_of(edge)
        if parent is None:
            return
        kind, key = parent
        if kind == "run":
            walk.add_other(current, _other_node("run", level, run_id=key))
            return
        if kind == "terminal":
            walk.add_other(
                current, _other_node("unresolved", level, terminal_id=key, reason="unknown")
            )
            return
        if key in walk.levels:
            # Only bad data has a cycle; stop rather than link a node to itself.
            return
        parent_edge = database.get_spawn_edges_for_launches([key]).get(key)
        hint = None if edge is None else edge["parent_terminal_id"]
        walk.add(key, level, parent_edge, terminal_hint=hint)
        walk.parents[current] = _launch_node_id(key)
        if parent_edge is None:
            # Pruned, or recorded before spawn_edges existed: its own parent is not known.
            return
        current = key
    if _parent_of(walk.edges[current]) is not None:
        walk.truncated = True


def _walk_down(walk: _Walk, terminal_id: str, root: int, depth: int) -> None:
    frontier: List[Tuple[str, int]] = [(terminal_id, root)]
    for level in range(1, depth + 1):
        next_frontier: List[Tuple[str, int]] = []
        for edge in database.list_spawn_edge_children(frontier):
            child = int(edge["launch_id"])
            if child in walk.levels:
                continue
            if walk.size() >= MAX_NODES:
                walk.truncated = True
                return
            walk.add(child, level, edge)
            walk.parents[child] = _launch_node_id(int(edge["parent_launch_id"]))
            next_frontier.append((str(edge["terminal_id"]), child))
        if not next_frontier:
            return
        frontier = next_frontier
    if any(
        int(edge["launch_id"]) not in walk.levels
        for edge in database.list_spawn_edge_children(frontier)
    ):
        walk.truncated = True


def _nodes(walk: _Walk) -> List[Dict[str, Any]]:
    records = database.get_launch_records_by_ids(list(walk.levels))
    terminal_ids: Set[str] = {str(record["terminal_id"]) for record in records.values()}
    newest_open = database.get_newest_open_launch_ids(terminal_ids)
    existing = database.list_terminal_ids()
    nodes = [
        _launch_node(walk, launch_id, records.get(launch_id), newest_open, existing)
        for launch_id in walk.levels
    ]
    nodes.extend(walk.others.values())
    nodes.sort(key=lambda node: (node["level"], node["launch_id"] or 0, node["id"]))
    return nodes


def _launch_node(
    walk: _Walk,
    launch_id: int,
    record: Optional[Dict[str, Any]],
    newest_open: Dict[str, int],
    existing: Set[str],
) -> Dict[str, Any]:
    edge = walk.edges[launch_id]
    if record is not None:
        terminal_id: Optional[str] = str(record["terminal_id"])
    elif edge is not None:
        terminal_id = str(edge["terminal_id"])
    else:
        terminal_id = walk.terminal_hints.get(launch_id)
    alive = (
        record is not None
        and record["ended_at"] is None
        and terminal_id in existing
        and newest_open.get(str(terminal_id)) == launch_id
    )
    node = dict.fromkeys(NODE_KEYS)
    node.update(
        id=_launch_node_id(launch_id),
        parent_id=walk.parents.get(launch_id),
        level=walk.levels[launch_id],
        kind="launch",
        launch_id=launch_id,
        terminal_id=terminal_id,
        alive=alive,
        has_edge=edge is not None,
    )
    if edge is not None:
        node.update(
            run_id=edge["run_id"],
            primitive=edge["primitive"],
            parent_source=edge["parent_source"],
            root_reason=edge["root_reason"],
            session_name=edge["session_name"],
        )
    if record is not None:
        node.update(
            launch_uid=record["launch_uid"],
            session_name=record["session_name"],
            target_name=record["target_name"],
            provider=record["provider"],
            started_at=_iso(record["created_at"]),
            start_confirmed_at=_iso(record["start_confirmed_at"]),
            ended_at=_iso(record["ended_at"]),
            end_reason=record["end_reason"],
        )
    return node


def _other_node(kind: str, level: int, **values: Any) -> Dict[str, Any]:
    """A ``run`` node, keyed on its run id, or an ``unresolved`` one, keyed on its terminal id."""
    if kind == "run":
        node_id = f"run:{values['run_id']}"
    else:
        node_id = f"unresolved:terminal:{values['terminal_id']}"
    node = dict.fromkeys(NODE_KEYS)
    node.update(values, id=node_id, level=level, kind=kind)
    return node


def _launch_node_id(launch_id: int) -> str:
    return f"launch:{launch_id}"


def _iso(value: Optional[datetime]) -> Optional[str]:
    return None if value is None else value.isoformat()
