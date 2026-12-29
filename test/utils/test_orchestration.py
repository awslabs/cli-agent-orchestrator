"""Tests for the status/result/cancel orchestration primitives (issue #616).

``_assign_impl``/``_handoff_impl``/``_send_message_impl``/``_create_terminal``/
``_resolve_handoff_provider``/``_get_cleanup_nudge``/``_delete_terminal_impl``
(moved here from ``mcp_server/server.py``) keep their existing coverage under
``test/mcp_server/`` -- those tests were retargeted to this module's namespace
rather than duplicated. This file covers the three primitives added for the
``cao agent`` CLI (status/result/cancel) that have no pre-existing MCP tool
or test.
"""

import os
from unittest.mock import MagicMock, patch

import pytest
import requests

from cli_agent_orchestrator.constants import API_BASE_URL
from cli_agent_orchestrator.utils import orchestration as orch
from cli_agent_orchestrator.utils.description import normalize_description
from cli_agent_orchestrator.utils.display_name import normalize_display_name
from cli_agent_orchestrator.utils.orchestration import (
    _auth_headers,
    _cancel_impl,
    _result_impl,
    _status_impl,
)


class TestAuthHeaders:
    """Tests for the local-auth bearer helper (review on PR #634).

    ``_auth_headers()`` is what every ``requests`` call in this module passes as
    ``headers=_auth_headers() or None`` -- without it, an auth-enabled cao-server
    rejects every orchestration call with a 401.
    """

    @patch("cli_agent_orchestrator.utils.orchestration.get_local_bearer", return_value="tok")
    def test_returns_bearer_header_when_token_configured(self, _bearer):
        assert _auth_headers() == {"Authorization": "Bearer tok"}

    @patch("cli_agent_orchestrator.utils.orchestration.get_local_bearer", return_value=None)
    def test_returns_empty_dict_when_no_token(self, _bearer):
        """Default-off: no Authorization header -- byte-for-byte unchanged."""
        assert _auth_headers() == {}


class TestStatusImpl:
    @patch("cli_agent_orchestrator.utils.orchestration.requests.get")
    def test_success_returns_terminal_metadata(self, mock_get):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "id": "a1b2c3d4",
            "status": "idle",
            "agent_profile": "developer",
            "provider": "kiro_cli",
            "session_name": "cao-test",
        }
        resp.raise_for_status.return_value = None
        mock_get.return_value = resp

        result = _status_impl("a1b2c3d4")

        args, _ = mock_get.call_args
        assert args[0] == f"{API_BASE_URL}/terminals/a1b2c3d4"
        assert result == {
            "success": True,
            "terminal_id": "a1b2c3d4",
            "status": "idle",
            "agent_profile": "developer",
            "provider": "kiro_cli",
            "session_name": "cao-test",
        }

    @patch("cli_agent_orchestrator.utils.orchestration.requests.get")
    def test_not_found_returns_clear_error(self, mock_get):
        resp = MagicMock()
        resp.status_code = 404
        mock_get.return_value = resp

        result = _status_impl("deadbeef")

        assert result["success"] is False
        assert result["terminal_id"] == "deadbeef"
        assert "not found" in result["error"]

    @patch("cli_agent_orchestrator.utils.orchestration.requests.get")
    def test_http_error_surfaces_detail(self, mock_get):
        resp = MagicMock()
        resp.status_code = 500
        resp.json.return_value = {"detail": "boom on the server"}
        http_error = requests.HTTPError("500 Server Error")
        http_error.response = resp
        resp.raise_for_status.side_effect = http_error
        mock_get.return_value = resp

        result = _status_impl("a1b2c3d4")

        assert result["success"] is False
        assert result["error"] == "boom on the server"

    @patch(
        "cli_agent_orchestrator.utils.orchestration.requests.get",
        side_effect=requests.ConnectionError("refused"),
    )
    def test_connection_error_reports_server_down(self, mock_get):
        result = _status_impl("a1b2c3d4")

        assert result == {
            "success": False,
            "terminal_id": "a1b2c3d4",
            "error": "Failed to connect to cao-server. The server may not be running.",
        }

    @patch("cli_agent_orchestrator.utils.orchestration.requests.get", side_effect=Exception("boom"))
    def test_generic_exception_is_caught(self, mock_get):
        result = _status_impl("a1b2c3d4")

        assert result == {"success": False, "terminal_id": "a1b2c3d4", "error": "boom"}

    @patch("cli_agent_orchestrator.utils.orchestration.get_local_bearer", return_value="tok")
    @patch("cli_agent_orchestrator.utils.orchestration.requests.get")
    def test_attaches_bearer_when_auth_enabled(self, mock_get, _bearer):
        """Review on PR #634: the outgoing GET carries the local bearer when configured."""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"id": "a1b2c3d4", "status": "idle"}
        resp.raise_for_status.return_value = None
        mock_get.return_value = resp

        _status_impl("a1b2c3d4")

        _, kwargs = mock_get.call_args
        assert kwargs["headers"] == {"Authorization": "Bearer tok"}


class TestResultImpl:
    @patch("cli_agent_orchestrator.utils.orchestration.requests.get")
    def test_success_returns_last_output(self, mock_get):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"output": "task complete", "mode": "last"}
        resp.raise_for_status.return_value = None
        mock_get.return_value = resp

        result = _result_impl("a1b2c3d4")

        args, kwargs = mock_get.call_args
        assert args[0] == f"{API_BASE_URL}/terminals/a1b2c3d4/output"
        assert kwargs["params"] == {"mode": "last"}
        assert result == {"success": True, "terminal_id": "a1b2c3d4", "output": "task complete"}

    @patch("cli_agent_orchestrator.utils.orchestration.requests.get")
    def test_not_found_returns_clear_error(self, mock_get):
        resp = MagicMock()
        resp.status_code = 404
        mock_get.return_value = resp

        result = _result_impl("deadbeef")

        assert result["success"] is False
        assert "not found" in result["error"]

    @patch(
        "cli_agent_orchestrator.utils.orchestration.requests.get",
        side_effect=requests.ConnectionError("refused"),
    )
    def test_connection_error_reports_server_down(self, mock_get):
        result = _result_impl("a1b2c3d4")

        assert result["success"] is False
        assert "Failed to connect" in result["error"]

    @patch("cli_agent_orchestrator.utils.orchestration.requests.get", side_effect=Exception("boom"))
    def test_generic_exception_is_caught(self, mock_get):
        result = _result_impl("a1b2c3d4")

        assert result == {"success": False, "terminal_id": "a1b2c3d4", "error": "boom"}

    @patch("cli_agent_orchestrator.utils.orchestration.get_local_bearer", return_value="tok")
    @patch("cli_agent_orchestrator.utils.orchestration.requests.get")
    def test_attaches_bearer_when_auth_enabled(self, mock_get, _bearer):
        """Review on PR #634: the outgoing GET carries the local bearer when configured."""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"output": "task complete"}
        resp.raise_for_status.return_value = None
        mock_get.return_value = resp

        _result_impl("a1b2c3d4")

        _, kwargs = mock_get.call_args
        assert kwargs["headers"] == {"Authorization": "Bearer tok"}


class TestCancelImpl:
    @patch("cli_agent_orchestrator.utils.orchestration.requests.post")
    def test_default_sends_interrupt_key(self, mock_post):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        mock_post.return_value = resp

        result = _cancel_impl("a1b2c3d4")

        args, kwargs = mock_post.call_args
        assert args[0] == f"{API_BASE_URL}/terminals/a1b2c3d4/key"
        assert kwargs["params"] == {"key": "C-c"}
        assert result["success"] is True
        assert result["terminal_id"] == "a1b2c3d4"

    @patch("cli_agent_orchestrator.utils.orchestration.requests.post")
    def test_not_found_returns_clear_error(self, mock_post):
        resp = MagicMock()
        resp.status_code = 404
        mock_post.return_value = resp

        result = _cancel_impl("deadbeef")

        assert result["success"] is False
        assert "not found" in result["error"]

    @patch(
        "cli_agent_orchestrator.utils.orchestration.requests.post",
        side_effect=requests.ConnectionError("refused"),
    )
    def test_connection_error_reports_server_down(self, mock_post):
        result = _cancel_impl("a1b2c3d4")

        assert result["success"] is False
        assert "Failed to connect" in result["error"]

    @patch("cli_agent_orchestrator.utils.orchestration.requests.post")
    @patch("cli_agent_orchestrator.utils.orchestration.requests.get")
    def test_interrupt_is_bound_to_the_callers_tree(self, mock_get, mock_post):
        """Review on PR #912 (P3): the interrupt path is bound like --delete.
        A shell inside a CAO pane may not C-c a terminal it did not create."""
        target = MagicMock()
        target.status_code = 200
        target.raise_for_status.return_value = None
        target.json.return_value = {"id": "deadbeef", "caller_id": "0badf00d"}
        mock_get.return_value = target

        with patch.dict(os.environ, {"CAO_TERMINAL_ID": "abcd1234"}):
            result = _cancel_impl("deadbeef")

        assert result["success"] is False
        assert "may only act on" in result["error"]
        mock_post.assert_not_called()

    @patch("cli_agent_orchestrator.utils.orchestration.requests.post")
    @patch("cli_agent_orchestrator.utils.orchestration.requests.get")
    def test_interrupt_of_own_worker_is_allowed(self, mock_get, mock_post):
        target = MagicMock()
        target.status_code = 200
        target.raise_for_status.return_value = None
        target.json.return_value = {"id": "c0ffee01", "caller_id": "abcd1234"}
        mock_get.return_value = target
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        mock_post.return_value = resp

        with patch.dict(os.environ, {"CAO_TERMINAL_ID": "abcd1234"}):
            result = _cancel_impl("c0ffee01")

        assert result["success"] is True
        assert mock_post.call_args[0][0] == f"{API_BASE_URL}/terminals/c0ffee01/key"

    @patch("cli_agent_orchestrator.utils.orchestration._delete_terminal_impl")
    @patch("cli_agent_orchestrator.utils.orchestration.requests.post")
    def test_delete_true_delegates_to_delete_terminal_impl(self, mock_post, mock_delete):
        """delete=True skips the interrupt entirely and defers to the same
        path delete_terminal (MCP tool) uses -- no POST .../key call."""
        mock_delete.return_value = {
            "success": True,
            "message": "Terminal a1b2c3d4 deleted successfully",
        }

        result = _cancel_impl("a1b2c3d4", delete=True)

        mock_delete.assert_called_once_with("a1b2c3d4")
        mock_post.assert_not_called()
        assert result == {"success": True, "message": "Terminal a1b2c3d4 deleted successfully"}

    @patch("cli_agent_orchestrator.utils.orchestration.get_local_bearer", return_value="tok")
    @patch("cli_agent_orchestrator.utils.orchestration.requests.post")
    def test_attaches_bearer_when_auth_enabled(self, mock_post, _bearer):
        """Review on PR #634: the outgoing POST carries the local bearer when configured."""
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        mock_post.return_value = resp

        _cancel_impl("a1b2c3d4")

        _, kwargs = mock_post.call_args
        assert kwargs["headers"] == {"Authorization": "Bearer tok"}


_DESCRIPTION_VALUES = [None, "", "  ", "  Review\ncode  ", "x" * 64, "😀" * 65]


def _description_response(data):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = data
    return response


# Exercise the actual HTTP payload rather than mocking the creation helper.
@pytest.mark.parametrize("description", _DESCRIPTION_VALUES)
@pytest.mark.parametrize("existing", [False, True])
def test_worker_creation_description_payload(description, existing):
    with (
        patch.object(orch, "_current_terminal_id", return_value="abcd1234" if existing else None),
        patch.object(orch, "_resolve_child_allowed_tools", return_value=None),
        patch.object(orch, "resolve_provider", return_value="kiro_cli"),
        patch.object(
            orch.requests,
            "get",
            return_value=_description_response(
                {"provider": "kiro_cli", "session_name": "cao-parent"}
            ),
        ),
        patch.object(
            orch.requests,
            "post",
            return_value=_description_response({"id": "feed1234", "provider": "kiro_cli"}),
        ) as post,
    ):
        assert orch._create_terminal("developer", description=description) == (
            "feed1234",
            "kiro_cli",
        )
    assert post.call_args.kwargs["json"]["description"] == normalize_description(
        description, truncate=True
    )


@pytest.mark.parametrize("description", _DESCRIPTION_VALUES)
def test_remote_assignment_description_payload(description):
    with (
        patch.dict(os.environ, {"CAO_ADVERTISED_URL": "http://supervisor:9889"}),
        patch.object(orch, "_resolve_target_base_url", return_value="http://remote:9889"),
        patch.object(orch, "_wait_remote_ready"),
        # Remote placement first probes the target's /health for the delegation
        # ceiling feature and reads the caller's own recorded ceiling (PR #948);
        # neither exists in this unit, so stub both as test_remote_target.py does.
        patch.object(orch, "_require_remote_delegation_ceiling", return_value=None),
        patch.object(orch, "_own_delegation_ceiling", return_value=["*"]),
        patch.object(
            orch.requests,
            "post",
            return_value=_description_response(
                {"id": "feed1234", "session_name": "cao-broker-name"}
            ),
        ) as post,
    ):
        result = orch._assign_remote(
            agent_profile="developer",
            worker_message="Task",
            current_terminal_id="abcd1234",
            target_host="remote",
            working_directory=None,
            engine=None,
            model=None,
            use_worktree=False,
            remote_session_name="cao-broker-name",
            description=description,
        )
    assert result["success"]
    assert post.call_args.kwargs["json"]["description"] == normalize_description(
        description, truncate=True
    )
    assert post.call_args.kwargs["json"]["initial_message"] == "Task"


def test_remote_assignment_reports_unavailable_at_launch_not_on_reply():
    from cli_agent_orchestrator.services import settings_service

    with (
        patch.dict(os.environ, {"CAO_ADVERTISED_URL": "http://supervisor:9889"}),
        patch.object(settings_service, "is_memory_receipt_enabled", return_value=True),
        patch.object(orch, "_resolve_target_base_url", return_value="http://remote:9889"),
        patch.object(orch, "_require_remote_delegation_ceiling", return_value=None),
        patch.object(orch, "_own_delegation_ceiling", return_value=["*"]),
        patch.object(
            orch.requests,
            "post",
            return_value=_description_response(
                {"id": "feed1234", "session_name": "remote-session"}
            ),
        ),
    ):
        result = orch._assign_remote(
            agent_profile="developer",
            worker_message="Task",
            current_terminal_id="abcd1234",
            target_host="remote",
            working_directory=None,
            engine=None,
            model=None,
            use_worktree=False,
        )
    assert result["success"] is True
    assert result["memory_receipt_error"] == "memory_receipt_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("description", _DESCRIPTION_VALUES)
@pytest.mark.parametrize("remote", [False, True])
async def test_handoff_description_run_step_payload(description, remote):
    with (
        patch.object(
            orch,
            "_resolve_handoff_provider",
            return_value=orch.HandoffContext("kiro_cli", "cao-parent", None, None),
        ),
        patch.object(orch, "_resolve_target_base_url", return_value="http://remote:9889"),
        patch.object(orch, "_resolve_remote_provider", return_value="kiro_cli"),
        # The target_host arm probes the remote /health for the delegation ceiling
        # feature and sends the caller's own ceiling (PR #948); stubbed as in
        # test_remote_target.py. Harmless on the local (remote=False) arm.
        patch.object(orch, "_require_remote_delegation_ceiling", return_value=None),
        patch.object(orch, "_own_delegation_ceiling", return_value=["*"]),
        patch.object(
            orch.requests,
            "post",
            return_value=_description_response(
                {"terminal_id": "feed1234", "last_message": "Done", "status": "completed"}
            ),
        ) as post,
    ):
        result = await orch._handoff_impl(
            "developer", "Task", description=description, target_host="remote" if remote else None
        )
    assert result.success
    assert result.output == "Done"
    assert post.call_args.kwargs["json"]["description"] == normalize_description(
        description, truncate=True
    )


@pytest.mark.asyncio
async def test_handoff_early_creation_receives_description():
    with (
        patch.object(
            orch,
            "_resolve_handoff_provider",
            return_value=orch.HandoffContext("kiro_cli", "cao-parent", None, None),
        ),
        patch.object(orch, "_create_terminal", return_value=("feed1234", "kiro_cli")) as create,
        patch.object(orch, "_send_direct_input_handoff") as send,
    ):
        result = await orch._handoff_impl("developer", "Task", wait=False, description="Review")
    assert result.success
    assert create.call_args.kwargs["description"] == "Review"
    send.assert_called_once_with("feed1234", "kiro_cli", "Task")


@pytest.mark.parametrize("display_name", _DESCRIPTION_VALUES)
@pytest.mark.parametrize("existing", [False, True])
def test_worker_creation_display_name_query_param(display_name, existing):
    with (
        patch.object(orch, "_current_terminal_id", return_value="abcd1234" if existing else None),
        patch.object(orch, "_resolve_child_allowed_tools", return_value=None),
        patch.object(orch, "resolve_provider", return_value="kiro_cli"),
        patch.object(
            orch.requests,
            "get",
            return_value=_description_response(
                {"provider": "kiro_cli", "session_name": "cao-parent"}
            ),
        ),
        patch.object(
            orch.requests,
            "post",
            return_value=_description_response({"id": "feed1234", "provider": "kiro_cli"}),
        ) as post,
    ):
        assert orch._create_terminal("developer", display_name=display_name) == (
            "feed1234",
            "kiro_cli",
        )
    expected = normalize_display_name(display_name, truncate=True)
    assert post.call_args.kwargs["params"].get("display_name") == expected


@pytest.mark.parametrize("display_name", _DESCRIPTION_VALUES)
def test_remote_assignment_display_name_query_param(display_name):
    with (
        patch.dict(os.environ, {"CAO_ADVERTISED_URL": "http://supervisor:9889"}),
        patch.object(orch, "_resolve_target_base_url", return_value="http://remote:9889"),
        patch.object(orch, "_wait_remote_ready"),
        patch.object(orch, "_require_remote_delegation_ceiling", return_value=None),
        patch.object(orch, "_own_delegation_ceiling", return_value=["*"]),
        patch.object(
            orch.requests,
            "post",
            return_value=_description_response(
                {"id": "feed1234", "session_name": "cao-broker-name"}
            ),
        ) as post,
    ):
        result = orch._assign_remote(
            agent_profile="developer",
            worker_message="Task",
            current_terminal_id="abcd1234",
            target_host="remote",
            working_directory=None,
            engine=None,
            model=None,
            use_worktree=False,
            remote_session_name="cao-broker-name",
            display_name=display_name,
        )
    assert result["success"]
    expected = normalize_display_name(display_name, truncate=True)
    assert post.call_args.kwargs["params"].get("display_name") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("display_name", _DESCRIPTION_VALUES)
async def test_handoff_display_name_run_step_payload(display_name):
    with (
        patch.object(
            orch,
            "_resolve_handoff_provider",
            return_value=orch.HandoffContext("kiro_cli", "cao-parent", None, None),
        ),
        patch.object(
            orch.requests,
            "post",
            return_value=_description_response(
                {"terminal_id": "feed1234", "last_message": "Done", "status": "completed"}
            ),
        ) as post,
    ):
        result = await orch._handoff_impl("developer", "Task", display_name=display_name)
    assert result.success
    assert post.call_args.kwargs["json"]["display_name"] == normalize_display_name(
        display_name, truncate=True
    )


@pytest.mark.asyncio
async def test_handoff_early_creation_receives_display_name():
    with (
        patch.object(
            orch,
            "_resolve_handoff_provider",
            return_value=orch.HandoffContext("kiro_cli", "cao-parent", None, None),
        ),
        patch.object(orch, "_create_terminal", return_value=("feed1234", "kiro_cli")) as create,
        patch.object(orch, "_send_direct_input_handoff"),
    ):
        result = await orch._handoff_impl("developer", "Task", wait=False, display_name="Toast")
    assert result.success
    assert create.call_args.kwargs["display_name"] == "Toast"
