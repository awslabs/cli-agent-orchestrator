"""A linked worker can always report its task status through the MCP tool gate.

``accept`` needs the worker status ``reported_done``, and only the task's assignee
may set it. The allowlist gate refuses every CAO tool to a bound caller without
``@cao-mcp-server`` unless the tool is a callback tool, so a worker with a
restricted tool list could never report and a ``person_accepted@1`` task could
never reach ``done``. With tasks enabled, ``task_report_status`` is a callback
tool. The tool's own rule is unchanged: only the assignee may set the status.

With tasks off the tool is not registered, and nothing the callback set feeds
changes: the gate exemption, the per-tool references and the Kiro install list
are the bytes they were before.

Each case runs in a subprocess, because the server reads ``tasks.enabled`` once
at import. The real ``server.mcp`` is driven through FastMCP dispatch, so the
call crosses the installed gate, and the tool's HTTP call is routed to the real
task routes on a hermetic database.
"""

import json
import os
import subprocess
import sys

import pytest

WORKER = "a1b2c3d4"
IMPOSTOR = "deadbeef"
OWNER = "0a0b0c0d"

SCENARIO = r"""
import asyncio, json, os, sys

caller, grant = sys.argv[1], sys.argv[2] == "grant"
os.environ["CAO_TERMINAL_ID"] = caller

from fastapi.testclient import TestClient
from fastmcp import Client

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.services import task_service

task_service.migrate()
task = task_service.create("work", "result", actor=OWNER, working_directory=sys.argv[3])
task_service.approve(
    task["id"], actor=OWNER, check={"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"}
)
task_service.assign(task["id"], actor=OWNER, assignee=WORKER)
before = task_service.get(task["id"])

api = TestClient(main.app, base_url="http://localhost")
main.get_terminal_metadata = lambda terminal_id: {"id": terminal_id}


def post(url, params=None, json=None, headers=None, timeout=None):
    assert url.startswith(server.API_BASE_URL), url
    response = api.post(url[len(server.API_BASE_URL):], params=params, json=json)
    response.ok = response.is_success  # the tool reads requests' ``ok``
    return response


server.requests.post = post
allowed = ["fs_read", "@cao-mcp-server"] if grant else ["fs_read"]
server._get_terminal_context_from_env = lambda: {
    "terminal_id": caller,
    "session_name": "cao-session",
    "provider": "codex",
    "agent_profile": "worker",
    "allowed_tools": allowed,
}


async def call():
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "task_report_status",
            {"task_id": task["id"], "worker_status": "reported_done"},
            raise_on_error=False,
        )
        if result.is_error:
            return {"gate_error": " ".join(getattr(c, "text", "") for c in result.content)}
        return {"tool": result.data}


outcome = asyncio.run(call())
after = task_service.get(task["id"])
print(json.dumps({
    "outcome": outcome,
    "unchanged": after == before,
    "worker_status": after.get("worker_status"),
}, default=str))
""".replace("OWNER", repr(OWNER)).replace("WORKER", repr(WORKER))


def _home(tmp_path, enabled):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    if enabled is not None:
        (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": enabled}}))
    return home


def _report(tmp_path, caller, grant):
    home = _home(tmp_path, True)
    workdir = tmp_path / "work"
    workdir.mkdir()
    script = tmp_path / "scenario.py"
    script.write_text(SCENARIO)
    env = {k: v for k, v in os.environ.items() if k != "CAO_TERMINAL_ID"}
    result = subprocess.run(
        [sys.executable, str(script), caller, "grant" if grant else "none", str(workdir)],
        env={**env, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_a_linked_worker_without_the_grant_reports_done(tmp_path):
    report = _report(tmp_path, WORKER, grant=False)

    assert "gate_error" not in report["outcome"], report["outcome"]
    assert report["outcome"]["tool"]["ok"] is True
    assert report["worker_status"] == "reported_done"


def test_a_linked_worker_with_the_grant_still_reports_done(tmp_path):
    report = _report(tmp_path, WORKER, grant=True)

    assert report["outcome"]["tool"]["ok"] is True
    assert report["worker_status"] == "reported_done"


@pytest.mark.parametrize("grant", [False, True], ids=["no_grant", "grant"])
def test_a_terminal_that_is_not_the_assignee_is_still_refused(tmp_path, grant):
    report = _report(tmp_path, IMPOSTOR, grant=grant)

    tool = report["outcome"].get("tool")
    assert tool is not None, report["outcome"]
    assert tool["ok"] is False
    assert tool["status_code"] == 403
    assert "only the assigned worker may report status" in tool["error"]
    assert report["unchanged"] is True


CALLBACK_SURFACE = r"""
import json
from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.utils import tool_mapping

print(json.dumps({
    "exempt": sorted(server.CALLBACK_EXEMPT_TOOLS),
    "exempt_is_callback_set": server.CALLBACK_EXEMPT_TOOLS is tool_mapping.CAO_CALLBACK_TOOLS,
    "callback_tools": sorted(tool_mapping.CAO_CALLBACK_TOOLS),
    "callback_refs": sorted(tool_mapping.CAO_CALLBACK_REFS),
    "kiro_install": tool_mapping.with_cao_callback_tools(
        ["execute_bash", "fs_read"], ["cao-mcp-server"]
    ),
}, sort_keys=True, separators=(",", ":")))
"""

#: The bytes c2bf118c printed for ``CALLBACK_SURFACE`` with tasks off.
OFF_SURFACE = (
    '{"callback_refs":["@cao-mcp-server/answer_user_prompt",'
    '"@cao-mcp-server/complete_assignment","@cao-mcp-server/send_message",'
    '"@cao-mcp-server/workflow_return"],"callback_tools":["answer_user_prompt",'
    '"complete_assignment","send_message","workflow_return"],"exempt":["answer_user_prompt",'
    '"complete_assignment","send_message","workflow_return"],"exempt_is_callback_set":true,'
    '"kiro_install":["execute_bash","fs_read","@cao-mcp-server/answer_user_prompt",'
    '"@cao-mcp-server/complete_assignment","@cao-mcp-server/send_message",'
    '"@cao-mcp-server/workflow_return"]}\n'
)


def _surface(tmp_path, enabled):
    home = _home(tmp_path, enabled)
    result = subprocess.run(
        [sys.executable, "-c", CALLBACK_SURFACE],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


@pytest.mark.parametrize("enabled", [None, False], ids=["unset", "explicit_false"])
def test_tasks_off_callback_surface_is_byte_identical(tmp_path, enabled):
    assert _surface(tmp_path, enabled) == OFF_SURFACE


def test_tasks_on_adds_only_task_report_status_to_the_gate(tmp_path):
    surface = json.loads(_surface(tmp_path, True))
    off = json.loads(OFF_SURFACE)

    assert surface["exempt"] == sorted([*off["exempt"], "task_report_status"])
    assert surface["callback_tools"] == off["callback_tools"]
    assert surface["callback_refs"] == off["callback_refs"]
    assert surface["kiro_install"] == off["kiro_install"]
