"""Enforcement of the caller's effective allowed-tools policy for CAO's MCP tools (#671).

Direct assignment, handoff, and workflow execution can mint a new agent identity under
a caller-chosen profile. The provider-native restrictions built by ``utils/tool_mapping`` can
never cover them: ``get_disallowed_tools`` skips every ``@``-prefixed entry
because MCP server references have no native tool names.

Two things these tests pin down, both from review on #769:

* The policy is the one CAO already has. The effective list is the terminal's
  recorded ``allowed_tools``, or the profile resolution that ``None`` stands
  for, and the grant is the documented ``@cao-mcp-server`` selector or ``*``.
* The guard fails closed. ``None`` from ``_get_terminal_context_from_env`` is
  not proof of an operator context, so boundness comes from the environment.

The seam under test is the MCP boundary, not ``_assign_impl`` /
``_handoff_impl``: those are shared with ``cao assign`` / ``cao handoff``,
where the caller is a human operator and no agent allowlist applies.
"""

import os
import threading
from unittest.mock import Mock, patch

import pytest
import requests

from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.terminal import Terminal

BOUND = {"CAO_TERMINAL_ID": "a1b2c3d4"}
DELEGATION_TOOLS = (
    "assign",
    "handoff",
    "assign_elastic",
    "workflow_run",
    "workflow_resume",
    "workflow_start",
)


def _ctx(allowed_tools=None, profile_name="worker"):
    return {
        "terminal_id": "a1b2c3d4",
        "session_name": "cao-session",
        "provider": "codex",
        "agent_profile": profile_name,
        "allowed_tools": allowed_tools,
    }


def _profile(name="worker", allowed_tools=None, role=None):
    return AgentProfile(
        name=name, description="test profile", allowedTools=allowed_tools, role=role
    )


def _patch_profile(profile):
    return patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_agent_profile",
        return_value=profile,
    )


def _unbound_env():
    return {k: v for k, v in os.environ.items() if k != "CAO_TERMINAL_ID"}


@pytest.mark.parametrize("tool", DELEGATION_TOOLS)
class TestOperatorContext:
    """An unbound caller is the supported operator path and is not restricted."""

    def test_unset_terminal_id_allows(self, tool):
        with patch.dict(os.environ, _unbound_env(), clear=True):
            assert server._tool_denied_reason(tool) is None

    def test_unset_terminal_id_does_not_even_look_up(self, tool):
        with patch.dict(os.environ, _unbound_env(), clear=True):
            with patch.object(server, "_get_terminal_context_from_env") as lookup:
                assert server._tool_denied_reason(tool) is None
            lookup.assert_not_called()


@pytest.mark.parametrize("tool", DELEGATION_TOOLS)
class TestFailsClosed:
    """[P1] An unknown authorization result must never become permission."""

    def test_transport_failure_denies(self, tool):
        with patch.dict(os.environ, BOUND):
            with patch.object(
                server,
                "_get_terminal_context_from_env",
                side_effect=requests.RequestException("cao-server down"),
            ):
                reason = server._tool_denied_reason(tool)
        assert reason is not None
        assert tool in reason

    def test_unexpected_error_denies(self, tool):
        with patch.dict(os.environ, BOUND):
            with patch.object(
                server, "_get_terminal_context_from_env", side_effect=RuntimeError("boom")
            ):
                assert server._tool_denied_reason(tool) is not None

    def test_bound_caller_that_does_not_resolve_denies(self, tool):
        """A malformed CAO_TERMINAL_ID and a 404 both arrive here as None."""
        with patch.dict(os.environ, BOUND):
            with patch.object(server, "_get_terminal_context_from_env", return_value=None):
                reason = server._tool_denied_reason(tool)
        assert reason is not None
        assert "CAO_TERMINAL_ID" in reason

    def test_unreadable_profile_denies(self, tool):
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server, "_get_terminal_context_from_env", return_value=_ctx()),
                patch(
                    "cli_agent_orchestrator.utils.agent_profiles.load_agent_profile",
                    side_effect=FileNotFoundError("no such profile"),
                ),
            ):
                assert server._tool_denied_reason(tool) is not None

    def test_unresolvable_policy_denies(self, tool):
        """Recorded None with no profile to fall back to cannot be resolved."""
        with patch.dict(os.environ, BOUND):
            with patch.object(
                server,
                "_get_terminal_context_from_env",
                return_value=_ctx(profile_name=None),
            ):
                assert server._tool_denied_reason(tool) is not None


@pytest.mark.parametrize("tool", DELEGATION_TOOLS)
class TestRecordedPolicy:
    """[P2] The recorded allowed_tools IS the effective list."""

    def test_server_selector_grants(self, tool):
        with patch.dict(os.environ, BOUND):
            with patch.object(
                server,
                "_get_terminal_context_from_env",
                return_value=_ctx(["fs_read", "@cao-mcp-server"]),
            ):
                assert server._tool_denied_reason(tool) is None

    def test_wildcard_grants(self, tool):
        with patch.dict(os.environ, BOUND):
            with patch.object(server, "_get_terminal_context_from_env", return_value=_ctx(["*"])):
                assert server._tool_denied_reason(tool) is None

    @pytest.mark.parametrize("allowed", [[], ["fs_read"], ["@transport-sim"], ["@inventory"]])
    def test_narrow_list_denies(self, tool, allowed):
        """A narrow --allowed-tools grant is now enforced against these tools."""
        with patch.dict(os.environ, BOUND):
            with patch.object(server, "_get_terminal_context_from_env", return_value=_ctx(allowed)):
                reason = server._tool_denied_reason(tool)
        assert reason is not None
        assert "@cao-mcp-server" in reason

    def test_bare_tool_name_does_not_grant(self, tool):
        """MCP tools are granted by server selector, never by bare name."""
        with patch.dict(os.environ, BOUND):
            with patch.object(server, "_get_terminal_context_from_env", return_value=_ctx([tool])):
                assert server._tool_denied_reason(tool) is not None


@pytest.mark.parametrize("tool", DELEGATION_TOOLS)
class TestProfileFallback:
    """Recorded None means resolve from the profile, matching create_terminal."""

    def test_profile_allowed_tools_grant(self, tool):
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server, "_get_terminal_context_from_env", return_value=_ctx()),
                _patch_profile(_profile(allowed_tools=["@cao-mcp-server"])),
            ):
                assert server._tool_denied_reason(tool) is None

    def test_profile_allowed_tools_deny(self, tool):
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server, "_get_terminal_context_from_env", return_value=_ctx()),
                _patch_profile(_profile(allowed_tools=["fs_read"])),
            ):
                assert server._tool_denied_reason(tool) is not None

    def test_role_default_grants(self, tool):
        """ROLE_TOOL_DEFAULTS gives developer @cao-mcp-server, so a role-only profile passes."""
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server, "_get_terminal_context_from_env", return_value=_ctx()),
                _patch_profile(_profile(role="developer")),
            ):
                assert server._tool_denied_reason(tool) is None


class TestToolsRefuse:
    """The guard as reached through the registered MCP tools."""

    @pytest.mark.asyncio
    async def test_assign_refuses_and_never_reaches_the_impl(self):
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(
                    server, "_get_terminal_context_from_env", return_value=_ctx(["fs_read"])
                ),
                patch.object(server, "_assign_impl") as impl,
            ):
                result = await server.assign(agent_profile="developer", message="do work")
        assert result["success"] is False
        assert "@cao-mcp-server" in result["error"]
        impl.assert_not_called()

    @pytest.mark.asyncio
    async def test_handoff_refuses_and_never_reaches_the_impl(self):
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(
                    server, "_get_terminal_context_from_env", return_value=_ctx(["fs_read"])
                ),
                patch.object(server, "_handoff_impl_sync") as impl,
            ):
                result = await server.handoff(agent_profile="developer", message="do work")
        assert result.success is False
        assert "@cao-mcp-server" in result.message
        impl.assert_not_called()

    @pytest.mark.asyncio
    async def test_assign_runs_for_a_granted_caller(self):
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server, "_get_terminal_context_from_env", return_value=_ctx(["*"])),
                patch.object(server, "_assign_impl", return_value={"success": True}) as impl,
            ):
                result = await server.assign(agent_profile="developer", message="do work")
        assert result == {"success": True}
        impl.assert_called_once()


class TestAssignElastic:
    """``assign_elastic`` is the fifth MCP route into ``_assign_impl``.

    It landed in #693, before the guard in #769, and launches a worker under a
    caller-chosen ``agent_profile`` exactly as ``assign`` does, on a pod the
    broker provisions for it. A caller that ``assign`` refuses must not be able
    to reach the same launch here, and must not get a worker leased either.
    """

    @staticmethod
    def _broker(monkeypatch):
        monkeypatch.setenv("CAO_ELASTIC_BROKER_URL", "http://broker:9890")
        monkeypatch.setenv("CAO_ELASTIC_BROKER_TOKEN", "broker-token")

    @pytest.mark.asyncio
    async def test_refuses_before_leasing_a_worker(self, monkeypatch):
        self._broker(monkeypatch)
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(
                    server, "_get_terminal_context_from_env", return_value=_ctx(["fs_read"])
                ),
                patch.object(server, "_current_terminal_id", return_value="a1b2c3d4"),
                patch.object(server.requests, "post") as post,
                patch.object(server, "_assign_impl") as impl,
            ):
                result = await server.assign_elastic(agent_profile="developer", message="do work")
        assert result["success"] is False
        assert result["elastic"] is True
        assert "@cao-mcp-server" in result["message"]
        post.assert_not_called()
        impl.assert_not_called()

    @pytest.mark.asyncio
    async def test_fails_closed_when_the_caller_cannot_be_resolved(self, monkeypatch):
        self._broker(monkeypatch)
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server, "_get_terminal_context_from_env", return_value=None),
                patch.object(server, "_current_terminal_id", return_value="a1b2c3d4"),
                patch.object(server.requests, "post") as post,
            ):
                result = await server.assign_elastic(agent_profile="developer", message="do work")
        assert result["success"] is False
        assert "CAO_TERMINAL_ID" in result["message"]
        post.assert_not_called()

    @pytest.mark.asyncio
    async def test_runs_for_a_granted_caller(self, monkeypatch):
        self._broker(monkeypatch)
        lease = Mock()
        lease.raise_for_status.return_value = None
        lease.json.return_value = {
            "worker_id": "deadbeef",
            "target_host": "cao-worker-deadbeef.ns.svc.cluster.local",
            "working_directory": "/home/cao/workspace/workers/deadbeef",
            "session_name": "cao-worker-deadbeef",
        }
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(
                    server,
                    "_get_terminal_context_from_env",
                    return_value=_ctx(["fs_read", "@cao-mcp-server"]),
                ),
                patch.object(server, "_current_terminal_id", return_value="a1b2c3d4"),
                patch.object(server.requests, "post", return_value=lease) as post,
                patch.object(
                    server, "_assign_impl", return_value={"success": True, "terminal_id": "w1"}
                ) as impl,
            ):
                result = await server.assign_elastic(agent_profile="developer", message="do work")
        assert result["success"] is True
        assert result["worker_id"] == "deadbeef"
        post.assert_called_once()
        impl.assert_called_once()

    @pytest.mark.asyncio
    async def test_resolves_the_caller_off_the_event_loop(self, monkeypatch):
        # For a bound caller the guard reaches ``_get_terminal_context_from_env``,
        # which makes blocking HTTP calls. On the loop thread it would stall every
        # other placement in a fan-out until those calls returned.
        self._broker(monkeypatch)
        loop_thread = threading.get_ident()
        seen = []

        def ctx():
            seen.append(threading.get_ident())
            return _ctx(["fs_read"])

        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server, "_get_terminal_context_from_env", side_effect=ctx),
                patch.object(server.requests, "post") as post,
            ):
                result = await server.assign_elastic(agent_profile="developer", message="do work")
        assert result["success"] is False
        assert seen and loop_thread not in seen
        post.assert_not_called()


@pytest.mark.parametrize("value", ["", " ", "\t"])
@pytest.mark.parametrize("tool", DELEGATION_TOOLS)
class TestAnEmptyIdentityIsNotAnOperatorContext:
    """A PRESENT-but-empty ``CAO_TERMINAL_ID`` is a bound caller, and refused.

    Found by independent review of #1062 on the ops surface, but the boundness
    predicate is shared, so the same bypass stood here: ``bool(os.environ.get(
    "CAO_TERMINAL_ID"))`` read ``""`` as "no identity claimed" and allowed every
    delegation tool without a lookup. The truth table lives in
    ``test/security/test_mcp_tool_gate_boundness.py``; the provider half -- how a
    profile could get an empty value forwarded in the first place -- is
    ``test/providers/test_terminal_identity_forwarding.py``.
    """

    def test_denies(self, tool, value):
        with patch.dict(os.environ, {"CAO_TERMINAL_ID": value}):
            reason = server._tool_denied_reason(tool)
        assert reason is not None, (
            f"{tool} allowed a caller whose CAO_TERMINAL_ID is {value!r}; an empty "
            "value is an unresolvable identity, not the operator context"
        )
        assert "CAO_TERMINAL_ID" in reason

    def test_denies_without_looking_up_a_terminal(self, tool, value):
        with patch.dict(os.environ, {"CAO_TERMINAL_ID": value}):
            with patch.object(server.mcp_utils, "get_json", side_effect=AssertionError) as lookup:
                assert server._tool_denied_reason(tool) is not None
            lookup.assert_not_called()


class TestThroughTheRealContextHelper:
    """The other classes stub ``_get_terminal_context_from_env``, so nothing there
    exercises the terminal record actually carrying ``allowed_tools``. These drive
    the real helper against the payload ``GET /terminals/{id}`` returns, which is a
    ``Terminal`` (``response_model=Terminal``).
    """

    @staticmethod
    def _payload(allowed_tools):
        return Terminal(
            id="a1b2c3d4",
            name="w1",
            provider="codex",
            session_name="cao-session",
            agent_profile="worker",
            allowed_tools=allowed_tools,
        ).model_dump(mode="json")

    def test_recorded_policy_reaches_the_guard(self):
        payload = self._payload(["fs_read", "@cao-mcp-server"])
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server.mcp_utils, "get_json", return_value=payload),
                patch("requests.get", side_effect=RuntimeError("skip working-dir probe")),
            ):
                ctx = server._get_terminal_context_from_env()
                assert ctx["allowed_tools"] == ["fs_read", "@cao-mcp-server"]
                assert server._tool_denied_reason("assign") is None

    def test_narrow_recorded_policy_denies_through_the_real_helper(self):
        payload = self._payload(["fs_read"])
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server.mcp_utils, "get_json", return_value=payload),
                patch("requests.get", side_effect=RuntimeError("skip working-dir probe")),
            ):
                reason = server._tool_denied_reason("assign")
        assert reason is not None
        assert "@cao-mcp-server" in reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", DELEGATION_TOOLS)
    @pytest.mark.parametrize("provider", ["copilot_cli", "claude_code"])
    @pytest.mark.parametrize("allowed_tools", [[], ["fs_read"], ["@transport-sim"], ["@inventory"]])
    async def test_restricted_profiles_cannot_dispatch_through_any_route(
        self, tool, provider, allowed_tools
    ):
        payload = self._payload(allowed_tools)
        payload["provider"] = provider
        with patch.dict(os.environ, BOUND):
            with (
                patch.object(server.mcp_utils, "get_json", return_value=payload),
                patch.object(server.requests, "get", return_value=Mock(status_code=404)),
                patch.object(server.requests, "post") as post,
                patch.object(server, "_assign_impl") as assign,
                patch.object(server, "_handoff_impl_sync") as handoff,
            ):
                if tool in {"workflow_run", "workflow_resume", "workflow_start"}:
                    result = await getattr(server, tool)("fixture")
                    assert result["ok"] is False
                    assert "@cao-mcp-server" in result["error"]
                else:
                    result = await getattr(server, tool)(agent_profile="developer", message="task")
                    if tool == "handoff":
                        assert result.success is False
                        assert "@cao-mcp-server" in result.message
                    else:
                        assert result["success"] is False
                        assert (
                            "@cao-mcp-server"
                            in result["message" if tool == "assign_elastic" else "error"]
                        )
        post.assert_not_called()
        assign.assert_not_called()
        handoff.assert_not_called()
