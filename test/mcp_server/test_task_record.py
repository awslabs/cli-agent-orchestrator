"""Default-disabled task tools never enter the MCP catalog."""

import asyncio

from cli_agent_orchestrator.mcp_server.server import mcp


def test_tasks_absent_from_default_tool_catalog():
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert "task_create" not in names
    assert "task_get" not in names
    assert "task_report_status" not in names
    assert "task_accept" not in names
    assert "task_done" not in names
