"""Task tools stay off by default and expose no acceptance/done shortcut."""

import asyncio
import json
import os
import subprocess
import sys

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


def test_off_mode_config_bytes_are_independent_of_task_toggle(monkeypatch):
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.config_service import ConfigService

    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: False, raising=False)
    off_bytes = ConfigService.get_config().model_dump_json().encode()
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True, raising=False)
    assert ConfigService.get_config().model_dump_json().encode() == off_bytes


def test_enabled_catalog_exposes_safe_tools_but_no_acceptance_or_done(tmp_path):
    catalog = enabled_catalog(tmp_path)
    assert {"task_create", "task_get", "task_report_status"} <= catalog.keys()
    assert "task_accept" not in catalog
    assert "task_done" not in catalog
    for name in ("task_create", "task_report_status", "assign"):
        assert "state" not in catalog[name]["properties"]


def test_existing_assign_supports_task_id_when_enabled(tmp_path):
    catalog = enabled_catalog(tmp_path)
    assert "assign" in catalog
    assert "task_id" in catalog["assign"]["properties"]


def test_enabled_assign_retains_every_base_parameter_description(tmp_path):
    base = enabled_catalog(tmp_path / "off", enabled=False)["assign"]
    changed = enabled_catalog(tmp_path / "on")["assign"]
    assert "task_id" in changed["properties"]
    assert changed["properties"]["task_id"]["description"]
    assert {name: schema for name, schema in changed["properties"].items() if name != "task_id"} == base["properties"]
    assert changed.get("required") == base.get("required")
    status = enabled_catalog(tmp_path / "status")["task_report_status"]
    assert status["properties"]["worker_status"]["enum"] == [
        "working", "blocked", "needs_input", "reported_done"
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
