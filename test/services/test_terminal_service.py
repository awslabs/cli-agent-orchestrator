"""Tests for terminal input, working directories, and special keys."""

import json
import tempfile
from pathlib import Path
from socket import AF_UNIX, socket
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.backends.base import InputNotSentError
from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.providers import claude_code
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.services import terminal_service as service
from cli_agent_orchestrator.services.terminal_service import (
    exit_terminal_cli,
    get_working_directory,
    list_siblings,
    send_special_key,
)


def test_grok_uses_runtime_skills_with_native_tool_enforcement():
    from cli_agent_orchestrator.services.terminal_service import (
        RUNTIME_SKILL_PROMPT_PROVIDERS,
        SOFT_ENFORCEMENT_PROVIDERS,
    )

    assert "grok_cli" in RUNTIME_SKILL_PROMPT_PROVIDERS
    assert "grok_cli" not in SOFT_ENFORCEMENT_PROVIDERS


def test_none_enforcement_providers_are_in_the_soft_set():
    """hermes and cursor_cli apply no restriction, so the create-terminal warning
    must fire for a restricted profile on them, and must not for a provider that
    enforces natively. kiro_cli (the default provider) left this set when
    `cao install` started writing the policy into the agent JSON's `tools`; a
    profile installed before that is caught by the stale-install warning instead
    (see kiro_install_predates_native_enforcement)."""
    from cli_agent_orchestrator.services.terminal_service import SOFT_ENFORCEMENT_PROVIDERS

    assert {"hermes", "cursor_cli"} <= SOFT_ENFORCEMENT_PROVIDERS
    assert {"claude_code", "copilot_cli", "opencode_cli", "grok_cli", "kiro_cli"}.isdisjoint(
        SOFT_ENFORCEMENT_PROVIDERS
    )


def test_minimax_code_uses_runtime_skills_with_soft_tool_enforcement():
    from cli_agent_orchestrator.services.terminal_service import (
        RUNTIME_SKILL_PROMPT_PROVIDERS,
        SOFT_ENFORCEMENT_PROVIDERS,
    )

    assert "mcode" in RUNTIME_SKILL_PROMPT_PROVIDERS
    assert "mcode" in SOFT_ENFORCEMENT_PROVIDERS


_TS = "cli_agent_orchestrator.services.terminal_service"


@pytest.fixture
def socket_dispatch():
    """Isolate a Claude launch while retaining real dispatch and one-time memory injection."""
    provider = ClaudeCodeProvider("worker", "s", "w")
    provider._messaging_socket_path = Path("worker.sock")
    metadata = {"tmux_session": "s", "tmux_window": "w", "provider": "claude_code"}
    with (
        patch.object(service, "get_terminal_metadata", return_value=metadata),
        patch.object(service.provider_manager, "get_provider", return_value=provider),
        patch.object(service, "status_monitor") as monitor,
        patch.object(service, "update_last_active"),
        patch.object(service, "_memory_injected_terminals", set()),
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_enabled", return_value=True
        ),
        patch("cli_agent_orchestrator.backends.registry._backend") as backend,
        patch.object(provider, "can_send_orchestrated_via_socket", return_value=True),
        patch.object(claude_code, "socket") as transport,
    ):
        backend.supports_event_inbox.return_value = False
        backend.get_history.return_value = ""
        monitor.output_generation.side_effect = range(1, 10)
        yield provider, transport.socket.return_value.__enter__.return_value, backend


@pytest.mark.parametrize("kind", list(OrchestrationType))
def test_socket_dispatch_and_manual_answer(socket_dispatch, kind):
    """The socket samples the write boundary and only manual input uses keys."""
    provider, sock, backend = socket_dispatch
    assert service.dispatch_input("worker", "task", orchestration_type=kind, frozen_memory="") == 2
    assert json.loads(sock.sendall.call_args.args[0])["message"]["content"] == "task"
    assert provider.last_dispatch_used_socket is True
    backend.send_keys.assert_not_called()
    service.dispatch_input("worker", "yes")
    assert not provider.last_dispatch_used_socket and backend.send_keys.call_args.args[-1] == "yes"
    sock.sendall.assert_called_once()


def test_socket_rejects_unencodable_input_before_write(socket_dispatch):
    """Report a lone surrogate as unsent without implying the terminal is missing.

    :param socket_dispatch: Claude provider with a connected socket and a paste backend.
    """
    provider, sock, backend = socket_dispatch
    with pytest.raises(InputNotSentError) as error:
        service.dispatch_input(
            "worker", "\ud800", orchestration_type=OrchestrationType.ASSIGN, frozen_memory=""
        )
    assert type(error.value) is InputNotSentError
    assert isinstance(error.value.__cause__, UnicodeEncodeError)
    assert not provider.last_dispatch_used_socket
    sock.sendall.assert_not_called()
    backend.send_keys.assert_not_called()


def test_socket_fallback_retains_memory_and_protects_draft(socket_dispatch):
    """The operator's draft blocks fallback and the retry still receives the memory once."""
    provider, sock, backend = socket_dispatch
    sock.connect.side_effect = ConnectionRefusedError("gone")
    backend.has_recent_client_input.return_value = True
    memory = "<cao-memory>context</cao-memory>"
    options = dict(orchestration_type=OrchestrationType.SEND_MESSAGE, frozen_memory=memory)
    with (
        patch.object(service, "input_box_is_empty", side_effect=[False, True]),
        patch.object(provider, "mark_input_received") as mark,
        patch.object(provider, "record_dispatched_message") as record,
    ):
        with pytest.raises(service.DraftBlocksPasteError, match="typing"):
            service.dispatch_input("worker", "task", **options)
        service.status_monitor.notify_input_sent.assert_not_called()
        service.status_monitor.clear_rolling_buffer.assert_not_called()
        mark.assert_not_called()
        record.assert_not_called()
        backend.send_keys.assert_not_called()
        service.dispatch_input("worker", "task", **options)
        mark.assert_called_once()
        record.assert_called_once()
    assert backend.send_keys.call_args.args[-1] == memory + "\n\ntask"
    assert not provider.last_dispatch_used_socket


def test_socket_closes_if_bookkeeping_fails(socket_dispatch):
    """A monitor failure after connect releases the descriptor without sending bytes.

    :param socket_dispatch: A launch with a controlled status monitor and terminal backend.
    """
    provider, _, backend = socket_dispatch
    service.status_monitor.clear_rolling_buffer.side_effect = RuntimeError("buffer failed")
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as home,
        socket(AF_UNIX) as server,
        socket(AF_UNIX) as client,
    ):
        provider._messaging_socket_path = Path(home) / "inbox.sock"
        server.bind(str(provider._messaging_socket_path))
        server.listen()
        with (
            patch.object(claude_code.socket, "socket", return_value=client),
            pytest.raises(InputNotSentError, match="buffer failed"),
        ):
            service.dispatch_input(
                "worker", "task", orchestration_type=OrchestrationType.ASSIGN, frozen_memory=""
            )
        assert client.fileno() == -1
        server.settimeout(1)
        with server.accept()[0] as peer:
            peer.settimeout(1)
            assert peer.recv(1) == b""
    backend.send_keys.assert_not_called()


@pytest.mark.asyncio
async def test_uncertain_socket_write_never_resubmits(socket_dispatch):
    """An earlier stamp or a draft cannot justify another send, even after a timeout."""
    provider, sock, backend = socket_dispatch
    sock.sendall.side_effect = TimeoutError()
    kind = OrchestrationType.ASSIGN
    with pytest.raises(TimeoutError):
        service.dispatch_input("worker", "task", orchestration_type=kind, frozen_memory="")
    assert provider.last_dispatch_used_socket is True
    with (
        patch.object(service, "_message_in_composer", return_value=True) as box,
        patch.object(service, "_observe_post_dispatch_start", return_value=(False, True)),
        patch.object(service, "_wait_for_post_dispatch_start", return_value=False),
        patch.object(service, "_worker_is_started_direct", return_value=False),
    ):
        assert not await service._confirm_worker_started_or_resubmit(
            "worker", "task", None, None, kind, provider, 2, earlier_dispatch_generation=1
        )
        box.assert_not_called()
    backend.send_keys.assert_not_called()
    backend.send_special_key.assert_not_called()
    sock.sendall.assert_called_once()


def test_socket_lost_while_typing_keeps_immediate_message_pending(
    socket_dispatch, isolated_memory_db
):
    """An immediate sender sees a deferred message even when the socket vanishes on connect."""
    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.models.terminal import TerminalStatus
    from cli_agent_orchestrator.services import inbox_service as inbox

    _, sock, backend = socket_dispatch
    database.create_terminal("worker", "s", "w", "claude_code")
    message = database.create_inbox_message("sender", "worker", "task")
    sock.connect.side_effect = ConnectionRefusedError("gone")
    backend.has_recent_client_input.return_value = True
    with (
        patch.object(inbox.status_monitor, "get_status", return_value=TerminalStatus.IDLE),
        patch.object(service, "input_box_is_empty", return_value=False),
        patch.object(service, "inject_memory_context", return_value="task"),
    ):
        result = inbox.InboxService().deliver_pending("worker", report_to_sender=message.id)
    sock.connect.assert_called_once()
    assert result == inbox.DELIVERY_DEFERRED
    assert database.get_pending_messages("worker") == [message]


class TestTerminalServiceWorkingDirectory:
    """Test terminal service working directory functionality."""

    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_working_directory_success(self, mock_get_metadata, mock_tmux_client):
        """Test successful working directory retrieval."""
        # Arrange
        terminal_id = "test-terminal-123"
        expected_dir = "/home/user/project"
        mock_get_metadata.return_value = {
            "tmux_session": "test-session",
            "tmux_window": "test-window",
        }
        mock_tmux_client.get_pane_working_directory.return_value = expected_dir

        # Act
        result = get_working_directory(terminal_id)

        # Assert
        assert result == expected_dir
        mock_get_metadata.assert_called_once_with(terminal_id)
        mock_tmux_client.get_pane_working_directory.assert_called_once_with(
            "test-session", "test-window"
        )

    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_working_directory_terminal_not_found(self, mock_get_metadata, mock_tmux_client):
        """Test ValueError when terminal not found."""
        # Arrange
        terminal_id = "nonexistent-terminal"
        mock_get_metadata.return_value = None

        # Act & Assert
        with pytest.raises(ValueError, match="Terminal 'nonexistent-terminal' not found"):
            get_working_directory(terminal_id)

        mock_get_metadata.assert_called_once_with(terminal_id)
        mock_tmux_client.get_pane_working_directory.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_working_directory_returns_none(self, mock_get_metadata, mock_tmux_client):
        """Test when pane has no working directory."""
        # Arrange
        terminal_id = "test-terminal-456"
        mock_get_metadata.return_value = {
            "tmux_session": "test-session",
            "tmux_window": "test-window",
        }
        mock_tmux_client.get_pane_working_directory.return_value = None

        # Act
        result = get_working_directory(terminal_id)

        # Assert
        assert result is None
        mock_get_metadata.assert_called_once_with(terminal_id)
        mock_tmux_client.get_pane_working_directory.assert_called_once_with(
            "test-session", "test-window"
        )

    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_working_directory_returns_directory_from_tmux_pane(
        self, mock_get_metadata, mock_tmux_client
    ):
        """Test that get_working_directory returns the directory obtained from tmux pane."""
        # Arrange
        terminal_id = "test-terminal-789"
        pane_dir = "/workspace/my-project/src"
        mock_get_metadata.return_value = {
            "tmux_session": "cao-workspace",
            "tmux_window": "developer-xyz",
        }
        mock_tmux_client.get_pane_working_directory.return_value = pane_dir

        # Act
        result = get_working_directory(terminal_id)

        # Assert
        assert result == pane_dir
        mock_tmux_client.get_pane_working_directory.assert_called_once_with(
            "cao-workspace", "developer-xyz"
        )

    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_working_directory_raises_for_nonexistent_terminal(
        self, mock_get_metadata, mock_tmux_client
    ):
        """Test that get_working_directory raises ValueError for a terminal that does not exist."""
        # Arrange
        mock_get_metadata.return_value = None

        # Act & Assert
        with pytest.raises(ValueError, match="Terminal 'does-not-exist' not found"):
            get_working_directory("does-not-exist")

        mock_tmux_client.get_pane_working_directory.assert_not_called()


class TestSendSpecialKey:
    """Tests for send_special_key function."""

    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_special_key_sends_key_via_tmux_client(
        self, mock_get_metadata, mock_tmux_client, mock_update_last_active
    ):
        """Test that send_special_key sends the key via tmux client."""
        # Arrange
        terminal_id = "test-terminal-001"
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }

        # Act
        result = send_special_key(terminal_id, "C-d")

        # Assert
        assert result is True
        mock_tmux_client.send_special_key.assert_called_once_with(
            "cao-session", "developer-abcd", "C-d"
        )
        mock_update_last_active.assert_called_once_with(terminal_id)

    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_special_key_ctrl_c(
        self, mock_get_metadata, mock_tmux_client, mock_update_last_active
    ):
        """Test that send_special_key can send C-c (Ctrl+C) to a terminal."""
        # Arrange
        terminal_id = "test-terminal-002"
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "reviewer-efgh",
        }

        # Act
        result = send_special_key(terminal_id, "C-c")

        # Assert
        assert result is True
        mock_tmux_client.send_special_key.assert_called_once_with(
            "cao-session", "reviewer-efgh", "C-c"
        )

    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_special_key_terminal_not_found(self, mock_get_metadata, mock_tmux_client):
        """Test that send_special_key raises ValueError when terminal not found."""
        # Arrange
        mock_get_metadata.return_value = None

        # Act & Assert
        with pytest.raises(ValueError, match="Terminal 'nonexistent' not found"):
            send_special_key("nonexistent", "C-d")

        mock_tmux_client.send_special_key.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_special_key_propagates_tmux_errors(self, mock_get_metadata, mock_tmux_client):
        """Test that send_special_key propagates exceptions from tmux client."""
        # Arrange
        terminal_id = "test-terminal-003"
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-ijkl",
        }
        mock_tmux_client.send_special_key.side_effect = Exception("Tmux send error")

        # Act & Assert
        with pytest.raises(Exception, match="Tmux send error"):
            send_special_key(terminal_id, "Escape")

    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_special_key_escape(
        self, mock_get_metadata, mock_tmux_client, mock_update_last_active
    ):
        """Test that send_special_key can send Escape key."""
        # Arrange
        terminal_id = "test-terminal-004"
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-mnop",
        }

        # Act
        result = send_special_key(terminal_id, "Escape")

        # Assert
        assert result is True
        mock_tmux_client.send_special_key.assert_called_once_with(
            "cao-session", "developer-mnop", "Escape"
        )


class TestExitTerminalCli:
    """Tests for exit_terminal_cli — the graceful CLI shutdown helper shared by
    the exit endpoint and run_agent_step teardown (issue #312 review fix #4)."""

    @patch(f"{_TS}.send_input")
    @patch(f"{_TS}.send_special_key")
    @patch(f"{_TS}.provider_manager")
    def test_text_command_uses_send_input(self, mock_pm, mock_special, mock_input):
        """A text exit command (e.g. /exit) is sent via send_input."""
        provider = MagicMock()
        provider.exit_cli.return_value = "/exit"
        mock_pm.get_provider.return_value = provider

        exit_terminal_cli("abcd1234")

        mock_input.assert_called_once_with("abcd1234", "/exit")
        mock_special.assert_not_called()

    @patch(f"{_TS}.send_input")
    @patch(f"{_TS}.send_special_key")
    @patch(f"{_TS}.provider_manager")
    def test_ctrl_key_uses_send_special_key(self, mock_pm, mock_special, mock_input):
        """A tmux key sequence (e.g. C-d) is sent via send_special_key."""
        provider = MagicMock()
        provider.exit_cli.return_value = "C-d"
        mock_pm.get_provider.return_value = provider

        exit_terminal_cli("abcd1234")

        mock_special.assert_called_once_with("abcd1234", "C-d")
        mock_input.assert_not_called()

    @patch(f"{_TS}.send_input")
    @patch(f"{_TS}.send_special_key")
    @patch(f"{_TS}.provider_manager")
    def test_meta_key_uses_send_special_key(self, mock_pm, mock_special, mock_input):
        """A meta key sequence (M-x) also routes via send_special_key."""
        provider = MagicMock()
        provider.exit_cli.return_value = "M-x"
        mock_pm.get_provider.return_value = provider

        exit_terminal_cli("abcd1234")

        mock_special.assert_called_once_with("abcd1234", "M-x")
        mock_input.assert_not_called()

    @patch(f"{_TS}.provider_manager")
    def test_no_provider_raises_value_error(self, mock_pm):
        """No registered provider -> ValueError (mapped to 404 at the boundary)."""
        mock_pm.get_provider.return_value = None
        with pytest.raises(ValueError, match="Provider not found"):
            exit_terminal_cli("deadbeef")


class TestListSiblingsDepthClamping:
    """#432: list_siblings() must clamp depth to [1, len(caller_group)] and
    never let a caller widen its own discovery scope.

    ``get_terminal_metadata``/``list_siblings_by_group_prefix`` are mocked so
    these tests isolate the clamping arithmetic itself (the actual prefix
    match is covered by the real-DB tests in
    test/clients/test_database.py::TestListSiblingsByGroupPrefix).
    """

    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_caller_with_no_group_returns_empty_without_querying(
        self, mock_get_metadata, mock_list_prefix
    ):
        """A caller with no group participates in no discovery (#432) --
        must short-circuit before ever calling the prefix-match query."""
        mock_get_metadata.return_value = {"group": None, "tmux_session": "cao-sess"}

        result = list_siblings("caller-1", depth=2)

        assert result == []
        mock_list_prefix.assert_not_called()

    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_depth_none_defaults_to_full_own_group_length(
        self, mock_get_metadata, mock_list_prefix
    ):
        """Omitting depth means the widest scope the caller is allowed: its
        own full group."""
        mock_get_metadata.return_value = {
            "group": ["tenant_1", "project_5", "folder_9"],
            "tmux_session": "cao-sess",
        }
        mock_list_prefix.return_value = []

        list_siblings("caller-1", depth=None)

        mock_list_prefix.assert_called_once_with(
            "caller-1",
            ["tenant_1", "project_5", "folder_9"],
            caller_session="cao-sess",
            cross_session=False,
        )

    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_depth_wider_than_own_group_is_clamped_down(self, mock_get_metadata, mock_list_prefix):
        """depth can never exceed len(caller_group) -- a caller cannot widen
        its own scope by asking for more than it has (#432)."""
        mock_get_metadata.return_value = {
            "group": ["tenant_1", "project_5"],
            "tmux_session": "cao-sess",
        }
        mock_list_prefix.return_value = []

        list_siblings("caller-1", depth=99)

        mock_list_prefix.assert_called_once_with(
            "caller-1", ["tenant_1", "project_5"], caller_session="cao-sess", cross_session=False
        )

    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_depth_within_range_uses_exact_prefix(self, mock_get_metadata, mock_list_prefix):
        mock_get_metadata.return_value = {
            "group": ["tenant_1", "project_5", "folder_9"],
            "tmux_session": "cao-sess",
        }
        mock_list_prefix.return_value = []

        list_siblings("caller-1", depth=2)

        mock_list_prefix.assert_called_once_with(
            "caller-1", ["tenant_1", "project_5"], caller_session="cao-sess", cross_session=False
        )

    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_depth_zero_is_clamped_up_to_one_defense_in_depth(
        self, mock_get_metadata, mock_list_prefix
    ):
        """The API layer rejects depth=0 outright (422, see test_terminals.py).
        This asserts the service layer ALSO never treats an explicit 0 as an
        unscoped, all-terminals query if it's ever reached directly --
        defense in depth, not a documented public entry point for 0."""
        mock_get_metadata.return_value = {
            "group": ["tenant_1", "project_5"],
            "tmux_session": "cao-sess",
        }
        mock_list_prefix.return_value = []

        list_siblings("caller-1", depth=0)

        mock_list_prefix.assert_called_once_with(
            "caller-1", ["tenant_1"], caller_session="cao-sess", cross_session=False
        )

    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_negative_depth_is_clamped_up_to_one(self, mock_get_metadata, mock_list_prefix):
        mock_get_metadata.return_value = {
            "group": ["tenant_1", "project_5"],
            "tmux_session": "cao-sess",
        }
        mock_list_prefix.return_value = []

        list_siblings("caller-1", depth=-5)

        mock_list_prefix.assert_called_once_with(
            "caller-1", ["tenant_1"], caller_session="cao-sess", cross_session=False
        )

    @patch(f"{_TS}.status_monitor")
    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_returns_prefix_match_results_unchanged(
        self, mock_get_metadata, mock_list_prefix, mock_status_monitor
    ):
        mock_get_metadata.return_value = {"group": ["tenant_1"], "tmux_session": "cao-sess"}
        mock_list_prefix.return_value = [{"id": "sib-1", "group": ["tenant_1"], "metadata": None}]
        mock_status_monitor.get_status.return_value = MagicMock(value="idle")

        result = list_siblings("caller-1", depth=1)

        assert result == [
            {"id": "sib-1", "group": ["tenant_1"], "metadata": None, "status": "idle"}
        ]
        assert set(result[0]) == {"id", "group", "metadata", "status"}
        assert "model" not in result[0]
        assert "model_honored" not in result[0]

    @patch(f"{_TS}.status_monitor")
    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_status_is_a_live_snapshot_per_sibling(
        self, mock_get_metadata, mock_list_prefix, mock_status_monitor
    ):
        """tedswinyar, PR #433 review: siblings include a live status snapshot
        (point-in-time, not a delivery guarantee -- see the docstring) so a
        discovering agent can skip an obviously-finished sibling. Each
        sibling's status is looked up individually, not assumed uniform."""
        mock_get_metadata.return_value = {"group": ["tenant_1"], "tmux_session": "cao-sess"}
        mock_list_prefix.return_value = [
            {"id": "sib-1", "group": ["tenant_1"], "metadata": None},
            {"id": "sib-2", "group": ["tenant_1"], "metadata": None},
        ]
        statuses = {"sib-1": MagicMock(value="completed"), "sib-2": MagicMock(value="idle")}
        mock_status_monitor.get_status.side_effect = lambda terminal_id: statuses[terminal_id]

        result = list_siblings("caller-1", depth=1)

        assert [s["status"] for s in result] == ["completed", "idle"]
        mock_status_monitor.get_status.assert_any_call("sib-1")
        mock_status_monitor.get_status.assert_any_call("sib-2")

    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_cross_session_true_is_forwarded(self, mock_get_metadata, mock_list_prefix):
        """cross_session=True is an explicit opt-in the caller must pass
        through -- default is session-scoped (issue #432 design
        discussion)."""
        mock_get_metadata.return_value = {"group": ["tenant_1"], "tmux_session": "cao-sess"}
        mock_list_prefix.return_value = []

        list_siblings("caller-1", depth=1, cross_session=True)

        mock_list_prefix.assert_called_once_with(
            "caller-1", ["tenant_1"], caller_session="cao-sess", cross_session=True
        )

    @patch(f"{_TS}.list_siblings_by_group_prefix")
    @patch(f"{_TS}.get_terminal_metadata")
    def test_cross_session_defaults_to_false(self, mock_get_metadata, mock_list_prefix):
        mock_get_metadata.return_value = {"group": ["tenant_1"], "tmux_session": "cao-sess"}
        mock_list_prefix.return_value = []

        list_siblings("caller-1", depth=1)

        mock_list_prefix.assert_called_once_with(
            "caller-1", ["tenant_1"], caller_session="cao-sess", cross_session=False
        )
