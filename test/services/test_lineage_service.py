"""``lineage_service.walk_lineage`` over rows written by the real writers (issue #1667).

Rows go through ``database.create_terminal``, ``database.create_launch_record`` and
``database.get_spawn_parent_info``, the calls a launch makes, so each test sets up
exactly the edge it is about: a reused terminal id, a pruned parent edge, a parent with
no open launch. ``test/api/test_lineage_route.py`` builds trees through the full launch
path instead.
"""

from __future__ import annotations

import itertools
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import (
    SPAWN_PRIMITIVES,
    SpawnEdgeInput,
    SpawnEdgeModel,
)
from cli_agent_orchestrator.services import data_foundation, lineage_service
from cli_agent_orchestrator.services.lineage_service import (
    NODE_KEYS,
    LineageNotFound,
    walk_lineage,
)


class _Team:
    """Records terminals, launches and edges the way a launch does."""

    def __init__(self) -> None:
        self._ids: Iterator[str] = (f"{n:08x}" for n in itertools.count(1))

    def launch(
        self,
        terminal_id: Optional[str] = None,
        *,
        parent: Optional[str] = None,
        primitive: Optional[str] = None,
        run_id: Optional[str] = None,
        root_reason: str = "operator",
        edge: bool = True,
        row: bool = True,
    ) -> Tuple[str, int]:
        """One launch. ``parent`` is a terminal id, resolved to its newest open launch.

        With no ``parent`` and no ``run_id`` the launch is a root, for ``root_reason``.
        """
        terminal_id = terminal_id or next(self._ids)
        if row:
            database.create_terminal(terminal_id, "cao-team", f"w-{terminal_id}", "kiro_cli")
        spawn_edge = None
        if edge:
            reason: Optional[str] = None
            if parent is not None:
                source = "caller"
                parent_launch_id = database.get_spawn_parent_info(parent).launch_id
            elif run_id is not None:
                source, parent_launch_id = "workflow_run", None
            else:
                source, reason, parent_launch_id = "root", root_reason, None
            spawn_edge = SpawnEdgeInput(
                primitive=primitive or ("handoff" if parent else "operator_launch"),
                parent_source=source,
                parent_terminal_id=parent,
                parent_launch_id=parent_launch_id,
                root_reason=reason,
                run_id=run_id,
                trace_id="trace",
                span_id=f"span-{terminal_id}",
                parent_span_id=None,
            )
        launch_id = database.create_launch_record(
            terminal_id,
            "cao-team",
            "kiro_cli",
            "developer",
            "installed",
            None,
            None,
            spawn_edge=spawn_edge,
        )
        assert launch_id is not None
        return terminal_id, launch_id

    @staticmethod
    def end(terminal_id: str) -> None:
        """Tear the agent down: its row goes and its newest open launch ends."""
        database.delete_terminal(terminal_id, end_reason="deleted")


@pytest.fixture
def team(isolated_memory_db) -> _Team:
    return _Team()


def _by_id(result: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {node["id"]: node for node in result["nodes"]}


def _shape(result: Dict[str, Any]) -> List[Tuple[str, Optional[str], int]]:
    return [(node["id"], node["parent_id"], node["level"]) for node in result["nodes"]]


def _set_edge(launch_id: int, **values: Any) -> None:
    with database.SessionLocal() as db:
        db.query(SpawnEdgeModel).filter(SpawnEdgeModel.launch_id == launch_id).update(values)
        db.commit()


def _drop_edge(launch_id: int) -> None:
    with database.SessionLocal() as db:
        db.query(SpawnEdgeModel).filter(SpawnEdgeModel.launch_id == launch_id).delete()
        db.commit()


class TestTree:
    def test_up_and_down_from_a_worker_leaves_out_its_sibling(self, team):
        sup, sup_launch = team.launch()
        worker, worker_launch = team.launch(parent=sup, primitive="handoff")
        _, helper_launch = team.launch(parent=sup, primitive="assign")
        _, grandchild_launch = team.launch(parent=worker, primitive="assign")

        result = walk_lineage(worker)

        assert result["root"] == f"launch:{worker_launch}"
        assert result["truncated"] is False
        assert _shape(result) == [
            (f"launch:{sup_launch}", None, -1),
            (f"launch:{worker_launch}", f"launch:{sup_launch}", 0),
            (f"launch:{grandchild_launch}", f"launch:{worker_launch}", 1),
        ]
        assert f"launch:{helper_launch}" not in _by_id(result)
        nodes = _by_id(result)
        assert nodes[f"launch:{worker_launch}"]["primitive"] == "handoff"
        assert nodes[f"launch:{grandchild_launch}"]["primitive"] == "assign"
        assert nodes[f"launch:{sup_launch}"]["primitive"] == "operator_launch"
        assert all(node["kind"] == "launch" and node["alive"] for node in result["nodes"])

    def test_down_only_returns_one_branch_two_layers_deep_and_not_its_sibling(self, team):
        """The #1669 case: pause or cancel a branch two layers down."""
        sup, _ = team.launch()
        branch, branch_launch = team.launch(parent=sup)
        sibling, sibling_launch = team.launch(parent=sup)
        leaf_parent, leaf_parent_launch = team.launch(parent=branch)
        _, leaf_launch = team.launch(parent=leaf_parent)
        _, sibling_child_launch = team.launch(parent=sibling)

        result = walk_lineage(branch, up=False)

        assert _shape(result) == [
            (f"launch:{branch_launch}", None, 0),
            (f"launch:{leaf_parent_launch}", f"launch:{branch_launch}", 1),
            (f"launch:{leaf_launch}", f"launch:{leaf_parent_launch}", 2),
        ]
        ids = set(_by_id(result))
        assert f"launch:{sibling_launch}" not in ids
        assert f"launch:{sibling_child_launch}" not in ids

    def test_every_node_has_the_same_keys_and_is_json(self, team):
        sup, _ = team.launch()
        team.launch(parent=sup)
        result = walk_lineage(sup)
        assert all(tuple(node) == NODE_KEYS for node in result["nodes"])
        assert json.loads(json.dumps(result)) == result
        root = _by_id(result)[result["root"]]
        assert isinstance(root["started_at"], str)
        assert root["ended_at"] is None
        assert (root["target_name"], root["provider"], root["session_name"]) == (
            "developer",
            "kiro_cli",
            "cao-team",
        )
        child = result["nodes"][1]
        assert (root["root_reason"], child["root_reason"]) == ("operator", None)

    def test_a_root_whose_parent_was_never_recorded_says_so(self, team):
        """A handoff root with ``root_reason`` ``unknown`` is not an operator launch."""
        terminal_id, launch = team.launch(primitive="handoff", root_reason="unknown")
        worker = _by_id(walk_lineage(terminal_id))[f"launch:{launch}"]
        assert (worker["parent_id"], worker["parent_source"], worker["root_reason"]) == (
            None,
            "root",
            "unknown",
        )

    def test_neither_direction_returns_the_root_alone(self, team):
        sup, sup_launch = team.launch()
        worker, worker_launch = team.launch(parent=sup)
        team.launch(parent=worker)
        result = walk_lineage(worker, up=False, down=False)
        assert _shape(result) == [(f"launch:{worker_launch}", None, 0)]

    def test_every_primitive_is_walked(self, team):
        sup, sup_launch = team.launch()
        for primitive in SPAWN_PRIMITIVES:
            team.launch(parent=sup, primitive=primitive)
        children = [node for node in walk_lineage(sup)["nodes"] if node["level"] == 1]
        assert sorted(node["primitive"] for node in children) == sorted(SPAWN_PRIMITIVES)
        assert {node["parent_id"] for node in children} == {f"launch:{sup_launch}"}


class TestLaunchIdentity:
    """Point a: nodes are launches, never terminal ids."""

    def test_a_reused_terminal_id_keeps_its_old_children_on_the_old_launch(self, team):
        parent, old_launch = team.launch()
        old_child, old_child_launch = team.launch(parent=parent)
        team.end(parent)
        _, new_launch = team.launch(parent)  # a later agent gets the same id
        _, new_child_launch = team.launch(parent=parent)

        from_parent = walk_lineage(parent)
        assert from_parent["root"] == f"launch:{new_launch}"
        assert _shape(from_parent) == [
            (f"launch:{new_launch}", None, 0),
            (f"launch:{new_child_launch}", f"launch:{new_launch}", 1),
        ]

        from_old_child = _by_id(walk_lineage(old_child))
        old = from_old_child[f"launch:{old_launch}"]
        assert from_old_child[f"launch:{old_child_launch}"]["parent_id"] == old["id"]
        assert f"launch:{new_launch}" not in from_old_child
        # The terminal row exists again, but it belongs to the new launch.
        assert old["alive"] is False
        assert old["end_reason"] == "deleted"

    def test_alive_needs_the_newest_open_launch_of_its_terminal_id(self, team):
        parent, first_launch = team.launch()
        child, _ = team.launch(parent=parent)
        # A second launch under the same id while the first was never ended.
        _, second_launch = team.launch(parent, row=False)

        first = _by_id(walk_lineage(child))[f"launch:{first_launch}"]
        assert (first["ended_at"], first["alive"]) == (None, False)

        from_parent = walk_lineage(parent)
        assert from_parent["root"] == f"launch:{second_launch}"
        assert [node["id"] for node in from_parent["nodes"]] == [f"launch:{second_launch}"]
        assert from_parent["nodes"][0]["alive"] is True

    def test_an_open_launch_whose_terminal_row_is_gone_is_not_alive(self, team):
        parent, parent_launch = team.launch()
        team.launch(parent=parent)
        with database.SessionLocal() as db:  # the row went without a teardown stamp
            db.query(database.TerminalModel).filter(database.TerminalModel.id == parent).delete()
            db.commit()
        root = _by_id(walk_lineage(parent))[f"launch:{parent_launch}"]
        assert (root["ended_at"], root["alive"]) == (None, False)

    def test_an_ended_agent_still_shows_its_team(self, team):
        parent, parent_launch = team.launch()
        _, child_launch = team.launch(parent=parent)
        team.end(parent)

        result = walk_lineage(parent)

        assert result["root"] == f"launch:{parent_launch}"
        nodes = _by_id(result)
        assert nodes[f"launch:{parent_launch}"]["alive"] is False
        assert nodes[f"launch:{parent_launch}"]["ended_at"] is not None
        assert nodes[f"launch:{child_launch}"]["alive"] is True

    def test_a_terminal_id_with_no_launch_is_not_found(self, team):
        database.create_terminal("0000beef", "cao-team", "w", "kiro_cli")
        with pytest.raises(LineageNotFound):
            walk_lineage("0000beef")
        with pytest.raises(LineageNotFound):
            walk_lineage("deadbeef")


class TestUnresolvedParents:
    """Point b: a parent terminal with no recorded launch is a node of its own."""

    def test_a_parent_with_no_open_launch_is_unknown(self, team):
        parent, _ = team.launch()
        database.finalize_launch_records([parent], "deleted")  # the row stays, the launch ends
        child, child_launch = team.launch(parent=parent)
        _, later_launch = team.launch(parent, row=False)

        result = walk_lineage(child)
        assert _shape(result) == [
            (f"unresolved:terminal:{parent}", None, -1),
            (f"launch:{child_launch}", f"unresolved:terminal:{parent}", 0),
        ]
        stub = result["nodes"][0]
        assert (stub["kind"], stub["reason"], stub["terminal_id"], stub["launch_id"]) == (
            "unresolved",
            "unknown",
            parent,
            None,
        )
        assert (stub["alive"], stub["primitive"]) == (None, None)
        # The child is never attached to the parent's later launch.
        assert f"launch:{child_launch}" not in _by_id(walk_lineage(parent))
        assert walk_lineage(parent)["root"] == f"launch:{later_launch}"


class TestLaunchesWithNoEdge:
    """A launch whose own edge is gone is still that launch, with ``has_edge`` false."""

    def test_a_parent_whose_edge_is_gone_is_still_that_launch_and_the_walk_stops(self, team):
        """An edge pruned before retention kept parents, or one whose insert failed."""
        top, _ = team.launch()
        parent, parent_launch = team.launch(parent=top)
        child, child_launch = team.launch(parent=parent)
        _drop_edge(parent_launch)

        result = walk_lineage(child)

        assert _shape(result) == [
            (f"launch:{parent_launch}", None, -1),
            (f"launch:{child_launch}", f"launch:{parent_launch}", 0),
        ]
        node = result["nodes"][0]
        assert (node["kind"], node["has_edge"], node["terminal_id"], node["alive"]) == (
            "launch",
            False,
            parent,
            True,
        )
        assert (node["primitive"], node["target_name"]) == (None, "developer")
        assert result["truncated"] is False

    def test_a_launch_recorded_before_spawn_edges_has_one_id_from_either_side(self, team):
        parent, parent_launch = team.launch(edge=False)
        child, child_launch = team.launch(parent=parent)

        from_child = _by_id(walk_lineage(child))[f"launch:{parent_launch}"]
        from_parent = walk_lineage(parent)
        root = _by_id(from_parent)[from_parent["root"]]

        assert from_parent["root"] == f"launch:{parent_launch}"
        for node in (from_child, root):
            assert (node["kind"], node["has_edge"], node["parent_id"], node["alive"]) == (
                "launch",
                False,
                None,
                True,
            )
        assert _shape(from_parent)[1] == (f"launch:{child_launch}", f"launch:{parent_launch}", 1)

    def test_a_parent_launch_with_no_record_keeps_the_terminal_its_child_names(self, team):
        """Launch records are never deleted. If one is gone anyway, keep what the child knows."""
        parent, parent_launch = team.launch()
        child, _ = team.launch(parent=parent)
        _drop_edge(parent_launch)
        with database.SessionLocal() as db:
            db.query(database.LaunchRecordModel).filter(
                database.LaunchRecordModel.id == parent_launch
            ).delete()
            db.commit()

        node = _by_id(walk_lineage(child))[f"launch:{parent_launch}"]

        assert (node["terminal_id"], node["has_edge"], node["alive"], node["target_name"]) == (
            parent,
            False,
            False,
            None,
        )


class TestRetention:
    def test_a_walk_down_after_a_prune_still_reaches_a_live_grandchild(self, team):
        """The review case on #2145: an ended middle launch past retention, a live leaf."""
        sup, sup_launch = team.launch()
        middle, middle_launch = team.launch(parent=sup)
        _, leaf_launch = team.launch(parent=middle)
        team.end(middle)
        old = datetime.now(timezone.utc) - timedelta(days=120)
        with database.SessionLocal() as db:
            db.query(SpawnEdgeModel).update({"created_at": old})
            db.commit()

        assert data_foundation.prune_expired_spawn_edges() == 0
        result = walk_lineage(sup, up=False)

        assert _shape(result) == [
            (f"launch:{sup_launch}", None, 0),
            (f"launch:{middle_launch}", f"launch:{sup_launch}", 1),
            (f"launch:{leaf_launch}", f"launch:{middle_launch}", 2),
        ]
        assert [node["alive"] for node in result["nodes"]] == [True, False, True]
        assert result["truncated"] is False


class TestChunkedReads:
    def test_reads_split_into_small_chunks_give_the_same_walk(self, team, monkeypatch):
        """``IN`` lists are split for old SQLite builds; the walk must not change."""
        sup, _ = team.launch()
        children = [team.launch(parent=sup)[0] for _ in range(5)]
        for child in children[:2]:
            team.launch(parent=child)
        whole = walk_lineage(sup)

        monkeypatch.setattr(database, "_IN_CHUNK", 2)

        assert walk_lineage(sup) == whole
        assert len(whole["nodes"]) == 8


class TestRunNodes:
    """Point d: a step of an operator-started run hangs under the run."""

    def test_a_step_with_no_parent_terminal_hangs_under_its_run(self, team):
        step, step_launch = team.launch(primitive="workflow_step", run_id="run-7")
        _, child_launch = team.launch(parent=step)

        result = walk_lineage(step)

        assert _shape(result) == [
            ("run:run-7", None, -1),
            (f"launch:{step_launch}", "run:run-7", 0),
            (f"launch:{child_launch}", f"launch:{step_launch}", 1),
        ]
        run = result["nodes"][0]
        assert (run["kind"], run["run_id"], run["launch_id"], run["alive"]) == (
            "run",
            "run-7",
            None,
            None,
        )
        assert _by_id(result)[f"launch:{step_launch}"]["run_id"] == "run-7"

    def test_a_step_with_a_parent_terminal_hangs_under_that_terminal(self, team):
        sup, sup_launch = team.launch()
        _, step_launch = team.launch(parent=sup, primitive="workflow_step", run_id="run-8")
        nodes = _by_id(walk_lineage(sup))
        assert nodes[f"launch:{step_launch}"]["parent_id"] == f"launch:{sup_launch}"
        assert nodes[f"launch:{step_launch}"]["run_id"] == "run-8"
        assert "run:run-8" not in nodes


class TestLimits:
    def _chain(self, team, length: int) -> List[Tuple[str, int]]:
        chain = [team.launch()]
        for _ in range(length):
            chain.append(team.launch(parent=chain[-1][0]))
        return chain

    def test_depth_limits_each_direction_and_sets_truncated(self, team):
        chain = self._chain(team, 4)
        top, bottom = chain[0][0], chain[-1][0]

        down = walk_lineage(top, up=False, depth=2)
        assert [node["level"] for node in down["nodes"]] == [0, 1, 2]
        assert down["truncated"] is True
        assert walk_lineage(top, up=False, depth=4)["truncated"] is False

        up = walk_lineage(bottom, down=False, depth=2)
        assert [node["level"] for node in up["nodes"]] == [-2, -1, 0]
        assert up["nodes"][0]["parent_id"] is None
        assert up["truncated"] is True
        assert walk_lineage(bottom, down=False, depth=4)["truncated"] is False

    def test_the_node_cap_sets_truncated(self, team, monkeypatch):
        sup, _ = team.launch()
        for _ in range(4):
            team.launch(parent=sup)
        monkeypatch.setattr(lineage_service, "MAX_NODES", 3)

        result = walk_lineage(sup)

        assert len(result["nodes"]) == 3
        assert result["truncated"] is True

    @pytest.mark.parametrize("depth", [0, -1, lineage_service.MAX_DEPTH + 1])
    def test_depth_outside_the_range_is_refused(self, team, depth):
        sup, _ = team.launch()
        with pytest.raises(ValueError):
            walk_lineage(sup, depth=depth)

    def test_a_cycle_in_bad_rows_ends_the_walk(self, team):
        a, a_launch = team.launch()
        b, b_launch = team.launch(parent=a)
        _set_edge(a_launch, parent_terminal_id=b, parent_launch_id=b_launch, parent_source="caller")

        for start in (a, b):
            result = walk_lineage(start)
            ids = [node["id"] for node in result["nodes"]]
            assert sorted(ids) == sorted([f"launch:{a_launch}", f"launch:{b_launch}"])
