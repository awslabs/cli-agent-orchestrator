"""The tasks-on MCP ``assign`` tool forwards ``task_id`` in both working-directory variants.

The variant and the tasks switch are chosen at import time, so each case runs in a
subprocess with its own ``CAO_HOME_DIR`` settings. The tool is called through FastMCP
and the HTTP layer of the orchestration helper is mocked; the test asserts on the
POST body sent for ``/sessions/<name>/terminals``.
"""

import json
import os
import subprocess
import sys

import pytest

TASK_ID = "123e4567-e89b-42d3-a456-426614174000"

SCRIPT = """
import asyncio, json, sys
from unittest.mock import MagicMock, patch
from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.utils import orchestration

args = json.loads(sys.argv[1])
assert server.TASKS_ENABLED is True
metadata = MagicMock()
metadata.json.return_value = {
    "provider": "kiro_cli", "session_name": "cao-session", "allowed_tools": None,
}
created = MagicMock()
created.json.return_value = {"id": "worker-1", "provider": "kiro_cli"}
with (
    patch.object(orchestration, "_get_cleanup_nudge", return_value=""),
    patch.object(orchestration, "_resolve_child_allowed_tools", return_value=None),
    patch.object(orchestration, "_claim_ephemeral", return_value=None),
    patch.object(server, "_tool_denied_reason", return_value=None),
    patch.object(orchestration, "requests") as requests,
):
    requests.get.return_value = metadata
    requests.post.return_value = created
    result = asyncio.run(server.mcp.call_tool("assign", args))
    posts = [
        {"url": c.args[0], "json": c.kwargs.get("json")}
        for c in requests.post.call_args_list
    ]
print(json.dumps({"posts": posts, "variant_wd": server.ENABLE_WORKING_DIRECTORY}))
"""


def run_assign(tmp_path, *, working_directory_variant, arguments):
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": True}}))
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT, json.dumps(arguments)],
        env={
            **os.environ,
            "CAO_HOME_DIR": str(home),
            "CAO_TERMINAL_ID": "a1b2c3d4",
            "CAO_ENABLE_WORKING_DIRECTORY": "true" if working_directory_variant else "false",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["variant_wd"] is working_directory_variant
    terminal_posts = [
        p for p in out["posts"] if p["url"].endswith("/sessions/cao-session/terminals")
    ]
    assert len(terminal_posts) == 1, out["posts"]
    return terminal_posts[0]["json"]


@pytest.mark.parametrize("working_directory_variant", [True, False])
def test_tasks_on_assign_forwards_task_id_in_post_body(tmp_path, working_directory_variant):
    arguments = {"agent_profile": "developer", "message": "Do work", "task_id": TASK_ID}
    if working_directory_variant:
        arguments["working_directory"] = "/repo"
    body = run_assign(
        tmp_path, working_directory_variant=working_directory_variant, arguments=arguments
    )
    assert body["task_id"] == TASK_ID


@pytest.mark.parametrize("working_directory_variant", [True, False])
def test_tasks_on_assign_without_task_id_sends_no_task_link(tmp_path, working_directory_variant):
    arguments = {"agent_profile": "developer", "message": "Do work"}
    if working_directory_variant:
        arguments["working_directory"] = "/repo"
    body = run_assign(
        tmp_path, working_directory_variant=working_directory_variant, arguments=arguments
    )
    assert body.get("task_id") is None
