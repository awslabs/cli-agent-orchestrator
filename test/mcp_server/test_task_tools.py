"""Task tools stay off by default and expose no acceptance/done shortcut."""

import asyncio
import json
import os
import subprocess
import sys

from cli_agent_orchestrator.mcp_server.server import mcp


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
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": True}}))
    code = (
        "import asyncio, json; "
        "from cli_agent_orchestrator.mcp_server.server import mcp; "
        "tools = {tool.name: tool.parameters for tool in asyncio.run(mcp.list_tools())}; "
        "print(json.dumps({name: list(parameters.get('properties', {})) for name, parameters in tools.items()}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )
    catalog = json.loads(result.stdout)
    assert {"task_create", "task_get", "task_report_status"} <= catalog.keys()
    assert "task_id" in catalog["assign"]
    assert "task_accept" not in catalog
    assert "task_done" not in catalog
    for name in ("task_create", "task_report_status", "assign"):
        assert "state" not in catalog[name]


def test_enabled_mcp_status_cannot_request_done_directly(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": True}}))
    code = (
        "import asyncio, json; "
        "from cli_agent_orchestrator.mcp_server.server import mcp; "
        "tools = {tool.name: tool.parameters for tool in asyncio.run(mcp.list_tools())}; "
        "print(json.dumps(tools['task_report_status']))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )
    properties = json.loads(result.stdout)["properties"]
    assert "state" not in properties
    assert "check" not in properties
    assert "who" not in properties
