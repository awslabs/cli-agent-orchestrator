"""Unit tests for TmuxBackend — verify it satisfies the TerminalBackend ABC."""

from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.backends.base import TerminalBackend, TerminalBackendError
from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend


class TestTmuxBackendSatisfiesABC:
    """Verify TmuxBackend is a valid TerminalBackend implementation."""

    def test_is_instance_of_terminal_backend(self):
        """TmuxBackend should be an instance of TerminalBackend ABC."""
        with patch("cli_agent_orchestrator.backends.tmux_backend.TmuxClient"):
            backend = TmuxBackend(client=MagicMock())
        assert isinstance(backend, TerminalBackend)

    def test_all_abstract_methods_implemented(self):
        """TmuxBackend should implement all abstract methods without error."""
        # If any method is missing, instantiation would raise TypeError
        with patch("cli_agent_orchestrator.backends.tmux_backend.TmuxClient"):
            backend = TmuxBackend(client=MagicMock())
        # Verify all methods exist
        assert hasattr(backend, "create_session")
        assert hasattr(backend, "session_exists")
        assert hasattr(backend, "list_sessions")
        assert hasattr(backend, "kill_session")
        assert hasattr(backend, "create_window")
        assert hasattr(backend, "kill_window")
        assert hasattr(backend, "send_keys")
        assert hasattr(backend, "send_special_key")
        assert hasattr(backend, "get_history")
        assert hasattr(backend, "get_pane_working_directory")
        assert hasattr(backend, "get_pane_current_command")
        assert hasattr(backend, "attach_session")
        assert hasattr(backend, "pipe_pane")
        assert hasattr(backend, "stop_pipe_pane")


class TestTmuxBackendDelegation:
    """Verify TmuxBackend delegates all calls to TmuxClient."""

    @pytest.fixture
    def mock_client(self):
        return MagicMock()

    @pytest.fixture
    def backend(self, mock_client):
        return TmuxBackend(client=mock_client)

    def test_create_session_delegates(self, backend, mock_client):
        mock_client.create_session.return_value = "window-0"
        result = backend.create_session("cao-test", "window-0", "tid123", "/tmp")
        mock_client.create_session.assert_called_once_with(
            "cao-test", "window-0", "tid123", "/tmp", extra_env=None
        )
        assert result == "window-0"

    def test_create_session_wraps_error(self, backend, mock_client):
        mock_client.create_session.side_effect = RuntimeError("tmux failed")
        with pytest.raises(TerminalBackendError, match="Failed to create session"):
            backend.create_session("cao-test", "window-0", "tid123")

    def test_restore_session_env_delegates(self, backend, mock_client):
        backend.restore_session_env("cao-test", "KIRO_HOME", "/h")
        mock_client.restore_session_env.assert_called_once_with("cao-test", "KIRO_HOME", "/h")

    def test_restore_session_env_wraps_error(self, backend, mock_client):
        mock_client.restore_session_env.side_effect = ValueError("still set")
        with pytest.raises(TerminalBackendError, match="Failed to restore KIRO_HOME"):
            backend.restore_session_env("cao-test", "KIRO_HOME", "/h")

    def test_session_exists_delegates(self, backend, mock_client):
        mock_client.session_exists.return_value = True
        assert backend.session_exists("cao-test") is True
        mock_client.session_exists.assert_called_once_with("cao-test")

    def test_list_sessions_delegates(self, backend, mock_client):
        mock_client.list_sessions.return_value = [{"id": "s1", "name": "s1", "status": "active"}]
        result = backend.list_sessions()
        assert len(result) == 1
        mock_client.list_sessions.assert_called_once()

    def test_prepare_web_attach_links_the_window_into_a_private_view(self, backend):
        argv = backend.prepare_web_attach("cao-test", "developer-abcd")
        # Never attaches the agent's own session: that would switch its one
        # current window for every other client (#workspace split panes).
        assert "cao-test" not in argv[argv.index("attach-session") + 2]
        link = argv.index("link-window")
        assert argv[link + 1 : link + 3] == ["-s", "cao-test:developer-abcd"]
        assert argv[argv.index("@cao_web_view_of") + 1] == "cao-test"

    def test_kill_session_delegates(self, backend, mock_client):
        mock_client.kill_session.return_value = True
        assert backend.kill_session("cao-test") is True
        mock_client.kill_session.assert_called_once_with("cao-test")

    def test_create_window_delegates(self, backend, mock_client):
        mock_client.create_window.return_value = "dev-1234"
        result = backend.create_window("cao-test", "dev-1234", "tid456", "/home")
        mock_client.create_window.assert_called_once_with(
            "cao-test", "dev-1234", "tid456", "/home", None, extra_env=None
        )
        assert result == "dev-1234"

    def test_create_window_wraps_error(self, backend, mock_client):
        mock_client.create_window.side_effect = ValueError("Session not found")
        with pytest.raises(TerminalBackendError, match="Failed to create window"):
            backend.create_window("cao-test", "dev-1234", "tid456")

    def test_kill_window_delegates(self, backend, mock_client):
        mock_client.kill_window.return_value = True
        assert backend.kill_window("cao-test", "window-0") is True
        mock_client.kill_window.assert_called_once_with("cao-test", "window-0")

    def test_send_keys_delegates(self, backend, mock_client):
        backend.send_keys("cao-test", "window-0", "hello", enter_count=2)
        mock_client.send_keys.assert_called_once_with(
            "cao-test",
            "window-0",
            "hello",
            enter_count=2,
            force_bracketed_paste=False,
            submit_delay=0.3,
            pre_write_hook=None,
        )

    def test_send_keys_forwards_pre_write_hook(self, backend, mock_client):
        """The hook reaches TmuxClient.send_keys untouched; the client fires it (#709)."""
        hook = MagicMock()
        backend.send_keys("cao-test", "window-0", "hello", pre_write_hook=hook)
        mock_client.send_keys.assert_called_once_with(
            "cao-test",
            "window-0",
            "hello",
            enter_count=1,
            force_bracketed_paste=False,
            submit_delay=0.3,
            pre_write_hook=hook,
        )
        hook.assert_not_called()

    def test_send_special_key_delegates(self, backend, mock_client):
        backend.send_special_key("cao-test", "window-0", "C-c")
        mock_client.send_special_key.assert_called_once_with("cao-test", "window-0", "C-c")

    def test_get_history_delegates(self, backend, mock_client):
        mock_client.get_history.return_value = "output text"
        result = backend.get_history("cao-test", "window-0", tail_lines=50)
        mock_client.get_history.assert_called_once_with(
            "cao-test",
            "window-0",
            tail_lines=50,
            strip_escapes=False,
            full_history=False,
            visible_only=False,
            join_wrapped=False,
            input_pane=False,
        )
        assert result == "output text"

    @pytest.mark.parametrize("keyword", ["join_wrapped", "input_pane"])
    def test_get_history_delegates_a_keyword(self, backend, mock_client, keyword):
        backend.get_history("cao-test", "window-0", **{keyword: True})
        assert mock_client.get_history.call_args.kwargs[keyword] is True

    def test_get_screen_is_the_visible_stripped_read_of_the_pane_input_reaches(
        self, backend, mock_client
    ):
        """pr-review F7 on #2048: ``mode=screen`` is the rendered viewport only, escapes
        stripped, nothing from scrollback; Copilot 5097499090: of the pane a paste reaches."""
        mock_client.get_history.return_value = "  1. Red\n  2. Blue\n"
        assert backend.get_screen("cao-test", "window-0") == "  1. Red\n  2. Blue\n"
        mock_client.get_history.assert_called_once_with(
            "cao-test",
            "window-0",
            tail_lines=None,
            strip_escapes=True,
            full_history=False,
            visible_only=True,
            join_wrapped=False,
            input_pane=True,
        )

    def test_get_screen_refuses_when_input_reaches_another_pane(self, backend, mock_client):
        """Copilot 5097499090: a person split the window and selected the other pane. The
        client's ``input_pane`` read answers ``""`` (a blank screen is ``"\\n"``), and the
        screen read raises, so no client validates a question whose answer goes elsewhere."""
        mock_client.get_history.return_value = ""
        with pytest.raises(TerminalBackendError, match="not the pane input reaches"):
            backend.get_screen("cao-test", "window-0")
        mock_client.get_history.return_value = "\n"
        assert backend.get_screen("cao-test", "window-0") == "\n"

    def test_get_screen_passes_a_failed_read_through(self, backend, mock_client):
        mock_client.get_history.side_effect = TerminalBackendError("no pane")
        with pytest.raises(TerminalBackendError, match="no pane"):
            backend.get_screen("cao-test", "window-0")

    def test_get_history_delegates_visible_only(self, backend, mock_client):
        mock_client.get_history.return_value = "viewport text"
        result = backend.get_history("cao-test", "window-0", visible_only=True)
        mock_client.get_history.assert_called_once_with(
            "cao-test",
            "window-0",
            tail_lines=None,
            strip_escapes=False,
            full_history=False,
            visible_only=True,
            join_wrapped=False,
            input_pane=False,
        )
        assert result == "viewport text"

    def test_get_pane_working_directory_delegates(self, backend, mock_client):
        mock_client.get_pane_working_directory.return_value = "/home/user"
        result = backend.get_pane_working_directory("cao-test", "window-0")
        assert result == "/home/user"

    def test_get_pane_current_command_delegates(self, backend, mock_client):
        mock_client.get_pane_current_command.return_value = "python"
        result = backend.get_pane_current_command("cao-test", "window-0")
        assert result == "python"

    def test_pipe_pane_delegates(self, backend, mock_client):
        backend.pipe_pane("cao-test", "window-0", "/tmp/log.txt")
        mock_client.pipe_pane.assert_called_once_with("cao-test", "window-0", "/tmp/log.txt")

    def test_stop_pipe_pane_delegates(self, backend, mock_client):
        backend.stop_pipe_pane("cao-test", "window-0")
        mock_client.stop_pipe_pane.assert_called_once_with("cao-test", "window-0")

    def test_has_recent_client_input_delegates(self, backend, mock_client):
        """The answer of the client reaches the inbox."""
        mock_client.has_recent_client_input.return_value = True
        assert backend.has_recent_client_input("cao-test", "window-0", 60) is True
        mock_client.has_recent_client_input.assert_called_once_with("cao-test", "window-0", 60)

    def test_a_backend_that_cannot_tell_holds_no_message(self, backend):
        """The default of the base class, which both herdr backends keep."""
        assert TerminalBackend.has_recent_client_input(backend, "cao-test", "window-0", 60) is False


class TestTmuxBackendDefaultClient:
    """Verify TmuxBackend uses module singleton when no client is provided."""

    @patch("cli_agent_orchestrator.clients.tmux.tmux_client")
    def test_uses_module_singleton(self, mock_singleton):
        backend = TmuxBackend()
        assert backend._client is mock_singleton


class TestRestoreSessionEnv:
    """Giving a session back the value it would have had without the first window's (#1074)."""

    LAUNCH = "/cao/ephemeral/kiro/0a1b2c3d"

    @pytest.fixture
    def client_on(self, monkeypatch):
        """A TmuxClient with no libtmux server, its session a mock reading back ``readback``."""
        from cli_agent_orchestrator.clients.tmux import TmuxClient

        monkeypatch.delenv("KIRO_HOME", raising=False)

        def make(readback):
            session = MagicMock()
            session.show_environment.side_effect = lambda: dict(readback)
            client = TmuxClient.__new__(TmuxClient)
            client._find_session = MagicMock(return_value=session)
            return client, session

        return make

    def test_a_backend_that_does_not_say_how_its_env_is_scoped_refuses(self):
        class Unscoped(TmuxBackend):
            restore_session_env = TerminalBackend.restore_session_env

        with pytest.raises(TerminalBackendError, match="cannot keep KIRO_HOME out"):
            Unscoped(client=MagicMock()).restore_session_env("cao-test", "KIRO_HOME", self.LAUNCH)

    def test_without_a_forwarded_value_the_key_is_unset_and_read_back_absent(self, client_on):
        client, session = client_on({"CAO_TERMINAL_ID": "t1"})
        client.restore_session_env("cao-test", "KIRO_HOME", self.LAUNCH)
        session.unset_environment.assert_called_once_with("KIRO_HOME")
        session.set_environment.assert_not_called()

        client, _ = client_on({"KIRO_HOME": self.LAUNCH})
        with pytest.raises(ValueError, match="other than the forwarded one"):
            client.restore_session_env("cao-test", "KIRO_HOME", self.LAUNCH)

    def test_the_servers_own_value_is_set_back_and_read_back(self, client_on, monkeypatch):
        monkeypatch.setenv("KIRO_HOME", "/srv/kiro")
        client, session = client_on({"KIRO_HOME": "/srv/kiro"})
        client.restore_session_env("cao-test", "KIRO_HOME", self.LAUNCH)
        session.set_environment.assert_called_once_with("KIRO_HOME", "/srv/kiro")
        session.unset_environment.assert_not_called()

        for readback in ({"KIRO_HOME": self.LAUNCH}, {}):
            client, _ = client_on(readback)
            with pytest.raises(ValueError, match="other than the forwarded one"):
                client.restore_session_env("cao-test", "KIRO_HOME", self.LAUNCH)

    @pytest.mark.parametrize("filtered", ["over the byte cap", "a blocked prefix"])
    def test_a_value_create_session_would_not_forward_is_unset_not_restored(
        self, client_on, monkeypatch, filtered
    ):
        from cli_agent_orchestrator.clients.tmux import TmuxClient

        if filtered == "over the byte cap":
            monkeypatch.setenv("KIRO_HOME", "/" + "k" * TmuxClient._MAX_ENV_VALUE_BYTES)
        else:
            monkeypatch.setenv("KIRO_HOME", "/srv/kiro")
            monkeypatch.setattr(TmuxClient, "_BLOCKED_ENV_PREFIXES", ("KIRO_",))
        assert "KIRO_HOME" not in TmuxClient._forwarded_server_env()
        client, session = client_on({})
        client.restore_session_env("cao-test", "KIRO_HOME", self.LAUNCH)
        session.unset_environment.assert_called_once_with("KIRO_HOME")
        session.set_environment.assert_not_called()

    def test_the_launch_value_is_never_restored_and_a_gone_session_refuses(
        self, client_on, monkeypatch
    ):
        monkeypatch.setenv("KIRO_HOME", self.LAUNCH)
        client, session = client_on({})
        with pytest.raises(ValueError, match="private to the first window"):
            client.restore_session_env("cao-test", "KIRO_HOME", self.LAUNCH)
        session.set_environment.assert_not_called()

        monkeypatch.delenv("KIRO_HOME")
        client._find_session.return_value = None
        with pytest.raises(ValueError, match="not found"):
            client.restore_session_env("cao-test", "KIRO_HOME", self.LAUNCH)
