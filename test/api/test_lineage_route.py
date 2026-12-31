"""``GET /terminals/{terminal_id}/lineage`` over trees the real launch path recorded (#1667).

Each agent here is created by the real ``terminal_service.create_terminal`` (tmux,
provider and FIFO mocked, real SQLite), through the replay harness of
``test_spawn_edges_paths.py``. So the route is checked against the edges the
resolver actually writes, not against rows a test wrote by hand. Edge cases of
the walk itself are in ``test/services/test_lineage_service.py``.
"""

from __future__ import annotations

from test.api.test_spawn_edges_paths import (  # noqa: F401  # pytest fixtures, injected by name
    api_client,
    replay,
)
from typing import Any, Dict, List, Optional, Tuple

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import lineage_service


def _launch_of(terminal_id: str) -> int:
    record = database.get_launch_record(terminal_id)
    assert record is not None
    return int(record["id"])


def _shape(body: Dict[str, Any]) -> List[Tuple[str, Optional[str], int, Optional[str]]]:
    return [
        (node["id"], node["parent_id"], node["level"], node["primitive"]) for node in body["nodes"]
    ]


async def _team(replay):
    """A supervisor with a handoff worker and an assign helper; the worker assigns a child."""
    # Wide tool lists, so the delegation ceiling check of a bounded child has nothing
    # to refuse (as in ``test_spawn_edges_paths._supervisor``).
    sup = await replay(
        {"new_session": True, "spawn_primitive": "operator_launch", "allowed_tools": ["*"]}
    )
    worker = await replay(
        {
            "session_name": sup.session_name,
            "caller_id": sup.id,
            "spawn_primitive": "handoff",
            "allowed_tools": ["*"],
        }
    )
    helper = await replay(
        {"session_name": sup.session_name, "caller_id": sup.id, "spawn_primitive": "assign"}
    )
    child = await replay(
        {"session_name": sup.session_name, "caller_id": worker.id, "spawn_primitive": "assign"}
    )
    return sup, worker, helper, child


class TestLineageRoute:
    @pytest.mark.asyncio
    async def test_a_worker_sees_its_supervisor_and_its_child_not_its_sibling(
        self, replay, api_client
    ):
        sup, worker, helper, child = await _team(replay)

        resp = api_client.get(f"/terminals/{worker.id}/lineage")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        sup_id, worker_id, child_id = (f"launch:{_launch_of(t.id)}" for t in (sup, worker, child))
        assert body["root"] == worker_id
        assert body["truncated"] is False
        assert _shape(body) == [
            (sup_id, None, -1, "operator_launch"),
            (worker_id, sup_id, 0, "handoff"),
            (child_id, worker_id, 1, "assign"),
        ]
        assert f"launch:{_launch_of(helper.id)}" not in {node["id"] for node in body["nodes"]}
        by_terminal = {node["terminal_id"]: node for node in body["nodes"]}
        assert by_terminal[worker.id]["parent_source"] == "caller"
        assert (by_terminal[sup.id]["root_reason"], by_terminal[worker.id]["root_reason"]) == (
            "operator",
            None,
        )
        assert all(node["alive"] is True for node in body["nodes"])

    @pytest.mark.asyncio
    async def test_the_route_returns_what_the_walk_returns(self, replay, api_client):
        _, worker, _, _ = await _team(replay)
        params = {"up": "false", "depth": "1"}
        resp = api_client.get(f"/terminals/{worker.id}/lineage", params=params)
        assert resp.status_code == 200, resp.text
        assert resp.json() == lineage_service.walk_lineage(worker.id, up=False, depth=1)
        assert [node["level"] for node in resp.json()["nodes"]] == [0, 1]

    @pytest.mark.asyncio
    async def test_a_step_of_an_operator_started_run_hangs_under_the_run(self, replay, api_client):
        env = {"CAO_WORKFLOW_RUN_ID": "run-11", "CAO_WORKFLOW_STEP_ID": "s"}
        step = await replay(
            {"new_session": True, "env_vars": env, "spawn_primitive": "workflow_step"}
        )

        body = api_client.get(f"/terminals/{step.id}/lineage").json()

        step_id = f"launch:{_launch_of(step.id)}"
        assert _shape(body) == [
            ("run:run-11", None, -1, None),
            (step_id, "run:run-11", 0, "workflow_step"),
        ]
        assert (body["nodes"][0]["kind"], body["nodes"][0]["run_id"]) == ("run", "run-11")

    @pytest.mark.asyncio
    async def test_a_step_started_by_an_agent_hangs_under_that_agent(self, replay, api_client):
        sup = await replay(
            {"new_session": True, "spawn_primitive": "operator_launch", "allowed_tools": ["*"]}
        )
        env = {"CAO_WORKFLOW_RUN_ID": "run-12", "CAO_WORKFLOW_STEP_ID": "s"}
        step = await replay(
            {
                "new_session": True,
                "env_vars": env,
                "delegating_terminal_id": sup.id,
                "spawn_primitive": "workflow_step",
            }
        )

        body = api_client.get(f"/terminals/{sup.id}/lineage").json()

        node = {n["terminal_id"]: n for n in body["nodes"]}[step.id]
        assert (node["parent_id"], node["parent_source"], node["run_id"]) == (
            f"launch:{_launch_of(sup.id)}",
            "delegating",
            "run-12",
        )

    @pytest.mark.asyncio
    async def test_an_ended_worker_still_shows_its_team(self, replay, api_client):
        _, worker, _, child = await _team(replay)
        database.delete_terminal(worker.id, end_reason="deleted")

        body = api_client.get(f"/terminals/{worker.id}/lineage").json()

        nodes = {node["terminal_id"]: node for node in body["nodes"]}
        assert nodes[worker.id]["alive"] is False
        assert nodes[worker.id]["end_reason"] == "deleted"
        assert nodes[child.id]["alive"] is True

    def test_a_terminal_with_no_launch_is_404(self, api_client, isolated_memory_db):
        resp = api_client.get("/terminals/deadbeef/lineage")
        assert resp.status_code == 404
        assert "deadbeef" in resp.json()["detail"]

    def test_a_read_failure_is_500_never_404(self, api_client, isolated_memory_db, monkeypatch):
        def unreadable(*_args, **_kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(database, "get_newest_open_launch_ids", unreadable)
        resp = api_client.get("/terminals/deadbeef/lineage")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to read lineage: database is locked"

    @pytest.mark.parametrize(
        "path",
        [
            "/terminals/deadbeef/lineage?depth=0",
            f"/terminals/deadbeef/lineage?depth={lineage_service.MAX_DEPTH + 1}",
            "/terminals/not-an-id/lineage",
        ],
    )
    def test_bad_input_is_422(self, api_client, isolated_memory_db, path):
        assert api_client.get(path).status_code == 422
