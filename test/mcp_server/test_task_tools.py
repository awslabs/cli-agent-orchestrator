"""Task tools stay off by default and expose no acceptance/done shortcut."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from uuid import uuid4

import pytest

from cli_agent_orchestrator.mcp_server.server import mcp


def enabled_catalog(tmp_path, *, enabled=True):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": enabled}}))
    code = (
        "import asyncio, json; "
        "from cli_agent_orchestrator.mcp_server.server import mcp; "
        "tools = {tool.name: tool.parameters for tool in asyncio.run(mcp.list_tools())}; "
        "print(json.dumps(tools))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def off_description_and_config_bytes(home):
    code = (
        "import asyncio, json; "
        "from cli_agent_orchestrator.mcp_server.server import mcp; "
        "from cli_agent_orchestrator.services.config_service import ConfigService; "
        "tools = asyncio.run(mcp.list_tools()); "
        "print(json.dumps({'tools': [(tool.name, tool.description, tool.parameters) for tool in tools], "
        "'config': ConfigService.get_config().model_dump_json()}, sort_keys=True, separators=(',', ':')))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        check=True,
    )
    return result.stdout


def test_full_off_catalog_and_config_are_byte_identical_with_explicit_false(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    main_default_bytes = off_description_and_config_bytes(home)
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": False}}))
    explicit_off_bytes = off_description_and_config_bytes(home)
    assert explicit_off_bytes == main_default_bytes


def test_existing_assign_description_stays_unmodified_with_tasks_off():
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert "task_create" not in tools
    assert "task_accept" not in tools
    assert "task_done" not in tools
    assert "task_id" not in tools["assign"].parameters.get("properties", {})


def test_off_mode_assign_and_task_names_match_base_golden_hash(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    tools = json.loads(off_description_and_config_bytes(home))["tools"]
    data = json.dumps(
        {
            "assign": [tool for tool in tools if tool[0] == "assign"],
            "task_names": sorted(tool[0] for tool in tools if tool[0].startswith("task_")),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    assert hashlib.sha256(data.encode()).hexdigest() == (
        "e5f2cfa5dee0a0b028f6a2c661d25ff25b68d65937262b57cf9b7e773363c287"
    )


def test_enabled_catalog_exposes_safe_tools_but_no_acceptance_or_done(tmp_path):
    catalog = enabled_catalog(tmp_path)
    assert {"task_create", "task_get", "task_report_status"} <= catalog.keys()
    assert "task_accept" not in catalog
    assert "task_done" not in catalog
    for name in ("task_create", "task_report_status", "assign"):
        assert "state" not in catalog[name]["properties"]


def test_task_tool_registration_reads_setting_once(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": True}}))
    code = (
        "from cli_agent_orchestrator.services import settings_service; "
        "checks = []; "
        "settings_service.is_tasks_enabled = lambda: (checks.append(True), True)[1]; "
        "from cli_agent_orchestrator.mcp_server import server; "
        "print(len(checks))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "1"


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("task_create", "'work', 'result', '/tmp'"),
        ("task_get", "'123e4567-e89b-42d3-a456-426614174000'"),
        ("task_report_status", "'123e4567-e89b-42d3-a456-426614174000', 'working'"),
    ],
)
def test_task_tools_report_http_error_detail_and_status(tmp_path, tool_name, arguments):
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": True}}))
    code = (
        "import asyncio, json; from types import SimpleNamespace; "
        "from cli_agent_orchestrator.mcp_server import server; "
        "response = SimpleNamespace(ok=False, status_code=409, json=lambda: {'detail': 'not ready'}); "
        "server.requests.post = lambda *args, **kwargs: response; "
        "server.requests.get = lambda *args, **kwargs: response; "
        "server._current_terminal_id = lambda: 'owner'; "
        f"print(json.dumps(asyncio.run(getattr(server, '{tool_name}')({arguments}))))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == {
        "ok": False,
        "task": None,
        "error": "not ready",
        "status_code": 409,
    }


@pytest.mark.parametrize("tool_name", ["task_get", "task_report_status"])
def test_task_tools_refuse_ids_that_are_not_task_ids(tmp_path, tool_name):
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": True}}))
    valid_id = str(uuid4())
    invalid_ids = ["../sessions", "%2e%2e%2f", "a/b", "", "x" * 10000, valid_id + "\n"]
    code = (
        "import asyncio, json; from unittest.mock import Mock; "
        "from cli_agent_orchestrator.mcp_server import server; "
        "server.requests.get = Mock(); server.requests.post = Mock(); "
        "server._current_terminal_id = lambda: 'worker'; "
        f"ids = {invalid_ids!r}; "
        f"tool = server.{tool_name}; "
        "results = [asyncio.run(tool(task_id, 'working')) if tool == server.task_report_status "
        "else asyncio.run(tool(task_id)) for task_id in ids]; "
        "assert all(not result['ok'] and 'task id' in result['error'].lower() "
        "for result in results); "
        "server.requests.get.assert_not_called(); server.requests.post.assert_not_called()"
    )
    subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.mark.parametrize("tool_name", ["task_get", "task_report_status"])
def test_task_tool_encodes_path_after_validation(tmp_path, tool_name):
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": True}}))
    valid_id = str(uuid4())
    code = (
        "import asyncio; from unittest.mock import Mock; "
        "from cli_agent_orchestrator.mcp_server import server; "
        "server.requests.get = Mock(); server.requests.post = Mock(); "
        "server._current_terminal_id = lambda: 'worker'; "
        f"tool = server.{tool_name}; "
        f"valid_id = {valid_id!r}; "
        "call = server.requests.get if tool == server.task_get else server.requests.post; "
        "suffix = '' if tool == server.task_get else '/status'; "
        "asyncio.run(tool(valid_id, 'working')) if suffix else asyncio.run(tool(valid_id)); "
        "assert call.call_args.args[0].endswith('/tasks/' + valid_id + suffix); "
        "server.validate_task_id = lambda task_id: None; "
        "asyncio.run(tool('a/b', 'working')) if suffix else asyncio.run(tool('a/b')); "
        "assert call.call_args.args[0].endswith('/tasks/a%2Fb' + suffix)"
    )
    subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )


def test_existing_assign_supports_task_id_when_enabled(tmp_path):
    catalog = enabled_catalog(tmp_path)
    assert "assign" in catalog
    assert "task_id" in catalog["assign"]["properties"]


def test_enabled_assign_retains_every_base_parameter_description(tmp_path):
    base = enabled_catalog(tmp_path / "off", enabled=False)["assign"]
    changed = enabled_catalog(tmp_path / "on")["assign"]
    assert "task_id" in changed["properties"]
    assert changed["properties"]["task_id"]["description"]
    assert {
        name: schema for name, schema in changed["properties"].items() if name != "task_id"
    } == base["properties"]
    assert changed.get("required") == base.get("required")
    status = enabled_catalog(tmp_path / "status")["task_report_status"]
    assert status["properties"]["worker_status"]["enum"] == [
        "working",
        "blocked",
        "needs_input",
        "reported_done",
    ]


def test_enabled_mcp_status_cannot_request_done_directly(tmp_path):
    properties = enabled_catalog(tmp_path)["task_report_status"]["properties"]
    assert "state" not in properties
    assert "check" not in properties
    assert "who" not in properties


@pytest.mark.parametrize(
    "tool_name", ["task_create", "task_get", "task_report_status", "assign", "handoff"]
)
def test_every_task_capable_tool_by_name_has_no_done_argument(tmp_path, tool_name):
    catalog = enabled_catalog(tmp_path)
    assert tool_name in catalog
    assert "state" not in catalog[tool_name]["properties"]
    assert "done" not in catalog[tool_name]["properties"]
    assert "task_accept" not in catalog
    assert "task_done" not in catalog
