"""Tests for launch command."""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands.launch import (
    _HEADLESS_TASK_TIMEOUT,
    _READINESS_WAIT_TIMEOUT,
    _is_waiting_on_user,
    _parse_env_pairs,
    launch,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.utils.agent_profiles import ProfileSource


@pytest.fixture(autouse=True)
def _server_backend_unknown():
    """Launch probes the server's backend before creating (#745).

    These tests script ``api_http.get`` call by call, so the probe must not
    consume one of their responses. Unknown is the local-behavior answer;
    the remote-backend tests below override it.
    """
    with patch(
        "cli_agent_orchestrator.cli.commands.launch.server_terminal_backend", return_value=None
    ):
        yield


# ── Backend auto-detection (issue #308) ──────────────────────────────


def test_launch_syncs_backend_from_server_before_attach():
    """Non-headless launch calls sync_backend_from_server() before get_backend().

    Regression guard for #308: when ``cao-server --terminal herdr`` is used
    without config.json, the CLI must auto-detect the server's backend via
    /health rather than defaulting to tmux.
    """
    runner = CliRunner()
    call_order = []

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
        patch("cli_agent_orchestrator.cli.commands.launch.sync_backend_from_server") as mock_sync,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        def record_sync():
            call_order.append("sync")

        def record_attach(*a, **kw):
            call_order.append("attach")

        mock_sync.side_effect = record_sync
        mock_get_backend.return_value.attach_session.side_effect = record_attach

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        mock_sync.assert_called_once()
        assert call_order == ["sync", "attach"]


def test_launch_headless_does_not_sync_backend():
    """Headless launch skips sync_backend_from_server (no attach needed)."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.sync_backend_from_server") as mock_sync,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        result = runner.invoke(launch, ["--agents", "test-agent", "--headless", "--yolo"])

        assert result.exit_code == 0
        mock_sync.assert_not_called()


def test_launch_passes_cwd_by_default():
    """Test that launch command sends current working directory when not explicitly provided."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_get_backend.return_value.attach_session.return_value = None

        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        mock_post.assert_called_once()
        params = mock_post.call_args.kwargs["params"]
        assert "working_directory" in params
        assert params["working_directory"] == os.path.realpath(os.getcwd())


def test_launch_passes_explicit_working_directory():
    """Test that --working-directory is passed to the API when provided."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_get_backend.return_value.attach_session.return_value = None

        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        result = runner.invoke(
            launch,
            [
                "--agents",
                "test-agent",
                "--yolo",
                "--working-directory",
                "/remote/path",
            ],
        )

        assert result.exit_code == 0
        params = mock_post.call_args.kwargs["params"]
        assert params["working_directory"] == "/remote/path"


def test_launch_passes_explicit_kiro_engine():
    """The direct CLI surface forwards engine selection without changing provider selection."""
    runner = CliRunner()

    with patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post:
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        result = runner.invoke(
            launch, ["--agents", "test-agent", "--engine", "kas", "--headless", "--yolo"]
        )

    assert result.exit_code == 0
    assert mock_post.call_args.kwargs["params"]["engine"] == "kas"


def test_launch_headless_message_sends_to_terminal():
    """Headless+message hands MESSAGE to the server in the create body, then polls.

    Regression guard for caom-7it: the CLI used to create the session and then
    issue a SEPARATE ``POST /terminals/{id}/input``. When provider init outlived
    the client's read timeout on ``POST /sessions``, that second request never
    happened and MESSAGE was silently dropped. There must be exactly ONE POST,
    carrying ``initial_message``.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        poll_resp = MagicMock()
        poll_resp.raise_for_status.return_value = None
        poll_resp.json.return_value = {"status": "completed"}

        output_resp = MagicMock()
        output_resp.raise_for_status.return_value = None
        output_resp.json.return_value = {"output": "task done"}

        mock_get.side_effect = [_delivered_response(), poll_resp, output_resp]

        result = runner.invoke(
            launch,
            [
                "--agents",
                "test-agent",
                "--headless",
                "--yolo",
                "do something",
            ],
        )

        assert result.exit_code == 0
        assert "task done" in result.output
        # ONE POST: create session, with MESSAGE in the body. No follow-up
        # /terminals/{id}/input — the server delivers it off the deferred-init
        # path and re-submits if the TUI swallowed it.
        assert mock_post.call_count == 1
        assert mock_post.call_args.kwargs["json"]["initial_message"] == "do something"
        assert "/input" not in str(mock_post.call_args)
        # No client-side readiness gate either: the create response returns
        # before init finishes (status UNKNOWN), and poll_until_done handles it.
        mock_wait.assert_not_called()


def test_launch_invalid_provider():
    """Test launch with invalid provider."""
    runner = CliRunner()

    result = runner.invoke(launch, ["--agents", "test-agent", "--provider", "invalid-provider"])

    assert result.exit_code != 0
    assert "Invalid provider" in result.output


def test_launch_with_session_name():
    """Test launch with custom session name."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_get_backend.return_value.attach_session.return_value = None
        mock_post.return_value.json.return_value = {
            "session_name": "custom-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        result = runner.invoke(
            launch, ["--agents", "test-agent", "--session-name", "custom-session", "--yolo"]
        )

        assert result.exit_code == 0

        call_args = mock_post.call_args
        params = call_args.kwargs["params"]
        assert params["session_name"] == "custom-session"


def test_launch_request_exception():
    """Test launch handles RequestException."""
    runner = CliRunner()

    with patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post:
        import requests

        mock_post.side_effect = requests.exceptions.RequestException("Connection refused")

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code != 0
        assert "Failed to connect to cao-server" in result.output


def test_launch_generic_exception():
    """Test launch handles generic exception."""
    runner = CliRunner()

    with patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post:
        mock_post.side_effect = Exception("Unexpected error")

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code != 0
        assert "Unexpected error" in result.output


def test_launch_headless_mode():
    """Test launch in headless mode doesn't attach to the backend."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        result = runner.invoke(launch, ["--agents", "test-agent", "--headless", "--yolo"])

        assert result.exit_code == 0
        # In headless mode, attach_session should not be called
        mock_get_backend.return_value.attach_session.assert_not_called()


def test_launch_non_headless_waits_for_idle_before_attach():
    """Non-headless launch must wait for IDLE/COMPLETED before attaching.

    Regression guard for #220: attaching before the TUI finishes initializing
    races with input-handler wiring and silently drops keystrokes. The wait
    must be called with the terminal id before attach_session.
    """
    runner = CliRunner()

    call_order = []

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        def record_wait(*a, **kw):
            call_order.append("wait")
            return True

        def record_attach(*a, **kw):
            call_order.append("attach")

        mock_wait.side_effect = record_wait
        mock_get_backend.return_value.attach_session.side_effect = record_attach

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        mock_wait.assert_called_once()
        wait_args = mock_wait.call_args
        assert wait_args.args[0] == "test-terminal-id"
        assert call_order == ["wait", "attach"]


def test_launch_non_headless_attaches_even_if_wait_times_out():
    """Non-headless launch warns but still attaches if the idle wait times out.

    The wait is advisory: orphaning the session (by refusing to attach)
    would be worse than letting the user inspect a slow-initializing session.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = False
        mock_get_backend.return_value.attach_session.return_value = None

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        assert "did not reach idle within 120s" in result.output
        mock_get_backend.return_value.attach_session.assert_called_once_with("test-session")


# ── A screen that legitimately needs the operator is settled, not a stall ──
#
# A provider can finish init on a prompt only a human can answer (Codex's
# first-run login menu is the case that forced this). Such a screen never
# becomes IDLE on its own, so a readiness poll that accepts only
# {IDLE, COMPLETED} burned the full _READINESS_WAIT_TIMEOUT and then blamed
# init for a pane that was merely waiting — while telling the operator nothing
# about the sign-in they had to complete.


def test_readiness_poll_accepts_waiting_user_answer():
    """WAITING_USER_ANSWER is in the pre-attach target set.

    This is the assertion that matters: it pins the set itself, so narrowing it
    back to {IDLE, COMPLETED} fails here rather than only showing up as a 120s
    stall nothing in the suite waits around for.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
        patch("cli_agent_orchestrator.cli.commands.launch._is_waiting_on_user") as mock_waiting,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True
        mock_waiting.return_value = False
        mock_get_backend.return_value.attach_session.return_value = None

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        target_set = mock_wait.call_args[0][1]
        assert TerminalStatus.WAITING_USER_ANSWER in target_set, (
            "pre-attach poll must treat WAITING_USER_ANSWER as settled, or a "
            f"first-run sign-in stalls for {_READINESS_WAIT_TIMEOUT}s; got {target_set}"
        )
        # The pre-existing members must survive the widening.
        assert {TerminalStatus.IDLE, TerminalStatus.COMPLETED} <= target_set


def test_launch_tells_the_operator_when_the_pane_awaits_an_answer():
    """On a settled WAITING_USER_ANSWER the operator is told to finish it, not warned.

    The "did not reach idle" warning would be actively wrong here: init did
    finish, and the only thing outstanding is the human's answer.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
        patch("cli_agent_orchestrator.cli.commands.launch._is_waiting_on_user") as mock_waiting,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True
        mock_waiting.return_value = True
        mock_get_backend.return_value.attach_session.return_value = None

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        assert "waiting for an answer in the pane" in result.output
        assert "did not reach idle" not in result.output
        mock_get_backend.return_value.attach_session.assert_called_once_with("test-session")


def test_launch_stays_quiet_when_the_terminal_settles_idle():
    """The new hint must not fire on the ordinary path."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
        patch("cli_agent_orchestrator.cli.commands.launch._is_waiting_on_user") as mock_waiting,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True
        mock_waiting.return_value = False
        mock_get_backend.return_value.attach_session.return_value = None

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        assert "waiting for an answer" not in result.output
        assert "did not reach idle" not in result.output


def test_is_waiting_on_user_reads_the_live_status():
    """True only for WAITING_USER_ANSWER."""
    with patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            "status": TerminalStatus.WAITING_USER_ANSWER.value
        }
        assert _is_waiting_on_user("t1") is True

        mock_get.return_value.json.return_value = {"status": TerminalStatus.IDLE.value}
        assert _is_waiting_on_user("t1") is False


def test_is_waiting_on_user_swallows_transport_errors():
    """A blip must not turn a successful launch into "Failed to connect to cao-server".

    This helper only decides which advisory line to print, and it runs inside the
    command's ``RequestException`` handler — so letting one escape would report a
    connection failure to a server the poll just finished talking to.
    """
    import requests as _requests

    with patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get:
        mock_get.side_effect = _requests.exceptions.ConnectionError("boom")
        assert _is_waiting_on_user("t1") is False


@pytest.mark.parametrize("status_code", [201, 204, 400, 401, 404, 500, 503])
def test_is_waiting_on_user_ignores_a_non_200_even_with_a_waiting_body(status_code):
    """Only a 200 is believed — and the body must be a real dict to prove it.

    Leaving ``json()`` as an unconfigured MagicMock would make this pass on the
    isinstance guard alone, so deleting the status check would not fail any test.
    A concrete waiting body is what makes the status check the thing under test.
    """
    with patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get:
        mock_get.return_value.status_code = status_code
        mock_get.return_value.json.return_value = {
            "status": TerminalStatus.WAITING_USER_ANSWER.value
        }
        assert _is_waiting_on_user("t1") is False


@pytest.mark.parametrize("payload", [[], ["a"], None, "waiting_user_answer", 3])
def test_is_waiting_on_user_survives_a_200_that_is_not_a_json_object(payload):
    """A parseable-but-non-object body must not abort the launch.

    ``AttributeError`` from ``[].get`` is no kind of ``RequestException``, so
    without the isinstance check it escapes this function, reaches the command's
    generic handler, and exits 1 *after* ``POST /sessions`` has already created
    the session — orphaning it in tmux, which is the exact outcome the local
    except exists to prevent. Parametrized because each JSON scalar type reaches
    ``.get`` by a different route.
    """
    with patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = payload
        assert _is_waiting_on_user("t1") is False


def test_launch_workspace_confirmation_accepted():
    """Test workspace confirmation is shown for claude_code provider and accepted."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        # Provide 'y' input to accept the confirmation prompt
        result = runner.invoke(
            launch,
            ["--agents", "test-agent", "--provider", "claude_code", "--headless"],
            input="y\n",
        )

        assert result.exit_code == 0
        # New prompt format shows tool summary
        assert "launching on claude_code" in result.output
        assert "Allowed:" in result.output
        assert "Proceed?" in result.output
        mock_post.assert_called_once()


def test_launch_workspace_confirmation_declined():
    """Test workspace confirmation declined cancels launch."""
    runner = CliRunner()

    # Provide 'n' input to decline the confirmation prompt
    result = runner.invoke(
        launch, ["--agents", "test-agent", "--provider", "claude_code"], input="n\n"
    )

    assert result.exit_code != 0
    assert "Launch cancelled by user" in result.output


def test_launch_workspace_confirmation_skipped_with_yolo_flag():
    """Test --yolo flag skips workspace confirmation."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        result = runner.invoke(
            launch, ["--agents", "test-agent", "--provider", "claude_code", "--headless", "--yolo"]
        )

        assert result.exit_code == 0
        # --yolo shows warning but no confirmation prompt
        assert "Proceed?" not in result.output
        assert "WARNING" in result.output
        mock_post.assert_called_once()


def test_launch_workspace_confirmation_for_default_provider():
    """Test that default provider (kiro_cli) also triggers workspace confirmation."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        # Default provider is kiro_cli, which requires workspace confirmation
        result = runner.invoke(launch, ["--agents", "test-agent", "--headless"], input="y\n")

        assert result.exit_code == 0
        assert "launching on kiro_cli" in result.output
        assert "Proceed?" in result.output


def test_launch_yolo_sets_unrestricted_allowed_tools():
    """Test --yolo flag passes allowed_tools=* to the API."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        call_args = mock_post.call_args
        params = call_args.kwargs["params"]
        assert params["allowed_tools"] == "*"


def test_launch_allowed_tools_override():
    """Test --allowed-tools CLI flag overrides profile defaults."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        result = runner.invoke(
            launch,
            [
                "--agents",
                "test-agent",
                "--allowed-tools",
                "@cao-mcp-server",
                "--allowed-tools",
                "fs_read",
                "--headless",
            ],
            input="y\n",
        )

        assert result.exit_code == 0
        call_args = mock_post.call_args
        params = call_args.kwargs["params"]
        assert params["allowed_tools"] == "@cao-mcp-server,fs_read"


def test_launch_builtin_profile_resolves_role_defaults():
    """Test that launching a built-in profile resolves role-based allowedTools."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        # code_supervisor is a built-in profile with role=supervisor
        result = runner.invoke(
            launch,
            ["--agents", "code_supervisor", "--headless"],
            input="y\n",
        )

        assert result.exit_code == 0
        call_args = mock_post.call_args
        params = call_args.kwargs["params"]
        # Supervisor should only have MCP server tools
        assert "@cao-mcp-server" in params["allowed_tools"]


def test_launch_headless_message_does_not_gate_delivery_on_client_readiness():
    """Headless+message must not abort just because the CLI never saw IDLE.

    The old flow waited for IDLE client-side and raised "did not become ready"
    before sending — a launch that hit that branch dropped MESSAGE outright even
    though the terminal was alive and would have accepted it moments later. The
    server now owns readiness, so a never-IDLE reading from the CLI's own poll
    helper is irrelevant: MESSAGE is already in the create body.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = False

        poll_resp = MagicMock()
        poll_resp.raise_for_status.return_value = None
        poll_resp.json.return_value = {"status": "completed"}
        output_resp = MagicMock()
        output_resp.raise_for_status.return_value = None
        output_resp.json.return_value = {"output": "task done"}
        mock_get.side_effect = [_delivered_response(), poll_resp, output_resp]

        result = runner.invoke(
            launch,
            [
                "--agents",
                "test-agent",
                "--headless",
                "--yolo",
                "do something",
            ],
        )

        assert result.exit_code == 0
        assert "did not become ready" not in result.output
        assert mock_post.call_args.kwargs["json"]["initial_message"] == "do something"


def test_launch_headless_message_poll_error_status():
    """Test headless+message raises when terminal reaches error status during poll."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        poll_resp = MagicMock()
        poll_resp.raise_for_status.return_value = None
        poll_resp.json.return_value = {"status": "error"}
        mock_get.return_value = poll_resp

        result = runner.invoke(
            launch,
            [
                "--agents",
                "test-agent",
                "--headless",
                "--yolo",
                "do something",
            ],
        )

        assert result.exit_code != 0
        assert "ERROR" in result.output


def test_launch_headless_message_poll_processing_then_completed():
    """Test headless+message poll loop sleeps when status is processing before completing."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        processing_resp = MagicMock()
        processing_resp.raise_for_status.return_value = None
        processing_resp.json.return_value = {"status": "processing"}

        completed_resp = MagicMock()
        completed_resp.raise_for_status.return_value = None
        completed_resp.json.return_value = {"status": "completed"}

        output_resp = MagicMock()
        output_resp.raise_for_status.return_value = None
        output_resp.json.return_value = {"output": "done"}

        mock_get.side_effect = [_delivered_response(), processing_resp, completed_resp, output_resp]

        result = runner.invoke(
            launch,
            [
                "--agents",
                "test-agent",
                "--headless",
                "--yolo",
                "do something",
            ],
        )

        assert result.exit_code == 0
        assert "done" in result.output


def test_launch_honors_profile_provider_when_flag_not_given():
    """When --provider is not passed, provider is omitted from POST params (server resolves it)."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch(
            "cli_agent_orchestrator.utils.agent_profiles.resolve_provider",
            return_value="claude_code",
        ) as mock_resolve,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        result = runner.invoke(
            launch,
            ["--agents", "code_supervisor", "--headless"],
            input="y\n",
        )

        assert result.exit_code == 0
        mock_resolve.assert_called_once()
        params = mock_post.call_args.kwargs["params"]
        # provider is NOT sent — server-side resolution handles it
        assert "provider" not in params


def test_launch_yolo_still_resolves_profile_provider():
    """--yolo must not swallow ``provider:`` in the agent profile frontmatter.

    Regression guard for #239: ``resolve_provider`` previously lived inside
    the ``else`` branch of the permission-resolution conditional and never
    fired when ``--yolo`` took the first branch, breaking heterogeneous-
    panelist workflows where each agent profile pins a specific CLI.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
        patch(
            "cli_agent_orchestrator.utils.agent_profiles.resolve_provider",
            return_value="claude_code",
        ) as mock_resolve,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        result = runner.invoke(launch, ["--agents", "codex_panelist", "--yolo"])

        assert result.exit_code == 0
        # Provider resolution must run even on the --yolo branch.
        mock_resolve.assert_called_once_with("codex_panelist", "kiro_cli")
        # The kiro_cli-specific yolo warning text must NOT appear, because
        # the profile's provider ("claude_code") was honoured.
        assert "consent dialog will be auto-answered" not in result.output


def test_launch_allowed_tools_still_resolves_profile_provider():
    """--allowed-tools must also not swallow ``provider:`` in the profile."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch(
            "cli_agent_orchestrator.utils.agent_profiles.resolve_provider",
            return_value="copilot_cli",
        ) as mock_resolve,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        result = runner.invoke(
            launch,
            [
                "--agents",
                "copilot_panelist",
                "--allowed-tools",
                "fs_read",
                "--headless",
            ],
            input="y\n",
        )

        assert result.exit_code == 0
        mock_resolve.assert_called_once_with("copilot_panelist", "kiro_cli")
        # Local prompts must reflect the resolved provider, not the default.
        assert "launching on copilot_cli" in result.output


def test_launch_explicit_provider_skips_profile_resolution():
    """An explicit --provider flag wins over the profile's provider field.

    ``resolve_provider`` should not be invoked at all when the operator names
    a provider on the command line.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
        patch("cli_agent_orchestrator.utils.agent_profiles.resolve_provider") as mock_resolve,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        result = runner.invoke(
            launch,
            ["--agents", "codex_panelist", "--yolo", "--provider", "claude_code"],
        )

        assert result.exit_code == 0
        mock_resolve.assert_not_called()
        # Explicit provider IS sent to the API in this path.
        params = mock_post.call_args.kwargs["params"]
        assert params["provider"] == "claude_code"


def test_launch_yolo_falls_back_to_default_when_profile_lacks_provider():
    """When the profile has no ``provider`` key, ``--yolo`` falls back to
    DEFAULT_PROVIDER. ``resolve_provider`` handles this by returning the
    fallback it was given, so the trailing local fallback is unnecessary."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
        patch(
            "cli_agent_orchestrator.utils.agent_profiles.resolve_provider",
            return_value="kiro_cli",  # fallback returned because profile has no provider
        ),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        # The kiro_cli-specific yolo warning IS expected here because the
        # profile didn't override and the fallback is kiro_cli.
        assert "consent dialog will be auto-answered" in result.output


# ── --env forwarded env vars (issue #248) ────────────────────────────


class TestParseEnvPairs:
    """``_parse_env_pairs`` validates --env at the CLI boundary so a value
    that would be silently dropped server-side is rejected up front."""

    def test_valid_pairs_parsed(self):
        assert _parse_env_pairs(["FOO=bar", "AWS_REGION=us-west-2"]) == {
            "FOO": "bar",
            "AWS_REGION": "us-west-2",
        }

    def test_value_with_equals_preserved(self):
        # Split on first '=' only — values may legitimately contain '='.
        assert _parse_env_pairs(["URL=https://x?a=1&b=2"]) == {"URL": "https://x?a=1&b=2"}

    def test_empty_value_allowed(self):
        assert _parse_env_pairs(["EMPTY="]) == {"EMPTY": ""}

    @pytest.mark.parametrize("bad", ["NO_EQUALS", "", "=value_with_no_key"])
    def test_invalid_format_rejected(self, bad):
        import click as _click

        with pytest.raises(_click.ClickException):
            _parse_env_pairs([bad])

    @pytest.mark.parametrize("key", ["1FOO", "FÖÖ", "BAD-KEY", "WITH SPACE"])
    def test_bad_key_rejected(self, key):
        import click as _click

        with pytest.raises(_click.ClickException, match="--env key must match"):
            _parse_env_pairs([f"{key}=x"])

    @pytest.mark.parametrize("blocked", ["CLAUDE_SECRET=x", "CODEX_TOKEN=x", "__MISE_X=y"])
    def test_blocked_prefix_rejected(self, blocked):
        import click as _click

        with pytest.raises(_click.ClickException, match="blocked prefix"):
            _parse_env_pairs([blocked])

    def test_allowlisted_claude_auth_var_passes(self):
        # The 6 CLAUDE_CODE_USE_* / SKIP_* auth vars are explicitly allowed
        # through despite matching the CLAUDE prefix — same allowlist as
        # TmuxClient inherits at the server boundary.
        assert _parse_env_pairs(["CLAUDE_CODE_USE_BEDROCK=1"]) == {"CLAUDE_CODE_USE_BEDROCK": "1"}

    def test_value_at_cap_rejected(self):
        import click as _click

        with pytest.raises(_click.ClickException, match="exceeds 2048 bytes"):
            _parse_env_pairs(["BIG=" + ("x" * 2048)])

    def test_value_under_cap_accepted(self):
        assert _parse_env_pairs(["SMALL=" + ("x" * 2047)]) == {"SMALL": "x" * 2047}

    def test_nul_byte_value_rejected(self):
        # Shared-validator rule now protects --env too (no drift): a NUL value
        # is rejected at the CLI boundary as a --env error.
        import click as _click

        with pytest.raises(_click.ClickException, match="NUL byte"):
            _parse_env_pairs(["TOKEN=bad\x00value"])

    def test_non_utf8_value_rejected(self):
        import click as _click

        with pytest.raises(_click.ClickException, match="not valid UTF-8"):
            _parse_env_pairs(["X=\ud800"])

    def test_too_many_entries_rejected(self):
        import click as _click

        pairs = [f"K{i}=x" for i in range(257)]
        with pytest.raises(_click.ClickException, match="exceeds the limit"):
            _parse_env_pairs(pairs)


def test_launch_forwards_env_in_json_body_not_url():
    """``--env`` values travel in the request body so secrets do not leak
    into cao-server's HTTP access log. Issue #248."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        result = runner.invoke(
            launch,
            [
                "--agents",
                "test-agent",
                "--yolo",
                "--env",
                "MNEMOSYNE_DIR=/root/mnemosyne",
                "--env",
                "ISAAC_CHANNEL=room:engineering",
            ],
        )

        assert result.exit_code == 0
        kwargs = mock_post.call_args.kwargs
        # env vars must NOT appear in query params
        assert "env_vars" not in kwargs["params"]
        assert "MNEMOSYNE_DIR" not in kwargs["params"]
        # env vars travel under the embedded ``env_vars`` body key
        assert kwargs["json"] == {
            "env_vars": {
                "MNEMOSYNE_DIR": "/root/mnemosyne",
                "ISAAC_CHANNEL": "room:engineering",
            },
            "inject_memory_at_start": True,
        }


def test_interactive_launch_without_env_sends_only_start_memory_signal():
    """A launch with no --env sends only its explicit start-memory signal."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        mock_wait.return_value = True

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        assert mock_post.call_args.kwargs["json"] == {"inject_memory_at_start": True}


def test_launch_rejects_blocked_env_prefix_before_calling_api():
    """A blocked --env prefix must fail at the CLI boundary, before any
    POST is issued — operator gets an actionable error instead of a
    silent server-side drop."""
    runner = CliRunner()

    with patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post:
        result = runner.invoke(
            launch,
            ["--agents", "test-agent", "--yolo", "--env", "CLAUDE_SESSION_ID=abc"],
        )

        assert result.exit_code != 0
        assert "blocked prefix" in result.output
        mock_post.assert_not_called()


def test_launch_omp_requires_workspace_confirmation():
    runner = CliRunner()
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None

        result = runner.invoke(
            launch,
            ["--agents", "test-agent", "--provider", "omp", "--headless"],
            input="y\n",
        )

    assert result.exit_code == 0
    assert "launching on omp" in result.output
    assert "Proceed?" in result.output
    mock_post.assert_called_once()


def test_grok_cli_requires_workspace_access_confirmation():
    from cli_agent_orchestrator.cli.commands.launch import (
        PROVIDERS_REQUIRING_WORKSPACE_ACCESS,
    )

    assert "grok_cli" in PROVIDERS_REQUIRING_WORKSPACE_ACCESS


def test_minimax_code_requires_workspace_access_confirmation():
    from cli_agent_orchestrator.cli.commands.launch import (
        PROVIDERS_REQUIRING_WORKSPACE_ACCESS,
    )

    assert "mcode" in PROVIDERS_REQUIRING_WORKSPACE_ACCESS


def test_vibe_requires_workspace_access_confirmation():
    """Vibe reads and writes the workspace, so `cao launch` asks before it starts."""
    from cli_agent_orchestrator.cli.commands.launch import (
        PROVIDERS_REQUIRING_WORKSPACE_ACCESS,
    )

    assert "vibe" in PROVIDERS_REQUIRING_WORKSPACE_ACCESS


# ── Server-side initial_message delivery (caom-7it) ────────────────────


def _delivered_response(status="processing"):
    """``GET /terminals/{id}`` once the server has confirmed the initial delivery."""
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"status": status, "initial_delivery": {"state": "delivered"}}
    return resp


def _pending_response(status="unknown"):
    """``GET /terminals/{id}`` while the server is still initializing/delivering."""
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"status": status, "initial_delivery": {"state": "pending"}}
    return resp


def _failed_delivery_response(kind, message, status="waiting_user_answer"):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "status": status,
        "initial_delivery": {"state": "failed", "kind": kind, "message": message},
    }
    return resp


def _create_session_response():
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "session_name": "test-session",
        "id": "test-terminal-id",
        "name": "test-terminal",
    }
    return resp


def test_launch_create_call_keeps_mcp_request_timeout():
    """``POST /sessions`` stays on the ordinary ``mcp_request_timeout``.

    Widening this instead of moving delivery server-side was the wrong fix: it
    raises requests' CONNECT timeout as well (``timeout=`` is a single scalar,
    so a dead server takes minutes to report), and it only helps callers that
    happen to be this CLI. With ``initial_message`` in the body the server
    returns before init even starts, so no widening is needed at all.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
        patch("cli_agent_orchestrator.cli.commands.launch.get_server_settings") as mock_settings,
    ):
        mock_settings.return_value = {"mcp_request_timeout": 30, "provider_init_timeout": 60}
        mock_post.return_value = _create_session_response()

        poll_resp = MagicMock()
        poll_resp.raise_for_status.return_value = None
        poll_resp.json.return_value = {"status": "completed"}
        output_resp = MagicMock()
        output_resp.raise_for_status.return_value = None
        output_resp.json.return_value = {"output": "task done"}
        mock_get.side_effect = [_delivered_response(), poll_resp, output_resp]

        result = runner.invoke(
            launch, ["--agents", "test-agent", "--headless", "--yolo", "do something"]
        )

        assert result.exit_code == 0
        assert mock_post.call_args.kwargs["timeout"] == 30
        # The /output read is an ordinary request too.
        assert mock_get.call_args_list[-1].kwargs["timeout"] == 30


def test_launch_non_headless_create_covers_synchronous_provider_init():
    """Issue #710: the create the server answers only AFTER init needs an
    init-sized budget, not ``mcp_request_timeout``.

    Non-headless sends no ``initial_message`` (it attaches instead), and
    ``POST /sessions`` defers initialization only when one is present -- so this
    POST does not come back until ``provider.initialize()`` returns. At 30s
    against a 60s-and-up init budget a successful launch surfaced as a
    ReadTimeout while cao-server went on building the session; the Codex
    first-run login menu is the case that forced a provider-side workaround for
    it (see ``providers/codex.py``).

    Only the READ half is widened: ``timeout=`` as a scalar covers connect too,
    so a dead server would otherwise take minutes to report -- the objection
    recorded in ``test_launch_create_call_keeps_mcp_request_timeout``, which
    pins the deferred (headless) path at 30s and must keep passing.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
        patch("cli_agent_orchestrator.cli.commands.launch.get_server_settings") as mock_settings,
    ):
        mock_settings.return_value = {"mcp_request_timeout": 30, "provider_init_timeout": 60}
        mock_post.return_value = _create_session_response()
        mock_wait.return_value = True
        mock_get_backend.return_value.attach_session.return_value = None

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

        assert result.exit_code == 0
        timeout = mock_post.call_args.kwargs["timeout"]
        assert isinstance(timeout, tuple), f"expected a (connect, read) tuple, got {timeout!r}"
        connect, read = timeout
        assert connect == 5.0
        # Must exceed a single provider_init_timeout, because a successful init
        # spans several of them.
        assert read > 60


def test_launch_non_headless_create_timeout_follows_provider_init_timeout():
    """Raising ``provider_init_timeout`` must move the client budget with it.

    The property that distinguishes a derivation from a second hard-coded
    constant -- which is the drift issue #710 asked to remove.
    """
    runner = CliRunner()

    reads = []
    for init_timeout in (60, 240):
        with (
            patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
            patch("cli_agent_orchestrator.cli.commands.launch.get_backend") as mock_get_backend,
            patch(
                "cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status"
            ) as mock_wait,
            patch(
                "cli_agent_orchestrator.cli.commands.launch.get_server_settings"
            ) as mock_settings,
        ):
            mock_settings.return_value = {
                "mcp_request_timeout": 30,
                "provider_init_timeout": init_timeout,
            }
            mock_post.return_value = _create_session_response()
            mock_wait.return_value = True
            mock_get_backend.return_value.attach_session.return_value = None

            result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])
            assert result.exit_code == 0
            reads.append(mock_post.call_args.kwargs["timeout"][1])

    assert reads[1] > reads[0]


def test_launch_headless_message_travels_in_body_not_query_string():
    """MESSAGE must not land in the URL: prompts are large (414 risk) and are
    routinely captured verbatim in HTTP access logs and traces. Same reason
    ``--env`` values were moved into the body in issue #248."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
    ):
        mock_post.return_value = _create_session_response()

        poll_resp = MagicMock()
        poll_resp.raise_for_status.return_value = None
        poll_resp.json.return_value = {"status": "completed"}
        output_resp = MagicMock()
        output_resp.raise_for_status.return_value = None
        output_resp.json.return_value = {"output": ""}
        mock_get.side_effect = [_delivered_response(), poll_resp, output_resp]

        result = runner.invoke(
            launch, ["--agents", "test-agent", "--headless", "--yolo", "secret prompt"]
        )

        assert result.exit_code == 0
        assert mock_post.call_args.kwargs["json"]["initial_message"] == "secret prompt"
        assert "message" not in mock_post.call_args.kwargs["params"]
        assert "secret prompt" not in str(mock_post.call_args.kwargs["params"])


def test_launch_headless_message_shares_body_with_forwarded_env():
    """``initial_message`` and ``env_vars`` are both body fields on
    ``CreateSessionBody`` — passing both must not drop either."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
    ):
        mock_post.return_value = _create_session_response()

        poll_resp = MagicMock()
        poll_resp.raise_for_status.return_value = None
        poll_resp.json.return_value = {"status": "completed"}
        output_resp = MagicMock()
        output_resp.raise_for_status.return_value = None
        output_resp.json.return_value = {"output": ""}
        mock_get.side_effect = [_delivered_response(), poll_resp, output_resp]

        result = runner.invoke(
            launch,
            [
                "--agents",
                "test-agent",
                "--headless",
                "--yolo",
                "--env",
                "AWS_PROFILE=dev",
                "do something",
            ],
        )

        assert result.exit_code == 0
        body = mock_post.call_args.kwargs["json"]
        assert body["initial_message"] == "do something"
        assert body["env_vars"] == {"AWS_PROFILE": "dev"}


def test_launch_async_returns_without_sending_input():
    """``--async`` must not fall back to a client-side send or wait for IDLE first;
    the server delivers MESSAGE once init completes. It returns once the server
    reports that delivery as confirmed (round-9 review, P1)."""
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
        patch("cli_agent_orchestrator.cli.commands.launch.poll_until_done") as mock_poll,
    ):
        mock_post.return_value = _create_session_response()
        mock_get.return_value = _delivered_response()

        result = runner.invoke(
            launch,
            ["--agents", "test-agent", "--headless", "--async", "--yolo", "do something"],
        )

        assert result.exit_code == 0
        assert "Running in background" in result.output
        assert mock_post.call_count == 1
        assert mock_post.call_args.kwargs["json"]["initial_message"] == "do something"
        assert "/input" not in str(mock_post.call_args)
        mock_wait.assert_not_called()
        mock_poll.assert_not_called()
        # The only GET is the delivery-verdict poll, never /output.
        assert all("/output" not in str(c) for c in mock_get.call_args_list)


class TestAsyncLaunchWaitsForADurableDeliveryOutcome:
    """Round-9 review (haofeif), P1: ``--async`` must not report success before
    delivery has an observable durable outcome.

    The previous head exited 0 the moment ``POST /sessions`` returned, so a
    later init failure was log-only, a startup WAITING_USER_ANSWER silently
    dropped the pending message, and a server restart lost the in-memory task
    with nothing to tell the caller. The CLI now waits on the terminal row's
    ``initial_delivery`` verdict: pending -> delivered (exit 0) or failed with
    a reason (exit non-zero).
    """

    def _invoke(self, mock_get_sequence, extra_args=()):
        runner = CliRunner()
        with (
            patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
            patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
            patch("cli_agent_orchestrator.cli.commands.launch.poll_until_done") as mock_poll,
            patch("cli_agent_orchestrator.utils.terminal.time.sleep"),
        ):
            mock_post.return_value = _create_session_response()
            mock_get.side_effect = mock_get_sequence
            result = runner.invoke(
                launch,
                ["--agents", "test-agent", "--headless", "--async", "--yolo", "do something"]
                + list(extra_args),
            )
        return result, mock_get, mock_poll

    def test_async_waits_through_pending_until_delivered(self):
        result, mock_get, mock_poll = self._invoke(
            [_pending_response(), _pending_response("idle"), _delivered_response()]
        )
        assert result.exit_code == 0, result.output
        assert "delivered" in result.output
        # Three polls: two pending readings were not enough to return.
        assert mock_get.call_count == 3
        mock_poll.assert_not_called()

    def test_async_init_failure_exits_non_zero_with_the_reason(self):
        failed = MagicMock()
        failed.raise_for_status.return_value = None
        failed.json.return_value = {
            "status": "error",
            "initial_delivery": {
                "state": "failed",
                "kind": "provider_init_error",
                "message": "Worker test-terminal-id failed to initialize: boom",
            },
            "deferred_init_failure": {"kind": "provider_init_error", "message": "boom"},
        }
        result, _, _ = self._invoke([_pending_response(), failed])
        assert result.exit_code != 0
        # The handler that writes provider_init_error also covers a failure after
        # the send, so the CLI does not claim the message was not delivered (#882).
        assert "was not confirmed (provider_init_error)" in result.output
        assert "failed to initialize: boom" in result.output
        assert "Running in background" not in result.output

    def test_async_provider_exit_before_the_send_says_not_delivered(self):
        """``provider_exited`` is the one kind written only when nothing was typed."""
        result, _, _ = self._invoke(
            [
                _pending_response(),
                _failed_delivery_response(
                    "provider_exited", "provider process exited; nothing was typed into the pane."
                ),
            ]
        )
        assert result.exit_code != 0
        assert "Initial message was not delivered" in result.output
        assert "(provider_exited)" in result.output
        assert "was not confirmed" not in result.output

    def test_async_startup_prompt_surfaces_instead_of_dropping_the_message(self):
        result, _, _ = self._invoke(
            [
                _pending_response(),
                _failed_delivery_response(
                    "waiting_user_answer",
                    "Worker test-terminal-id is waiting on an interactive prompt; the "
                    "initial message was not delivered.",
                ),
            ]
        )
        assert result.exit_code != 0
        assert "waiting_user_answer" in result.output
        assert "interactive prompt" in result.output

    def test_async_error_status_before_any_verdict_exits_non_zero(self):
        errored = MagicMock()
        errored.raise_for_status.return_value = None
        errored.json.return_value = {
            "status": "error",
            "initial_delivery": {"state": "pending"},
            "deferred_init_failure": {"kind": "interrupted_init", "message": "server restarted"},
        }
        result, _, _ = self._invoke([errored])
        assert result.exit_code != 0
        assert "ERROR" in result.output
        assert "server restarted" in result.output


def test_launch_headless_no_message_omits_initial_message():
    """A headless launch with no MESSAGE must not put the terminal on the
    deferred-init path — it has nothing to deliver, and deferring would report
    UNKNOWN instead of IDLE to a caller that expects a ready terminal. It does
    ask the server for launch-time memory because there will be no first message."""
    runner = CliRunner()

    with patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post:
        mock_post.return_value = _create_session_response()

        result = runner.invoke(launch, ["--agents", "test-agent", "--headless", "--yolo"])

        assert result.exit_code == 0
        body = mock_post.call_args.kwargs["json"]
        assert "initial_message" not in body
        assert body["inject_memory_at_start"] is True


def test_launch_non_headless_does_not_defer_init():
    """The attach path never sent MESSAGE and must not start now.

    Deferring init here would leave the pre-attach readiness poll racing the
    agent's first turn: the terminal reports UNKNOWN until init finishes and
    then goes straight to PROCESSING, so the wait for IDLE would usually expire
    and print a spurious "did not reach idle" warning before attaching.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch("cli_agent_orchestrator.cli.commands.launch.sync_backend_from_server"),
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status") as mock_wait,
    ):
        mock_post.return_value = _create_session_response()
        mock_wait.return_value = True

        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo", "do something"])

        assert result.exit_code == 0
        body = mock_post.call_args.kwargs["json"]
        assert "initial_message" not in body
        assert body["inject_memory_at_start"] is True
        assert mock_post.call_count == 1


def test_launch_headless_task_budget_starts_at_confirmed_delivery():
    """Round-9 review (haofeif), P2: init must not eat the task's budget.

    The previous head folded a flat 120s init allowance into one combined wait
    with the 300s task budget. Supported providers can legitimately spend more
    than 120s initializing, so a valid init consumed task time (or blew the
    client deadline while the server went on to run the task, and a retry
    duplicated the work). Now the CLI first waits for the server's delivery
    verdict with an allowance derived from the provider's init timeout, and
    only then starts the task budget.
    """
    runner = CliRunner()

    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.get") as mock_get,
        patch("cli_agent_orchestrator.cli.commands.launch.wait_for_initial_delivery") as mock_wait,
        patch("cli_agent_orchestrator.cli.commands.launch.poll_until_done") as mock_poll,
        patch("cli_agent_orchestrator.cli.commands.launch.get_server_settings") as mock_settings,
    ):
        mock_settings.return_value = {"mcp_request_timeout": 30, "provider_init_timeout": 60}
        mock_post.return_value = _create_session_response()
        output_resp = MagicMock()
        output_resp.raise_for_status.return_value = None
        output_resp.json.return_value = {"output": "task done"}
        mock_get.return_value = output_resp
        order = []
        mock_wait.side_effect = lambda *a, **k: order.append("delivery") or {}
        mock_poll.side_effect = lambda *a, **k: order.append("task")

        result = runner.invoke(
            launch, ["--agents", "test-agent", "--headless", "--yolo", "do something"]
        )

        assert result.exit_code == 0, result.output
        assert order == ["delivery", "task"], "task budget started before delivery was confirmed"
        # Init allowance at the stock T=60: the Antigravity-shaped fixed floor
        # (10 + 2*180) exceeds the linear 4*T, plus the confirm loop.
        mock_wait.assert_called_once_with("test-terminal-id", timeout=10 + 2 * 180 + 60)
        # Task budget is the task's alone -- no init allowance folded in.
        mock_poll.assert_called_once_with("test-terminal-id", timeout=_HEADLESS_TASK_TIMEOUT)


def _restricted_launch(provider: str):
    runner = CliRunner()
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        return runner.invoke(
            launch,
            [
                "--agents",
                "test-agent",
                "--provider",
                provider,
                "--allowed-tools",
                "fs_read",
                "--headless",
            ],
            input="y\n",
        )


def test_launch_gate_names_native_enforcement():
    result = _restricted_launch("claude_code")
    assert result.exit_code == 0
    assert "Enforcement: native" in result.output
    assert "WARNING: this provider does not enforce" not in result.output


_DOCS = Path(__file__).resolve().parents[3] / "docs" / "tool-restrictions.md"

# The Blocked line `cao launch` prints for the developer default on Claude Code:
# only Claude Code's own messaging and agent tools, which every restricted grant
# loses. It used to read "(none)" while the argv still cut these.
_DEVELOPER_BLOCKED = (
    "  Blocked:  CronCreate, CronDelete, CronList, EnterWorktree, ExitWorktree, "
    "FetchInboxMessage, ListAgents, RemoteTrigger, ScheduleWakeup, SendFile, "
    "SendMessage, TeamCreate, TeamDelete, Workflow"
)


def _launch_with_tools(provider: str, tools):
    runner = CliRunner()
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        args = ["--agents", "test-agent", "--provider", provider, "--headless"]
        for tool in tools:
            args += ["--allowed-tools", tool]
        return runner.invoke(launch, args, input="y\n")


def _blocked_line(output: str) -> str:
    lines = [line for line in output.splitlines() if line.startswith("  Blocked:  ")]
    assert len(lines) == 1, output
    return lines[0]


def _docs_blocked_line(allowed_line: str) -> str:
    lines = _DOCS.read_text(encoding="utf-8").splitlines()
    index = lines.index(allowed_line)
    assert lines[index + 1].startswith("  Blocked:  ")
    return lines[index + 1]


def test_launch_gate_blocked_line_for_the_claude_code_developer_default():
    tools = ["@builtin", "fs_*", "execute_bash", "web_fetch", "@cao-mcp-server"]
    result = _launch_with_tools("claude_code", tools)
    assert result.exit_code == 0, result.output
    assert _blocked_line(result.output) == _DEVELOPER_BLOCKED


@pytest.mark.parametrize(
    "tools",
    [
        ["@cao-mcp-server", "fs_read", "fs_list"],
        ["@builtin", "fs_*", "execute_bash", "web_fetch", "@cao-mcp-server"],
    ],
)
def test_launch_gate_blocked_line_matches_the_docs_example(tools):
    """docs/tool-restrictions.md shows these two prompts; they must stay true."""
    result = _launch_with_tools("claude_code", tools)
    assert result.exit_code == 0, result.output
    assert _blocked_line(result.output) == _docs_blocked_line("  Allowed:  " + ", ".join(tools))


@pytest.mark.parametrize(
    ("tools", "blocked"),
    [
        # A shell grant keeps URL access from the shell, so only web_fetch is hidden.
        (
            ["@cao-mcp-server", "fs_read", "execute_bash"],
            "grep, list, web_fetch, write, built-in MCP servers",
        ),
        (["@cao-mcp-server", "fs_read"], "grep, list, shell, url, write, built-in MCP servers"),
        (["@cao-mcp-server", "fs_read", "execute_bash", "web_fetch"], "grep, list, write"),
    ],
)
def test_launch_gate_blocked_line_names_the_copilot_rules_that_apply(tools, blocked):
    """The Copilot summary names what the provider's flags block, not the raw mapping."""
    result = _launch_with_tools("copilot_cli", tools)
    assert result.exit_code == 0, result.output
    assert _blocked_line(result.output) == f"  Blocked:  {blocked}"


def test_launch_gate_warns_when_the_provider_cannot_enforce():
    """A restricted profile on cursor_cli runs unrestricted; the gate must say so
    instead of showing a Blocked list that looks real."""
    result = _restricted_launch("cursor_cli")
    assert result.exit_code == 0
    assert "Enforcement: none" in result.output
    assert "WARNING: this provider does not enforce the Blocked list" in result.output
    # No TOOL_MAPPING entry means an empty deny list; it must not read as "(none)".
    assert "Blocked:  (none)" not in result.output
    assert "not translated for this provider" in result.output


def test_launch_gate_qualifies_opencode_install_time_enforcement():
    """opencode enforces the permission block `cao install` wrote and ignores the
    list resolved at launch, and it has no TOOL_MAPPING, so the deny list is
    always empty. The gate must not attach the native promise to the requested
    list or print an empty Blocked list as `(none)`."""
    result = _restricted_launch("opencode_cli")
    assert result.exit_code == 0
    assert "Enforcement: native at install time" in result.output
    assert "launch overrides do not change it" in result.output
    assert "Blocked:  (none)" not in result.output
    assert "set at install time from the installed agent's policy" in result.output
    assert "WARNING: this provider does not enforce" not in result.output


def test_launch_gate_on_unrestricted_opencode_still_names_the_installed_policy():
    """An unrestricted request does not loosen opencode either: what runs is the
    installed agent's permission block, so the gate says so for ["*"] too."""
    runner = CliRunner()
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {"session_name": "s", "name": "t"}
        mock_post.return_value.raise_for_status.return_value = None
        result = runner.invoke(
            launch,
            ["--agents", "a", "--provider", "opencode_cli", "--allowed-tools", "*", "--headless"],
            input="y\n",
        )
    assert result.exit_code == 0, result.output
    assert "Enforcement: native at install time" in result.output
    assert "set at install time from the installed agent's policy" in result.output


def test_describe_enforcement_distinguishes_install_time_from_runtime_native():
    from cli_agent_orchestrator.utils.enforcement import describe_enforcement, is_install_time

    assert is_install_time("opencode_cli") is True
    assert is_install_time("claude_code") is False
    assert describe_enforcement("opencode_cli", ["fs_read"]).startswith("native at install time")
    assert (
        describe_enforcement("claude_code", ["fs_read"])
        == "native (the provider refuses blocked tools)"
    )
    # An unrestricted request on opencode still describes where the policy lives.
    assert describe_enforcement("opencode_cli", ["*"]).startswith("native at install time")


def test_launch_gate_marks_prompt_only_enforcement():
    result = _restricted_launch("codex")
    assert result.exit_code == 0
    assert "Enforcement: prompt-only" in result.output
    assert "WARNING: this provider does not enforce" in result.output


def test_auto_approve_help_does_not_claim_enforcement():
    runner = CliRunner()
    result = runner.invoke(launch, ["--help"])
    flat = " ".join(result.output.split())  # click re-wraps help text
    assert "restrictions still enforced" not in flat
    assert "Does not change the tool policy" in flat


def test_launch_gate_names_kiro_install_time_enforcement():
    """Kiro enforces the installed agent JSON's `tools`, written by `cao install`
    from the profile; the list resolved at launch does not change it. The gate
    says so and prints no "does not enforce" warning for a restricted profile."""
    with patch(
        "cli_agent_orchestrator.cli.commands.launch.kiro_install_predates_native_enforcement",
        return_value=False,
    ):
        result = _restricted_launch("kiro_cli")
    assert result.exit_code == 0
    assert "Enforcement: native at install time" in result.output
    assert "set at install time from the installed agent's policy" in result.output
    assert "WARNING: this provider does not enforce" not in result.output
    assert "WARNING: the installed Kiro agent" not in result.output


def test_launch_gate_warns_when_the_installed_kiro_agent_predates_native_enforcement():
    """An agent JSON with tools ["*"] was written before CAO put the policy into
    `tools`; the restriction the gate prints is not what the agent runs with, so
    the gate must say so and name the reinstall command."""
    with patch(
        "cli_agent_orchestrator.cli.commands.launch.kiro_install_predates_native_enforcement",
        return_value=True,
    ) as stale:
        result = _restricted_launch("kiro_cli")
    assert result.exit_code == 0
    stale.assert_called_once_with("test-agent", ["fs_read"])
    assert "WARNING: the installed Kiro agent 'test-agent' has tools" in result.output
    assert "cao install test-agent --provider kiro_cli" in result.output


def test_launch_reports_an_escaping_kiro_policy_path(tmp_path, monkeypatch):
    kiro_dir = tmp_path / "agents"
    kiro_dir.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"tools": ["*"]}')
    (kiro_dir / "test-agent.json").symlink_to(outside)
    monkeypatch.setattr("cli_agent_orchestrator.services.install_service.KIRO_AGENTS_DIR", kiro_dir)

    result = _restricted_launch("kiro_cli")

    assert result.exit_code != 0
    assert "beneath the agent directory" in result.output
    assert "launched successfully" not in result.output


def test_launch_yolo_on_kiro_says_it_does_not_widen_the_tool_set():
    runner = CliRunner()
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
    ):
        mock_post.return_value.json.return_value = {"session_name": "s", "name": "t"}
        mock_post.return_value.raise_for_status.return_value = None
        result = runner.invoke(
            launch,
            ["--agents", "a", "--provider", "kiro_cli", "--yolo", "--headless"],
        )
    assert result.exit_code == 0, result.output
    assert "--yolo does not widen kiro_cli's tool set" in result.output
    assert "re-run 'cao install'" in result.output


def test_launch_init_allowance_follows_the_profile_init_timeout():
    """A profile that declares ``provider_init_timeout`` sizes the client wait,
    exactly as ``BaseProvider.get_init_timeout`` sizes the server's."""
    from cli_agent_orchestrator.cli.commands.launch import _init_allowance

    profile = MagicMock()
    profile.provider_init_timeout = 180
    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        return_value=(profile, ProfileSource.INSTALLED),
    ):
        assert _init_allowance("slow-agent", {"provider_init_timeout": 60}) == 4 * 180 + 60

    profile.provider_init_timeout = None
    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        return_value=(profile, ProfileSource.INSTALLED),
    ):
        # 90 < 180, so the Antigravity-shaped floor (10 + 2*max(180, T)) wins
        # over 4*T; see ``init_allowance.init_allowance``.
        assert _init_allowance("plain-agent", {"provider_init_timeout": 90}) == 10 + 2 * 180 + 60

    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        side_effect=FileNotFoundError("no such profile"),
    ):
        # An unloadable profile sizes the wait from the server default rather
        # than failing the launch; the server resolves the real profile itself.
        assert _init_allowance("missing", {"provider_init_timeout": 60}) == 10 + 2 * 180 + 60


def test_launch_prints_a_refused_memory_sidecar():
    """``--memory`` asks for a memory_manager sidecar that the server bounds by the
    primary's recorded ceiling. When the server refuses it, the refusal rides on
    the response as ``memory_manager`` and the CLI must say so: before this, the
    launch reported success and the sidecar silently never existed."""
    runner = CliRunner()
    detail = (
        "Delegation refused: terminal 0000a1b2 (profile 'workflow_scout') may not launch "
        "'memory_manager' with tools it cannot delegate: fs_list."
    )
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.sync_backend_from_server"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "0000a1b2",
            "name": "test-terminal",
            "memory_manager": {"state": "refused", "detail": detail},
        }
        mock_post.return_value.raise_for_status.return_value = None
        result = runner.invoke(
            launch, ["--agents", "workflow_scout", "--headless", "--yolo", "--memory"]
        )
    assert result.exit_code == 0, result.output
    assert mock_post.call_args.kwargs["params"]["memory_manager"] == "true"
    assert "memory_manager sidecar was NOT launched" in result.output
    assert "fs_list" in result.output
    assert "cao launch --memory" in result.output


@pytest.mark.parametrize(
    ("notes", "shown"),
    [
        (["kiro_v3_unverified_version_admitted: kiro-cli 2.36.0 is pending"], True),
        (None, False),
        ("not a list", False),
    ],
)
def test_launch_prints_each_launch_note_as_a_warning(notes, shown):
    """A Kiro v3 launch the operator opt-in admitted on a pending kiro-cli version
    carries a note (#1167, provisional); the CLI says it where the operator is."""
    runner = CliRunner()
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.sync_backend_from_server"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "0000a1b2",
            "name": "test-terminal",
            "launch_notes": notes,
        }
        mock_post.return_value.raise_for_status.return_value = None
        result = runner.invoke(launch, ["--agents", "reviewer", "--headless", "--yolo"])
    assert result.exit_code == 0, result.output
    assert ("WARNING: kiro_v3_unverified_version_admitted" in result.output) is shown
    assert "not a list" not in result.output


def test_launch_is_quiet_about_a_scheduled_memory_sidecar():
    runner = CliRunner()
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.sync_backend_from_server"),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "0000a1b2",
            "name": "test-terminal",
            "memory_manager": {"state": "scheduled", "detail": None},
        }
        mock_post.return_value.raise_for_status.return_value = None
        result = runner.invoke(launch, ["--agents", "reviewer", "--headless", "--yolo", "--memory"])
    assert result.exit_code == 0, result.output
    assert "NOT launched" not in result.output


# ── Remote terminal backend (#745) ───────────────────────────────────


def test_launch_refuses_interactive_attach_before_creating_on_a_remote_server():
    """No agent is created when it could never be attached to."""
    runner = CliRunner()
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch(
            "cli_agent_orchestrator.cli.commands.launch.server_terminal_backend",
            return_value="remote",
        ),
    ):
        result = runner.invoke(launch, ["--agents", "test-agent", "--yolo"])

    assert result.exit_code != 0
    assert "--headless" in result.output
    mock_post.assert_not_called()


def test_launch_headless_on_a_remote_server_lets_the_runner_pick_its_directory():
    """This machine's cwd is not a path on the runner, so it is not sent."""
    runner = CliRunner()
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch(
            "cli_agent_orchestrator.cli.commands.launch.server_terminal_backend",
            return_value="remote",
        ),
    ):
        mock_post.return_value.json.return_value = {
            "session_name": "test-session",
            "id": "test-terminal-id",
            "name": "test-terminal",
        }
        mock_post.return_value.raise_for_status.return_value = None
        result = runner.invoke(launch, ["--agents", "test-agent", "--headless", "--yolo"])

    assert result.exit_code == 0, result.output
    assert "working_directory" not in mock_post.call_args.kwargs["params"]


# ── cao launch from inside a CAO terminal: refusals and messages ─────────


def _launch_in_terminal(monkeypatch, terminal_id, args, post_setup=None, wait_side_effect=None):
    if terminal_id is None:
        monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
    else:
        monkeypatch.setenv("CAO_TERMINAL_ID", terminal_id)
    with (
        patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
        patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
        patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status"),
        patch(
            "cli_agent_orchestrator.cli.commands.launch.wait_for_initial_delivery",
            side_effect=wait_side_effect,
        ),
    ):
        mock_post.return_value.json.return_value = {"session_name": "s", "id": "t", "name": "n"}
        mock_post.return_value.raise_for_status.return_value = None
        if post_setup:
            post_setup(mock_post.return_value)
        result = CliRunner().invoke(launch, ["--agents", "test-agent", *args])
    return result, mock_post


def test_launch_refuses_a_malformed_cao_terminal_id(monkeypatch):
    result, mock_post = _launch_in_terminal(monkeypatch, "not-an-id", ["--yolo"])
    assert result.exit_code != 0
    assert "Invalid CAO_TERMINAL_ID" in result.output
    mock_post.assert_not_called()


def _refuse_403(response):
    import requests

    response.status_code = 403
    from cli_agent_orchestrator.cli.commands.launch import NO_CALLER_ROW_MARKER

    # The marker the real refusal carries (pinned in test_spawn_edges_paths).
    response.json.return_value = {"detail": f"Delegation refused: caller {NO_CALLER_ROW_MARKER}"}
    response.raise_for_status.side_effect = requests.HTTPError("403", response=response)


def test_launch_403_from_a_terminal_names_the_stale_id_remedy(monkeypatch):
    result, _ = _launch_in_terminal(monkeypatch, "abcd1234", ["--yolo"], post_setup=_refuse_403)
    assert result.exit_code != 0
    assert "made from terminal abcd1234" in result.output
    assert "unset CAO_TERMINAL_ID" in result.output


def test_launch_403_from_an_operator_shell_has_no_remedy_text(monkeypatch):
    result, _ = _launch_in_terminal(monkeypatch, None, ["--yolo"], post_setup=_refuse_403)
    assert result.exit_code != 0
    assert "unset CAO_TERMINAL_ID" not in result.output


def test_launch_headless_failed_start_from_a_terminal_names_the_inbox(monkeypatch):
    boom = click.ClickException(
        "Failed to poll terminal delivery state: 404 Client Error: Not Found for url: "
        "http://localhost:9889/terminals/t"
    )
    result, _ = _launch_in_terminal(
        monkeypatch, "abcd1234", ["--headless", "--yolo", "do it"], wait_side_effect=boom
    )
    assert result.exit_code != 0
    assert "inbox of terminal abcd1234" in result.output


def test_launch_headless_failed_start_from_an_operator_shell_is_unchanged(monkeypatch):
    boom = click.ClickException(
        "Failed to poll terminal delivery state: 404 Client Error: Not Found for url: "
        "http://localhost:9889/terminals/t"
    )
    result, _ = _launch_in_terminal(
        monkeypatch, None, ["--headless", "--yolo", "do it"], wait_side_effect=boom
    )
    assert result.exit_code != 0
    assert "inbox of terminal" not in result.output


def test_launch_prompt_says_the_ceiling_is_capped_by_the_launching_terminal(monkeypatch):
    result, _ = _launch_in_terminal(monkeypatch, "abcd1234", [], post_setup=None)
    assert "(capped by the ceiling of terminal abcd1234)" in result.output
    result, _ = _launch_in_terminal(monkeypatch, None, [], post_setup=None)
    assert "capped by the ceiling" not in result.output


def test_launch_ceiling_403_from_a_terminal_gives_no_unset_remedy(monkeypatch):
    import requests

    def refuse(response):
        response.status_code = 403
        response.json.return_value = {
            "detail": "Delegation refused: terminal abcd1234 may not launch with execute_bash."
        }
        response.raise_for_status.side_effect = requests.HTTPError("403", response=response)

    result, _ = _launch_in_terminal(monkeypatch, "abcd1234", ["--yolo"], post_setup=refuse)
    assert result.exit_code != 0
    assert "unset CAO_TERMINAL_ID" not in result.output


def test_launch_headless_auth_failure_from_a_terminal_is_not_called_a_failed_start(monkeypatch):
    # A 401 whose URL happens to contain "404" is still not a removed terminal.
    boom = click.ClickException(
        "Failed to poll terminal delivery state: 401 Client Error: Unauthorized for url: "
        "http://localhost:9889/terminals/a4041234"
    )
    result, _ = _launch_in_terminal(
        monkeypatch, "abcd1234", ["--headless", "--yolo", "do it"], wait_side_effect=boom
    )
    assert result.exit_code != 0
    assert "inbox of terminal" not in result.output
