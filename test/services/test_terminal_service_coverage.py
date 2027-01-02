"""Additional terminal_service tests for coverage gaps.

Covers: create_terminal error cleanup, delete_terminal internals,
and the SESSION_PREFIX branch.
"""

from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.models.agent_profile import AgentProfile

pytestmark = pytest.mark.usefixtures("isolated_memory_db", "kiro_agent_store_not_under_test")


class TestCreateTerminalCleanup:
    """Test error cleanup paths in create_terminal."""

    @pytest.mark.asyncio
    @patch(
        "cli_agent_orchestrator.services.terminal_service.get_terminal_metadata",
        return_value={"tmux_session": "cao-test-ses"},
    )
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_window_name", return_value="w1"
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_terminal_id",
        return_value="tid1",
    )
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_cleanup_on_provider_init_failure(
        self,
        mock_load_profile,
        mock_tid,
        mock_wname,
        mock_db_create,
        mock_db_delete,
        mock_pm,
        mock_tmux,
        mock_log_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
        _mock_get_terminal_metadata,  # the ownership witness the rollback reads
    ):
        """When provider.initialize() fails, cleanup should kill session, cleanup
        provider, AND roll back the DB terminal row."""
        from cli_agent_orchestrator.services.terminal_service import create_terminal

        mock_tmux.session_exists.return_value = False
        mock_tmux.create_session.return_value = "w1"
        mock_load_profile.return_value = AgentProfile(name="dev", description="Dev")

        mock_provider = MagicMock()
        # initialize is awaited inside create_terminal, so it must be an AsyncMock
        mock_provider.initialize = AsyncMock(side_effect=Exception("Provider init failed"))
        mock_pm.create_provider.return_value = mock_provider
        lifecycle: list[str] = []
        mock_tmux.kill_session.side_effect = lambda *_: lifecycle.append("kill")
        mock_pm.cleanup_provider.side_effect = lambda *_: lifecycle.append("cleanup")

        with pytest.raises(Exception, match="Provider init failed"):
            await create_terminal(
                provider="kiro_cli",
                agent_profile="dev",
                session_name="test-ses",
                new_session=True,
                allowed_tools=["*"],
            )

        mock_pm.cleanup_provider.assert_called_once_with("tid1")
        mock_tmux.kill_session.assert_called_once()
        assert lifecycle == ["kill", "cleanup"]
        mock_db_delete.assert_called_once_with("tid1", end_reason="launch_failed", launch_uid=ANY)

    @pytest.mark.asyncio
    @patch(
        "cli_agent_orchestrator.services.terminal_service.get_terminal_metadata",
        return_value={"tmux_session": "cao-existing"},
    )
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_window_name", return_value="w1"
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_terminal_id",
        return_value="tid1",
    )
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_cleanup_on_failure_does_not_kill_session_if_not_new(
        self,
        mock_load_profile,
        mock_tid,
        mock_wname,
        mock_db_create,
        mock_db_delete,
        mock_pm,
        mock_tmux,
        mock_log_dir,
        mock_fifo_manager,
        mock_status_monitor,
        _mock_get_terminal_metadata,  # the ownership witness the rollback reads
    ):
        """When new_session=False, cleanup rolls back the DB terminal row and kills
        the WINDOW it just created, but must NOT kill the pre-existing session
        itself. The regression guard for "delete DB row, don't kill session" --
        extended (harness-control#186) to also require the orphaned window itself
        gets torn down: previously nothing did, and a provider init failure (e.g.
        a Claude Code/Kiro CLI init timeout, live-reproduced) left a permanently
        orphaned, unregistered tmux window behind on every such failure."""
        from cli_agent_orchestrator.services.terminal_service import create_terminal

        mock_tmux.session_exists.return_value = True
        mock_tmux.create_window.return_value = "w1"
        # The mocked insert must publish the same incarnation as a real row.
        mock_db_create.side_effect = lambda *args, **kwargs: (
            _mock_get_terminal_metadata.return_value.update(
                session_incarnation_id=kwargs["session_incarnation_id"]
            )
        )
        mock_load_profile.return_value = AgentProfile(name="dev", description="Dev")

        mock_provider = MagicMock()
        # initialize is awaited inside create_terminal, so it must be an AsyncMock
        mock_provider.initialize = AsyncMock(side_effect=Exception("fail"))
        mock_pm.create_provider.return_value = mock_provider

        with pytest.raises(Exception):
            await create_terminal(
                provider="kiro_cli",
                agent_profile="dev",
                session_name="cao-existing",
                new_session=False,
                allowed_tools=["*"],
            )

        mock_pm.cleanup_provider.assert_called_once()
        mock_db_delete.assert_called_once_with("tid1", end_reason="launch_failed", launch_uid=ANY)
        mock_tmux.kill_session.assert_not_called()
        mock_tmux.kill_window.assert_called_once_with("cao-existing", "w1")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_window_name", return_value="w1"
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_terminal_id",
        return_value="tid1",
    )
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_cleanup_does_not_kill_window_if_it_was_never_created(
        self,
        mock_load_profile,
        mock_tid,
        mock_wname,
        mock_db_create,
        mock_db_delete,
        mock_pm,
        mock_tmux,
        mock_log_dir,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """harness-control#186 regression guard, other direction: if new_session=False
        fails BEFORE the window is actually created (the target session doesn't
        exist), there is no window to tear down -- kill_window must not be called
        against a window that was never made."""
        from cli_agent_orchestrator.services.terminal_service import create_terminal

        mock_tmux.session_exists.return_value = False  # target session doesn't exist
        mock_load_profile.return_value = AgentProfile(name="dev", description="Dev")

        with pytest.raises(ValueError, match="not found"):
            await create_terminal(
                provider="kiro_cli",
                agent_profile="dev",
                session_name="cao-missing",
                new_session=False,
                allowed_tools=["*"],
            )

        mock_tmux.create_window.assert_not_called()
        mock_tmux.kill_window.assert_not_called()
        mock_tmux.kill_session.assert_not_called()

    @pytest.mark.asyncio
    @patch(
        "cli_agent_orchestrator.services.terminal_service.get_terminal_metadata",
        return_value={"tmux_session": "cao-existing"},
    )
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_window_name", return_value="w1"
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_terminal_id",
        return_value="tid1",
    )
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_cleanup_swallows_kill_window_errors(
        self,
        mock_load_profile,
        mock_tid,
        mock_wname,
        mock_db_create,
        mock_db_delete,
        mock_pm,
        mock_tmux,
        mock_log_dir,
        mock_fifo_manager,
        mock_status_monitor,
        _mock_get_terminal_metadata,  # the ownership witness the rollback reads
    ):
        """A kill_window failure during cleanup must not mask the original error,
        same "ignore cleanup errors" contract as every other cleanup step here."""
        from cli_agent_orchestrator.services.terminal_service import create_terminal

        mock_tmux.session_exists.return_value = True
        mock_tmux.create_window.return_value = "w1"
        # The mocked insert must publish the same incarnation as a real row.
        mock_db_create.side_effect = lambda *args, **kwargs: (
            _mock_get_terminal_metadata.return_value.update(
                session_incarnation_id=kwargs["session_incarnation_id"]
            )
        )
        mock_tmux.kill_window.side_effect = Exception("kill_window error")
        mock_load_profile.return_value = AgentProfile(name="dev", description="Dev")

        mock_provider = MagicMock()
        mock_provider.initialize = AsyncMock(side_effect=Exception("original error"))
        mock_pm.create_provider.return_value = mock_provider

        with pytest.raises(Exception, match="original error"):
            await create_terminal(
                provider="kiro_cli",
                agent_profile="dev",
                session_name="cao-existing",
                new_session=False,
                allowed_tools=["*"],
            )

        mock_tmux.kill_window.assert_called_once_with("cao-existing", "w1")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_window_name", return_value="w1"
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_terminal_id",
        return_value="tid1",
    )
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_cleanup_ignores_cleanup_errors(
        self,
        mock_load_profile,
        mock_tid,
        mock_wname,
        mock_db_create,
        mock_db_delete,
        mock_pm,
        mock_tmux,
        mock_log_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """Cleanup errors should be swallowed, original error re-raised. The DB
        rollback still runs after cleanup_provider raises, and its own error is
        swallowed too."""
        from cli_agent_orchestrator.services.terminal_service import create_terminal

        mock_tmux.session_exists.return_value = False
        mock_tmux.create_session.return_value = "w1"
        mock_load_profile.return_value = AgentProfile(name="dev", description="Dev")

        mock_provider = MagicMock()
        # initialize is awaited inside create_terminal, so it must be an AsyncMock
        mock_provider.initialize = AsyncMock(side_effect=Exception("original error"))
        mock_pm.create_provider.return_value = mock_provider
        mock_pm.cleanup_provider.side_effect = Exception("cleanup error")
        mock_db_delete.side_effect = Exception("db delete error")
        mock_tmux.kill_session.side_effect = Exception("kill error")

        with pytest.raises(Exception, match="original error"):
            await create_terminal(
                provider="kiro_cli",
                agent_profile="dev",
                session_name="test-ses",
                new_session=True,
                allowed_tools=["*"],
            )

        # DB rollback runs even though cleanup_provider raised first.
        mock_db_delete.assert_called_once_with("tid1", end_reason="launch_failed", launch_uid=ANY)

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_window_name", return_value="w1"
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_terminal_id",
        return_value="tid1",
    )
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_session_prefix_added_for_new_session(
        self,
        mock_load_profile,
        mock_tid,
        mock_wname,
        mock_db_create,
        mock_pm,
        mock_tmux,
        mock_log_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """New sessions without the prefix get it added automatically."""
        from cli_agent_orchestrator.services.terminal_service import create_terminal

        mock_tmux.session_exists.return_value = False
        mock_tmux.create_session.return_value = "w1"
        mock_load_profile.return_value = AgentProfile(name="dev", description="Dev")
        mock_provider = MagicMock()
        # initialize is awaited on the success path; AsyncMock returns cleanly
        mock_provider.initialize = AsyncMock(return_value=True)
        mock_provider.identity_verified = True  # a healthy Kiro launch (#1074)
        mock_pm.create_provider.return_value = mock_provider
        mock_log_dir.__truediv__ = MagicMock(return_value=MagicMock())

        _result = await create_terminal(
            provider="kiro_cli",
            agent_profile="dev",
            session_name="myses",
            new_session=True,
            allowed_tools=["*"],
        )

        # session_name should have been prefixed with "cao-"
        args = mock_tmux.create_session.call_args
        assert args[0][0] == "cao-myses"


class TestCreateTerminalSessionCleanupGuard:
    """Regression tests for session_created guard (fix/terminal-service-session-cleanup).

    Ensures cleanup only kills sessions that THIS call actually created,
    preventing destruction of pre-existing sessions on error.
    """

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_window_name", return_value="w1"
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_terminal_id",
        return_value="tid1",
    )
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_no_kill_session_when_session_already_exists(
        self,
        mock_load_profile,
        mock_tid,
        mock_wname,
        mock_db_create,
        mock_db_delete,
        mock_pm,
        mock_tmux,
        mock_log_dir,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """When session already exists, cleanup must NOT kill the pre-existing session."""
        from cli_agent_orchestrator.services.terminal_service import create_terminal

        mock_tmux.session_exists.return_value = True  # session already exists

        with pytest.raises(ValueError, match="already exists"):
            await create_terminal(
                provider="kiro_cli",
                agent_profile="dev",
                session_name="cao-foo",
                new_session=True,
                allowed_tools=["*"],
            )

        mock_tmux.kill_session.assert_not_called()

    @pytest.mark.asyncio
    @patch(
        "cli_agent_orchestrator.services.terminal_service.get_terminal_metadata",
        return_value={"tmux_session": "cao-test-ses"},
    )
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_window_name", return_value="w1"
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.generate_terminal_id",
        return_value="tid1",
    )
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_kill_session_when_we_created_it_and_later_step_fails(
        self,
        mock_load_profile,
        mock_tid,
        mock_wname,
        mock_db_create,
        mock_db_delete,
        mock_pm,
        mock_tmux,
        mock_log_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
        _mock_get_terminal_metadata,  # the ownership witness the rollback reads
    ):
        """When we successfully created the session but a later step fails, cleanup SHOULD kill it."""
        from cli_agent_orchestrator.services.terminal_service import create_terminal

        mock_tmux.session_exists.return_value = False
        mock_tmux.create_session.return_value = "w1"
        mock_load_profile.return_value = AgentProfile(name="dev", description="Dev")

        mock_provider = MagicMock()
        # initialize is awaited inside create_terminal, so it must be an AsyncMock
        mock_provider.initialize = AsyncMock(side_effect=Exception("provider init failed"))
        mock_pm.create_provider.return_value = mock_provider

        with pytest.raises(Exception, match="provider init failed"):
            await create_terminal(
                provider="kiro_cli",
                agent_profile="dev",
                session_name="test-ses",
                new_session=True,
                allowed_tools=["*"],
            )

        mock_tmux.kill_session.assert_called_once()


class TestDeleteTerminal:
    """Test delete_terminal coverage including pipe-pane and kill_window."""

    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal", return_value=True)
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_delete_terminal_full_path(self, mock_meta, mock_tmux, mock_pm, mock_db_del):
        """Delete should stop pipe-pane, kill window, cleanup provider, delete DB record."""
        from cli_agent_orchestrator.services.terminal_service import delete_terminal

        mock_meta.return_value = {"tmux_session": "ses", "tmux_window": "win"}

        result = delete_terminal("tid1", end_reason="deleted")

        assert result is True
        mock_tmux.stop_pipe_pane.assert_called_once_with("ses", "win")
        mock_tmux.kill_window.assert_called_once_with("ses", "win")
        mock_pm.cleanup_provider.assert_called_once_with("tid1")

    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal", return_value=True)
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_delete_terminal_pipe_pane_failure_continues(
        self, mock_meta, mock_tmux, mock_pm, mock_db_del
    ):
        """Pipe-pane failure should be logged and not block deletion."""
        from cli_agent_orchestrator.services.terminal_service import delete_terminal

        mock_meta.return_value = {"tmux_session": "ses", "tmux_window": "win"}
        mock_tmux.stop_pipe_pane.side_effect = Exception("pipe error")

        result = delete_terminal("tid1", end_reason="deleted")

        assert result is True
        mock_tmux.kill_window.assert_called_once()

    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal", return_value=True)
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_delete_terminal_kill_window_failure_continues(
        self, mock_meta, mock_tmux, mock_pm, mock_db_del
    ):
        """Kill-window failure should be logged and not block deletion."""
        from cli_agent_orchestrator.services.terminal_service import delete_terminal

        mock_meta.return_value = {"tmux_session": "ses", "tmux_window": "win"}
        mock_tmux.kill_window.side_effect = Exception("kill error")

        result = delete_terminal("tid1", end_reason="deleted")

        assert result is True
        mock_pm.cleanup_provider.assert_called_once()

    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_delete_terminal_db_failure_raises(self, mock_meta, mock_tmux, mock_pm, mock_db_del):
        """DB delete failure should propagate."""
        from cli_agent_orchestrator.services.terminal_service import delete_terminal

        mock_meta.return_value = {"tmux_session": "ses", "tmux_window": "win"}
        mock_db_del.side_effect = Exception("DB error")

        with pytest.raises(Exception, match="DB error"):
            delete_terminal("tid1", end_reason="deleted")


class TestGetOutputContext:
    """Issue #638 review (fanhongy P3): the raw capture fed to the provider-error
    classifier. Its ``None`` return is the "do not classify" contract, so every
    branch must be pinned: a capture failure must never turn a real answer into a
    step failure."""

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_no_metadata_returns_none(self, mock_meta):
        from cli_agent_orchestrator.services.terminal_service import get_output_context

        mock_meta.return_value = None

        assert get_output_context("tid1") is None

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_rolling_buffer_is_returned(self, mock_meta, mock_monitor):
        from cli_agent_orchestrator.services.terminal_service import get_output_context

        mock_meta.return_value = {"tmux_session": "ses", "tmux_window": "win"}
        mock_monitor.get_buffer.return_value = "⏺ API Error: 400 nope\n❯"

        assert get_output_context("tid1") == "⏺ API Error: 400 nope\n❯"

    @patch("cli_agent_orchestrator.services.terminal_service.get_backend")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_empty_buffer_falls_back_to_backend_history(
        self, mock_meta, mock_monitor, mock_backend
    ):
        from cli_agent_orchestrator.services.terminal_service import get_output_context

        mock_meta.return_value = {"tmux_session": "ses", "tmux_window": "win"}
        mock_monitor.get_buffer.return_value = ""
        mock_backend.return_value.get_history.return_value = "raw scrollback"

        assert get_output_context("tid1") == "raw scrollback"
        mock_backend.return_value.get_history.assert_called_once_with("ses", "win")

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_exception_is_swallowed_and_returns_none(self, mock_meta):
        from cli_agent_orchestrator.services.terminal_service import get_output_context

        mock_meta.side_effect = RuntimeError("db down")

        assert get_output_context("tid1") is None


class TestGetRenderedOutputContext:
    """The rendered read that column-owned error families are classified from."""

    @patch("cli_agent_orchestrator.services.terminal_service.get_backend")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_reads_the_pane_even_with_a_rolling_buffer(self, mock_meta, mock_monitor, mock_backend):
        from cli_agent_orchestrator.services.terminal_service import get_rendered_output_context

        mock_meta.return_value = {"tmux_session": "ses", "tmux_window": "win"}
        mock_monitor.get_buffer.return_value = "raw stream"
        mock_backend.return_value.get_history.return_value = "rendered pane"

        assert get_rendered_output_context("tid1") == "rendered pane"
        mock_backend.return_value.get_history.assert_called_once_with("ses", "win")
        mock_monitor.get_buffer.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_no_metadata_returns_none(self, mock_meta):
        from cli_agent_orchestrator.services.terminal_service import get_rendered_output_context

        mock_meta.return_value = None

        assert get_rendered_output_context("tid1") is None

    @patch("cli_agent_orchestrator.services.terminal_service.get_backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_exception_is_swallowed_and_returns_none(self, mock_meta, mock_backend):
        from cli_agent_orchestrator.services.terminal_service import get_rendered_output_context

        mock_meta.return_value = {"tmux_session": "ses", "tmux_window": "win"}
        mock_backend.return_value.get_history.side_effect = RuntimeError("tmux gone")

        assert get_rendered_output_context("tid1") is None
