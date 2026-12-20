"""A workflow step declared without @cao-mcp-server launches without any MCP server.

``docs/ephemeral-agents.md`` says step declarations do not implicitly grant
``@cao-mcp-server``. The generated profile and the Claude Code launch must agree: no
``mcpServers`` in the profile, and an empty strict MCP config at launch so no user or
project server loads either. A creator-owned child keeps CAO's server.
"""

import json
import shlex
from test.services.test_ephemeral_service import CALLER, SPEC, create, create_store  # noqa: F401
from test.services.test_ephemeral_workflow_boundary import record_step

import pytest
import yaml

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.providers import claude_code, kiro_launch_home
from cli_agent_orchestrator.utils.tool_mapping import (
    ALL_NATIVE_TOOLS,
    get_launch_disallowed_tools,
)

STEP = ("run-one", "step-one")
TERMINAL = "eeeeeeee"


def _step(service, tools):
    return service.create_ephemeral_agent(
        {**SPEC, "tools": tools}, None, workflow_step=STEP, workflow_provider="claude_code"
    )


def _front_matter(home, name):
    text = (home / "ephemeral" / "live" / (name + ".md")).read_text()
    return yaml.safe_load(text.split("---\n")[1])


def _launch(monkeypatch, home, name, tools, *, ephemeral=True):
    monkeypatch.setattr(claude_code, "CAO_HOME_DIR", home)
    provider = claude_code.ClaudeCodeProvider(
        TERMINAL, "cao-session", "child", name, allowed_tools=tools, ephemeral=ephemeral
    )
    command = provider._build_claude_command(provider._load_profile())
    args = shlex.split(command.split("; ")[-1])
    blocked = [args[i + 1] for i, arg in enumerate(args) if arg == "--disallowedTools"]
    return args, blocked


def _mcp_config(args, home):
    assert args.count("--mcp-config") == 1
    assert "--strict-mcp-config" in args
    path = args[args.index("--mcp-config") + 1]
    assert path == str(home / "tmp" / f"{TERMINAL}.mcp.json")
    return json.loads((home / "tmp" / f"{TERMINAL}.mcp.json").read_text())


def test_tool_less_step_has_no_mcp_server_and_no_native_tool(create_store, monkeypatch):
    service, _, home, _, _ = create_store
    record_step(monkeypatch)
    created = _step(service, [])
    name = created["name"]
    assert database.get_ephemeral_agent(name)["effective_tools"] == []
    assert "mcpServers" not in _front_matter(home, name)

    args, blocked = _launch(monkeypatch, home, name, [])
    assert _mcp_config(args, home) == {"mcpServers": {}}
    # Every mapped native tool is denied, plus the helper cut.
    assert set(ALL_NATIVE_TOOLS["claude_code"]) <= set(blocked)
    assert blocked == get_launch_disallowed_tools("claude_code", [], ephemeral=True)
    service.end_claim(name, created["claim_id"])


def test_step_with_fs_read_gets_only_read_tools(create_store, monkeypatch):
    service, _, home, _, _ = create_store
    record_step(monkeypatch)
    created = _step(service, ["fs_read"])
    name = created["name"]
    assert "mcpServers" not in _front_matter(home, name)

    args, blocked = _launch(monkeypatch, home, name, ["fs_read"])
    assert _mcp_config(args, home) == {"mcpServers": {}}
    allowed = set(ALL_NATIVE_TOOLS["claude_code"]) - set(blocked)
    assert allowed == {"Read", "LSP"}
    service.end_claim(name, created["claim_id"])


def test_creator_owned_child_keeps_cao_mcp_server(create_store, monkeypatch):
    _, _, home, _, _ = create_store
    name = create(create_store)["name"]
    servers = _front_matter(home, name)["mcpServers"]
    assert set(servers) == {"cao-mcp-server"}

    args, _ = _launch(monkeypatch, home, name, ["fs_read", "@cao-mcp-server"])
    config = _mcp_config(args, home)
    assert set(config["mcpServers"]) == {"cao-mcp-server"}
    assert config["mcpServers"]["cao-mcp-server"]["env"]["CAO_TERMINAL_ID"] == TERMINAL


def test_step_cannot_declare_cao_mcp_server(create_store, monkeypatch):
    service, factory, home, _, _ = create_store
    record_step(monkeypatch)
    with pytest.raises(service.EphemeralPolicyError):
        _step(service, ["@cao-mcp-server"])
    with factory() as db:
        assert db.query(database.EphemeralAgentModel).count() == 0


def test_installed_profile_without_servers_gets_no_mcp_flags(tmp_path, monkeypatch):
    """The empty strict config is for ephemeral helpers only; installed launches keep theirs."""
    from cli_agent_orchestrator.utils import agent_profiles

    profile = agent_profiles.parse_agent_profile_text(
        "---\nname: plain\ndescription: plain\nprovider: claude_code\n---\n\nHello.\n", "plain"
    )
    monkeypatch.setattr(claude_code, "CAO_HOME_DIR", tmp_path)
    provider = claude_code.ClaudeCodeProvider(
        TERMINAL, "cao-session", "child", "plain", allowed_tools=["fs_read"]
    )
    args = shlex.split(provider._build_claude_command(profile).split("; ")[-1])
    assert "--mcp-config" not in args and "--strict-mcp-config" not in args
    assert not (tmp_path / "tmp" / f"{TERMINAL}.mcp.json").exists()


def test_kiro_helper_still_grants_cao_mcp_server_for_an_empty_list():
    """Kiro is unchanged: every helper's per-launch file grants CAO's server (see the docs)."""
    assert kiro_launch_home.kiro_helper_grant([]) == ["@cao-mcp-server"]
    assert kiro_launch_home.kiro_helper_grant(["fs_read"]) == ["@cao-mcp-server", "fs_read"]
