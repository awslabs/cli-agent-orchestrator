"""Tests for cleanup service."""

import logging
import os
import shutil
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome, TerminalCleanupResult
from cli_agent_orchestrator.clients.database import (
    Base,
    HandoffResultModel,
    get_handoff_result,
    upsert_handoff_result,
)
from cli_agent_orchestrator.services.cleanup_service import (
    _cleanup_old_vibe_dirs,
    cleanup_old_data,
    stale_terminal_runtime_is_live,
)


def test_startup_cleanup_retries_task_releases_only_when_enabled(monkeypatch, caplog):
    from cli_agent_orchestrator.services import cleanup_service, settings_service, task_service

    mock_session = MagicMock()
    monkeypatch.setattr(cleanup_service, "SessionLocal", mock_session)
    monkeypatch.setattr(cleanup_service, "TERMINAL_LOG_DIR", MagicMock(exists=lambda: False))
    monkeypatch.setattr(cleanup_service, "LOG_DIR", MagicMock(exists=lambda: False))
    monkeypatch.setattr(cleanup_service, "delete_old_handoff_results", lambda cutoff: 0)
    sweep = MagicMock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(task_service, "release_orphans", sweep)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: False)
    cleanup_old_data()
    sweep.assert_not_called()
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    cleanup_old_data()
    sweep.assert_called_once_with()
    assert "Task orphan sweep failed" in caplog.text


class TestCleanupOldData:
    """Tests for cleanup_old_data function."""

    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_cleanup_old_data_deletes_old_terminals(
        self, mock_log_dir, mock_terminal_log_dir, mock_session_local
    ):
        """Test that cleanup deletes old terminals from database."""
        # Setup mock database session
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.delete.return_value = 5

        # Setup mock directories (non-existent)
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False

        # Execute
        cleanup_old_data()

        # Verify terminal cleanup was called
        assert mock_db.query.called
        assert mock_db.commit.called

    @patch("cli_agent_orchestrator.services.cleanup_service.provider_manager")
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    @patch(
        "cli_agent_orchestrator.services.cleanup_service.stale_terminal_runtime_is_live",
        return_value=False,
    )
    def test_cleanup_old_data_retains_grok_row_when_provider_cleanup_is_deferred(
        self,
        mock_is_live,
        mock_log_dir,
        mock_terminal_log_dir,
        mock_session_local,
        mock_provider_manager,
    ):
        """Retention cleanup keeps the only retry handle for a private Grok home."""
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        old_terminal = MagicMock(id="retained-grok", provider="grok_cli")
        old_terminal_query = MagicMock()
        inbox_query = MagicMock()
        idempotency_query = MagicMock()
        mock_db.query.side_effect = [
            old_terminal_query,
            inbox_query,
            idempotency_query,
        ]
        old_terminal_query.filter.return_value.all.return_value = [old_terminal]
        inbox_query.filter.return_value.delete.return_value = 0
        idempotency_query.filter.return_value.delete.return_value = 0
        mock_provider_manager.cleanup_provider.return_value = False
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False

        cleanup_old_data()

        mock_provider_manager.cleanup_provider.assert_called_once_with("retained-grok")

    @pytest.mark.parametrize(
        "cleanup_done", [True, False], ids=["cleanup-done", "cleanup-deferred"]
    )
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.should_retain_deferred_failure_tombstone",
        return_value=False,
    )
    @patch("cli_agent_orchestrator.services.cleanup_service.status_monitor")
    @patch("cli_agent_orchestrator.services.cleanup_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.cleanup_service.provider_manager")
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    @patch(
        "cli_agent_orchestrator.services.cleanup_service.stale_terminal_runtime_is_live",
        return_value=False,
    )
    def test_cleanup_old_data_deletes_a_stale_vibe_row_only_after_provider_cleanup(
        self,
        mock_is_live,
        mock_log_dir,
        mock_terminal_log_dir,
        mock_session_local,
        mock_provider_manager,
        mock_fifo_manager,
        mock_status_monitor,
        mock_retain,
        mock_delete_row,
        mock_get_meta,
        caplog,
        cleanup_done,
    ):
        """Retention deletes a stale Vibe row only after provider cleanup reclaimed its files.

        Only ``cleanup_provider`` deletes ``tmp/vibe/<terminal-id>/``, which holds the agent
        file and ``mcp.json`` with the MCP servers' ``env``. After a restart the row is the
        only way back to that directory, so a deferred cleanup keeps the row and logs it.

        :param caplog: Captured log records.
        :param cleanup_done: What ``cleanup_provider`` returns for the Vibe terminal.
        """
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        old_terminal = MagicMock(id="old-vibe", provider="vibe")
        terminal_query = MagicMock()
        inbox_query = MagicMock()
        idempotency_query = MagicMock()
        mock_db.query.side_effect = [terminal_query, inbox_query, idempotency_query]
        terminal_query.filter.return_value.all.return_value = [old_terminal]
        inbox_query.filter.return_value.delete.return_value = 0
        idempotency_query.filter.return_value.delete.return_value = 0
        mock_get_meta.return_value = {"id": "old-vibe", "provider": "vibe"}
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False
        events = MagicMock()
        events.attach_mock(mock_provider_manager.cleanup_provider, "cleanup_provider")
        events.attach_mock(mock_delete_row, "delete_terminal_row")
        mock_delete_row.return_value = True
        mock_provider_manager.cleanup_provider.return_value = cleanup_done

        with caplog.at_level(logging.WARNING, logger=_CLEANUP_LOGGER):
            cleanup_old_data()

        delete_row = call.delete_terminal_row(
            "old-vibe", mock_get_meta.return_value, registry=None, end_reason="stale_cleanup"
        )
        assert events.mock_calls == [
            call.cleanup_provider("old-vibe"),
            *([delete_row] if cleanup_done else []),
        ]
        assert len([w for w in _warnings(caplog) if "old-vibe" in w]) == (0 if cleanup_done else 1)

    @patch("cli_agent_orchestrator.services.cleanup_service.status_monitor")
    @patch("cli_agent_orchestrator.services.cleanup_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_cleanup_old_data_deletes_old_inbox_messages(
        self,
        mock_log_dir,
        mock_terminal_log_dir,
        mock_session_local,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """Test that cleanup deletes old inbox messages from database."""
        # Setup mock database session
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.all.return_value = []
        mock_db.query.return_value.filter.return_value.delete.return_value = 10

        # Setup mock directories (non-existent)
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False

        # Execute
        cleanup_old_data()

        # Verify cleanup was called:
        # Session 1: terminal iteration. No old rows => no terminal row delete.
        # Sessions 2/3: inbox and idempotency-key deletes.
        assert mock_db.query.call_count >= 2
        assert mock_db.commit.call_count == 2

    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.should_retain_deferred_failure_tombstone",
        return_value=True,
    )
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_cleanup_old_data_never_ages_out_external_failure_tombstone(
        self,
        mock_log_dir,
        mock_terminal_log_dir,
        mock_session_local,
        mock_retain,
        mock_delete_row,
    ):
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        old_terminal = MagicMock(id="failed-kimi", provider="kimi_cli")
        terminal_query = MagicMock()
        inbox_query = MagicMock()
        idempotency_query = MagicMock()
        mock_db.query.side_effect = [terminal_query, inbox_query, idempotency_query]
        terminal_query.filter.return_value.all.return_value = [old_terminal]
        inbox_query.filter.return_value.delete.return_value = 0
        idempotency_query.filter.return_value.delete.return_value = 0
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False

        cleanup_old_data()

        mock_retain.assert_called_once_with("failed-kimi")
        mock_delete_row.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.delete_terminal_row", return_value=True
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.should_retain_deferred_failure_tombstone",
        return_value=False,
    )
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    @patch(
        "cli_agent_orchestrator.services.cleanup_service.stale_terminal_runtime_is_live",
        return_value=False,
    )
    def test_cleanup_old_data_deletes_normal_old_row_through_lifecycle_row_delete(
        self,
        mock_is_live,
        mock_log_dir,
        mock_terminal_log_dir,
        mock_session_local,
        mock_retain,
        mock_delete_row,
        mock_get_meta,
    ):
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        old_terminal = MagicMock(id="old-normal", provider="kimi_cli")
        terminal_query = MagicMock()
        inbox_query = MagicMock()
        idempotency_query = MagicMock()
        mock_db.query.side_effect = [terminal_query, inbox_query, idempotency_query]
        terminal_query.filter.return_value.all.return_value = [old_terminal]
        inbox_query.filter.return_value.delete.return_value = 0
        idempotency_query.filter.return_value.delete.return_value = 0
        mock_get_meta.return_value = {"id": "old-normal", "tmux_session": "cao-old"}
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False

        cleanup_old_data()

        mock_delete_row.assert_called_once_with(
            "old-normal", mock_get_meta.return_value, registry=None, end_reason="stale_cleanup"
        )

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.should_retain_deferred_failure_tombstone",
        return_value=False,
    )
    @patch("cli_agent_orchestrator.services.cleanup_service.status_monitor")
    @patch("cli_agent_orchestrator.services.cleanup_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    @patch("cli_agent_orchestrator.services.cleanup_service.get_backend")
    def test_cleanup_old_data_retains_row_of_a_still_running_agent(
        self,
        mock_get_backend,
        mock_log_dir,
        mock_terminal_log_dir,
        mock_session_local,
        mock_fifo_manager,
        mock_status_monitor,
        mock_retain,
        mock_delete_row,
        mock_get_meta,
    ):
        """An aged-out row whose agent is still running is never deleted (#708).

        ``last_active`` only moves on input delivery, so a healthy agent nobody
        has messaged for RETENTION_DAYS is selected by the sweep. Deleting its
        row does not kill it -- it only makes it permanently unaddressable, and
        its queued inbox messages leave the reconcile sweep's join forever.
        """
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        old_terminal = MagicMock(
            id="live-but-quiet", provider="claude_code", tmux_session="cao-s", tmux_window="w0"
        )
        terminal_query = MagicMock()
        inbox_query = MagicMock()
        idempotency_query = MagicMock()
        mock_db.query.side_effect = [terminal_query, inbox_query, idempotency_query]
        terminal_query.filter.return_value.all.return_value = [old_terminal]
        inbox_query.filter.return_value.delete.return_value = 0
        idempotency_query.filter.return_value.delete.return_value = 0
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False

        backend = mock_get_backend.return_value
        backend.cleanup_terminal_exact.return_value = TerminalCleanupResult(
            TerminalCleanupOutcome.STILL_PRESENT, "pane carrying the id is present"
        )

        cleanup_old_data()

        mock_delete_row.assert_not_called()
        mock_fifo_manager.stop_reader.assert_not_called()
        mock_status_monitor.clear_terminal.assert_not_called()

    @patch("cli_agent_orchestrator.services.cleanup_service.get_backend")
    def test_stale_terminal_runtime_is_live_reports_gone_for_a_dead_session(self, mock_get_backend):
        backend = mock_get_backend.return_value
        backend.cleanup_terminal_exact.return_value = TerminalCleanupResult(
            TerminalCleanupOutcome.ABSENT, "session is gone"
        )

        terminal = MagicMock(id="t", tmux_session="cao-dead", tmux_window="w0")

        assert stale_terminal_runtime_is_live(terminal) is False
        backend.cleanup_terminal_exact.assert_called_once_with("t", "cao-dead", "w0", close=False)

    @patch("cli_agent_orchestrator.services.cleanup_service.get_backend")
    def test_stale_terminal_runtime_is_live_reports_gone_for_a_killed_window(
        self, mock_get_backend
    ):
        """Session alive but this terminal's window gone: the row may age out."""
        backend = mock_get_backend.return_value
        backend.cleanup_terminal_exact.return_value = TerminalCleanupResult(
            TerminalCleanupOutcome.ABSENT, "no object carries this terminal id"
        )

        terminal = MagicMock(id="t", tmux_session="cao-s", tmux_window="w9")

        assert stale_terminal_runtime_is_live(terminal) is False

    @patch("cli_agent_orchestrator.services.cleanup_service.get_backend")
    def test_stale_terminal_runtime_is_live_fails_closed_when_unanswerable(self, mock_get_backend):
        """A lookup error must never be read as 'the agent is gone'."""
        backend = mock_get_backend.return_value
        backend.cleanup_terminal_exact.side_effect = RuntimeError("tmux server unreachable")

        terminal = MagicMock(id="t", tmux_session="cao-s", tmux_window="w0")

        assert stale_terminal_runtime_is_live(terminal) is True

    @patch("cli_agent_orchestrator.services.cleanup_service.get_backend")
    def test_stale_terminal_runtime_is_live_retains_on_unknown_outcome(self, mock_get_backend):
        """UNKNOWN (ambiguous identity, unreadable listing, ...) must retain, not delete."""
        backend = mock_get_backend.return_value
        backend.cleanup_terminal_exact.return_value = TerminalCleanupResult(
            TerminalCleanupOutcome.UNKNOWN, "could not list tmux sessions"
        )

        terminal = MagicMock(id="t", tmux_session="cao-s", tmux_window="w0")

        assert stale_terminal_runtime_is_live(terminal) is True

    @patch("cli_agent_orchestrator.services.cleanup_service.get_backend")
    def test_stale_terminal_runtime_is_live_fails_closed_against_real_tmux_client(
        self, mock_get_backend
    ):
        """Drive the real client's exception-to-UNKNOWN behaviour, not a mock.

        A mock whose pane helper raises directly proves nothing about
        production: ``TmuxClient.cleanup_terminal_exact`` catches
        ``TmuxLookupError`` internally and reports ``UNKNOWN`` rather than
        letting the exception escape (#708 fail-open regression -- the old
        window-level probe's ``except`` branch was unreachable dead code
        because ``get_pane_current_command`` swallowed the same error and
        returned ``None``, which the old gate read as "window gone").
        """
        from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend
        from cli_agent_orchestrator.clients.tmux import TmuxClient, TmuxLookupError

        backend = TmuxBackend(client=TmuxClient())
        mock_get_backend.return_value = backend
        with patch.object(
            backend._client,
            "_sessions_for_identity_scan",
            side_effect=TmuxLookupError("tmux server unreachable"),
        ):
            terminal = MagicMock(id="t", tmux_session="cao-s", tmux_window="w0")
            assert stale_terminal_runtime_is_live(terminal) is True

    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_cleanup_old_data_deletes_old_terminal_log_files(self, mock_session_local):
        """Test that cleanup deletes old terminal log files."""
        # Setup mock database session
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.delete.return_value = 0

        # Create temp directory with old and new log files
        with tempfile.TemporaryDirectory() as tmpdir:
            terminal_log_dir = Path(tmpdir) / "terminal"
            terminal_log_dir.mkdir()

            # Create old log file (older than retention period)
            old_log = terminal_log_dir / "old.log"
            old_log.write_text("old log content")
            old_time = (datetime.now() - timedelta(days=10)).timestamp()
            import os

            os.utime(old_log, (old_time, old_time))

            # Create new log file (within retention period)
            new_log = terminal_log_dir / "new.log"
            new_log.write_text("new log content")

            with patch(
                "cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR",
                terminal_log_dir,
            ):
                with patch(
                    "cli_agent_orchestrator.services.cleanup_service.LOG_DIR",
                    Path(tmpdir) / "nonexistent",
                ):
                    cleanup_old_data()

            # Verify old log was deleted, new log remains
            assert not old_log.exists()
            assert new_log.exists()

    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_cleanup_old_data_deletes_old_server_log_files(self, mock_session_local):
        """Test that cleanup deletes old server log files."""
        # Setup mock database session
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.delete.return_value = 0

        # Create temp directory with old and new log files
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir) / "logs"
            log_dir.mkdir()

            # Create old log file
            old_log = log_dir / "server_old.log"
            old_log.write_text("old server log")
            old_time = (datetime.now() - timedelta(days=10)).timestamp()
            import os

            os.utime(old_log, (old_time, old_time))

            # Create new log file
            new_log = log_dir / "server_new.log"
            new_log.write_text("new server log")

            with patch(
                "cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR",
                Path(tmpdir) / "nonexistent",
            ):
                with patch(
                    "cli_agent_orchestrator.services.cleanup_service.LOG_DIR",
                    log_dir,
                ):
                    cleanup_old_data()

            # Verify old log was deleted, new log remains
            assert not old_log.exists()
            assert new_log.exists()

    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_cleanup_old_data_handles_database_error(
        self, mock_log_dir, mock_terminal_log_dir, mock_session_local
    ):
        """Test that cleanup handles database errors gracefully."""
        # Setup mock database session to raise an error
        mock_session_local.return_value.__enter__.side_effect = Exception("Database error")

        # Setup mock directories (non-existent)
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False

        # Execute - should not raise exception
        cleanup_old_data()  # Should log error but not raise

    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_cleanup_old_data_handles_empty_directories(
        self, mock_log_dir, mock_terminal_log_dir, mock_session_local
    ):
        """Test that cleanup handles empty or non-existent directories."""
        # Setup mock database session
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.delete.return_value = 0

        # Setup mock directories as non-existent
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False

        # Execute - should complete without error
        cleanup_old_data()

        # Verify database operations still occurred
        assert mock_db.query.called

    @patch("cli_agent_orchestrator.services.cleanup_service.status_monitor")
    @patch("cli_agent_orchestrator.services.cleanup_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 30)
    def test_cleanup_uses_correct_retention_period(
        self, mock_session_local, mock_fifo_manager, mock_status_monitor
    ):
        """Test that cleanup uses the configured retention period."""
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db

        # Capture the filter argument to verify cutoff date
        filter_calls = []

        def capture_filter(condition):
            filter_calls.append(condition)
            mock_result = MagicMock()
            mock_result.all.return_value = []
            mock_result.delete.return_value = 0
            return mock_result

        mock_db.query.return_value.filter = capture_filter

        with patch(
            "cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR"
        ) as mock_terminal:
            with patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR") as mock_log:
                mock_terminal.exists.return_value = False
                mock_log.exists.return_value = False
                cleanup_old_data()

        # Verify filter was called (terminals: .all() + .delete(), inbox: .delete())
        assert len(filter_calls) >= 2


class TestHandoffResultRetention:
    """The handoff_results sweep (issue #447), PR #453 review findings 1 and 7.

    Two distinct gaps, two tests. Finding 1 is the CLOCK: every other swept table
    defaults its timestamp to naive-local ``datetime.now``, so ``cutoff_date``
    matches them, but ``HandoffResultModel.created_at`` defaults to ``_utcnow()``
    and SQLite keeps only the UTC wall-clock -- a local cutoff therefore deletes
    rows UTC-offset hours early or late. Finding 7 is the WIRING: every other
    cleanup test here patches ``cleanup_service.SessionLocal``, which does NOT
    intercept the ``database.SessionLocal`` that ``delete_old_handoff_results``
    opens internally, so no existing test touches the handoff table at all.
    """

    @patch("cli_agent_orchestrator.services.cleanup_service.delete_old_handoff_results")
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 30)
    def test_handoff_sweep_uses_a_tz_aware_utc_cutoff(
        self, mock_log_dir, mock_terminal_log_dir, mock_session_local, mock_delete
    ):
        """The cutoff handed to the handoff sweep must be tz-aware UTC, not the
        naive-local ``cutoff_date`` the sibling tables use.

        The ``tzinfo is not None`` assertion is what makes this non-vacuous and
        TZ-independent: the pre-fix code passed ``cutoff_date``, which is naive in
        EVERY timezone including UTC, so this fails on the old code without needing
        the suite to run east of Greenwich.
        """
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.delete.return_value = 0
        mock_db.query.return_value.filter.return_value.all.return_value = []
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False
        mock_delete.return_value = 0

        cleanup_old_data()

        mock_delete.assert_called_once()
        cutoff = mock_delete.call_args[0][0]
        assert cutoff.tzinfo is not None, "handoff cutoff must be tz-aware, not naive local"
        assert cutoff.utcoffset() == timedelta(0), "handoff cutoff must be UTC"
        expected = datetime.now(timezone.utc) - timedelta(days=30)
        assert abs((cutoff - expected).total_seconds()) < 60

    @patch("cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.LOG_DIR")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 30)
    def test_handoff_sweep_reaches_the_real_table(
        self, mock_log_dir, mock_terminal_log_dir, monkeypatch
    ):
        """End-to-end through the REAL ``delete_old_handoff_results``: an aged row is
        swept and a fresh one survives.

        ``database.SessionLocal`` is patched in ADDITION to
        ``cleanup_service.SessionLocal`` -- patching only the latter (what every
        other test in this file does) leaves the handoff sweep talking to the
        operator's real DB, which is why this path shipped unverified.
        """
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=engine)
        TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
        monkeypatch.setattr("cli_agent_orchestrator.clients.database.SessionLocal", TestSession)
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.cleanup_service.SessionLocal", TestSession
        )
        mock_log_dir.exists.return_value = False
        mock_terminal_log_dir.exists.return_value = False

        upsert_handoff_result("aged", "completed", last_message="old output")
        upsert_handoff_result("fresh", "completed", last_message="new output")
        with TestSession() as db:
            row = db.query(HandoffResultModel).filter(HandoffResultModel.job_id == "aged").first()
            row.created_at = datetime.now(timezone.utc) - timedelta(days=31)
            db.commit()

        cleanup_old_data()

        assert get_handoff_result("aged") is None
        assert get_handoff_result("fresh") is not None


_CLEANUP_LOGGER = "cli_agent_orchestrator.services.cleanup_service"


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the messages that the cleanup service logged at ``WARNING`` or above.

    :param caplog: Captured log records.
    :returns: The formatted messages, oldest first.
    """
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == _CLEANUP_LOGGER and record.levelno >= logging.WARNING
    ]


def _age_tree(root: Path, days: int) -> None:
    """Set the access and modification times of ``root`` and of every path below it.

    Creating a child bumps its parent directory's mtime, so call this only after the
    whole tree is built.

    :param root: Top of the tree to age.
    :param days: How many days in the past the new times are.
    """
    old = (datetime.now() - timedelta(days=days)).timestamp()
    for path in (root, *root.rglob("*")):
        os.utime(path, (old, old))


def _make_vibe_dir(vibe_root: Path, terminal_id: str, days: int = 10) -> Path:
    """Create a Vibe session store with one journal segment, all of it ``days`` old.

    :param vibe_root: The ``LOG_DIR / "vibe"`` directory to create it in.
    :param terminal_id: Name of the per-terminal directory.
    :param days: Age of every path in the store.
    :returns: The per-terminal directory.
    """
    entry = vibe_root / terminal_id
    journal = entry / "sessions" / "unified" / "s1" / "journal" / "001.jsonl"
    journal.parent.mkdir(parents=True)
    journal.write_text("{}\n")
    _age_tree(entry, days=days)
    return entry


class TestVibeSessionRetention:
    """Retention of the Mistral Vibe session stores under ``LOG_DIR / "vibe"``.

    ``VibeCliProvider.cleanup`` keeps ``logs/vibe/<terminal-id>/`` when the terminal is
    deleted, so the retention sweep is the only thing that removes one.
    """

    @patch(
        "cli_agent_orchestrator.services.terminal_service.get_terminal_metadata",
        return_value=None,
    )
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_cleanup_old_data_deletes_aged_out_vibe_dir_of_a_deleted_terminal(
        self, mock_session_local, mock_get_meta, tmp_path, monkeypatch
    ):
        """An aged-out ``logs/vibe/<terminal-id>/`` whose terminal row is gone is deleted.

        Driven through :func:`cleanup_old_data` with a real ``LOG_DIR``, so it also proves
        the call site. With ``RETENTION_DAYS`` at 7, a 10-day-old store goes and a 5-day-old
        one stays, which pins the cutoff passed in.
        """
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.delete.return_value = 0
        log_dir = tmp_path / "logs"
        dead = _make_vibe_dir(log_dir / "vibe", "dead-term")
        recent = _make_vibe_dir(log_dir / "vibe", "recent-term", days=5)
        monkeypatch.setattr("cli_agent_orchestrator.services.cleanup_service.LOG_DIR", log_dir)
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR", tmp_path / "none"
        )

        cleanup_old_data()

        assert not dead.exists()
        assert recent.exists()
        mock_get_meta.assert_called_once_with("dead-term")

    def test_recent_nested_journal_write_keeps_an_old_vibe_dir(self, tmp_path):
        """A recent turn in ``sessions/unified/<sid>/journal/`` keeps the whole directory.

        A POSIX directory's own ``st_mtime`` moves only when its direct entries change, so
        the top-level ``st_mtime`` of a store in use can be as old as its creation. Both
        rows are gone, so only the age decides; the deleted sibling proves the sweep ran.
        """
        vibe_root = tmp_path / "vibe"
        active = _make_vibe_dir(vibe_root, "active-term")
        os.utime(active / "sessions" / "unified" / "s1" / "journal" / "001.jsonl")
        dead = _make_vibe_dir(vibe_root, "dead-term")
        terminal_service = MagicMock()
        terminal_service.get_terminal_metadata.return_value = None
        cutoff_ts = (datetime.now() - timedelta(days=7)).timestamp()

        deleted = _cleanup_old_vibe_dirs(vibe_root, cutoff_ts, terminal_service)

        assert deleted == 1
        assert active.exists()
        assert not dead.exists()

    @pytest.mark.parametrize(
        "kept_row",
        [{"id": "kept-term"}, RuntimeError("database is locked")],
        ids=["terminal-row-exists", "lookup-raises"],
    )
    def test_aged_out_vibe_dir_is_kept_while_its_row_exists_or_is_unknowable(
        self, tmp_path, kept_row
    ):
        """An aged-out directory is deleted only on proof that its terminal row is gone.

        A row that still exists keeps the directory, and so does a lookup that raises.
        Called directly, because :func:`cleanup_old_data` swallows every exception and
        would hide a lookup error that escapes the helper. The sibling with no row is
        deleted in the same call, so a helper that deletes nothing cannot pass.
        """
        vibe_root = tmp_path / "vibe"
        kept = _make_vibe_dir(vibe_root, "kept-term")
        dead = _make_vibe_dir(vibe_root, "dead-term")

        def get_terminal_metadata(terminal_id):
            """Report no row for ``dead-term``; return or raise ``kept_row`` otherwise."""
            if terminal_id == "dead-term":
                return None
            if isinstance(kept_row, Exception):
                raise kept_row
            return kept_row

        terminal_service = MagicMock()
        terminal_service.get_terminal_metadata.side_effect = get_terminal_metadata
        cutoff_ts = (datetime.now() - timedelta(days=7)).timestamp()

        deleted = _cleanup_old_vibe_dirs(vibe_root, cutoff_ts, terminal_service)

        assert deleted == 1
        assert kept.exists()
        assert not dead.exists()

    def test_a_file_and_a_symlink_in_the_vibe_root_are_skipped(self, tmp_path, caplog):
        """A regular file and a symlink in ``logs/vibe/`` are left alone; an aged sibling goes.

        Only a real directory can be a terminal's store, so neither is aged, looked up or
        deleted, and neither logs a warning. Both are old themselves, and the symlink points
        at an old store outside the root, so only the skip keeps them.

        :param tmp_path: Temporary directory.
        :param caplog: Captured log records.
        """
        vibe_root = tmp_path / "vibe"
        dead = _make_vibe_dir(vibe_root, "dead-term")
        target = _make_vibe_dir(tmp_path / "elsewhere", "linked-term")
        stray = vibe_root / "stray.log"
        stray.write_text("x\n")
        link = vibe_root / "linked-term"
        link.symlink_to(target, target_is_directory=True)
        old = (datetime.now() - timedelta(days=10)).timestamp()
        for path in (stray, link):
            os.utime(path, (old, old), follow_symlinks=False)
        terminal_service = MagicMock()
        terminal_service.get_terminal_metadata.return_value = None
        cutoff_ts = (datetime.now() - timedelta(days=7)).timestamp()

        with caplog.at_level(logging.WARNING, logger=_CLEANUP_LOGGER):
            deleted = _cleanup_old_vibe_dirs(vibe_root, cutoff_ts, terminal_service)

        assert deleted == 1
        assert not dead.exists()
        assert stray.read_text() == "x\n"
        assert link.is_symlink()
        assert (target / "sessions" / "unified" / "s1" / "journal" / "001.jsonl").exists()
        terminal_service.get_terminal_metadata.assert_called_once_with("dead-term")
        assert _warnings(caplog) == []

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permission bits")
    @pytest.mark.parametrize(
        "mode", [0o000, 0o400], ids=["unlistable-subdirectory", "unreadable-child-age"]
    )
    def test_a_subdirectory_that_cannot_be_read_keeps_the_vibe_dir(self, tmp_path, caplog, mode):
        """A store with a subdirectory whose contents have no readable age is kept untouched.

        With mode ``0o000`` the walk cannot list the subdirectory; with ``0o400`` it lists
        it, but the ``lstat`` of the file in it fails. Either way the age is unknown, so the
        sweep fails closed: ``shutil.rmtree`` runs only for the aged sibling, the readable
        journal stays, and a warning names the kept store.

        :param tmp_path: Temporary directory.
        :param caplog: Captured log records.
        :param mode: Permission bits of the subdirectory during the sweep.
        """
        vibe_root = tmp_path / "vibe"
        kept = _make_vibe_dir(vibe_root, "kept-term")
        locked = kept / "mcp-descriptors"
        locked.mkdir()
        (locked / "cache.json").write_text("{}\n")
        _age_tree(kept, days=10)
        dead = _make_vibe_dir(vibe_root, "dead-term")
        terminal_service = MagicMock()
        terminal_service.get_terminal_metadata.return_value = None
        cutoff_ts = (datetime.now() - timedelta(days=7)).timestamp()

        locked.chmod(mode)
        try:
            with (
                patch(
                    "cli_agent_orchestrator.services.cleanup_service.shutil.rmtree",
                    wraps=shutil.rmtree,
                ) as rmtree,
                caplog.at_level(logging.WARNING, logger=_CLEANUP_LOGGER),
            ):
                deleted = _cleanup_old_vibe_dirs(vibe_root, cutoff_ts, terminal_service)
        finally:
            locked.chmod(0o700)

        assert deleted == 1
        assert not dead.exists()
        rmtree.assert_called_once_with(dead)
        assert (kept / "sessions" / "unified" / "s1" / "journal" / "001.jsonl").exists()
        [warning] = _warnings(caplog)
        assert str(kept) in warning

    @patch(
        "cli_agent_orchestrator.services.cleanup_service.delete_old_handoff_results",
        return_value=0,
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.get_terminal_metadata",
        return_value=None,
    )
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_a_failed_delete_is_logged_and_the_sweep_goes_on(
        self, mock_session_local, mock_get_meta, mock_handoff, tmp_path, monkeypatch, caplog
    ):
        """A store that ``shutil.rmtree`` cannot delete is logged, and the sweep goes on.

        The first deletion fails, whichever store ``iterdir`` gives first. The other aged
        store is still deleted, and :func:`cleanup_old_data` still runs its later steps.

        :param mock_session_local: Patched database session factory.
        :param mock_get_meta: Patched terminal row lookup; no store has a row.
        :param mock_handoff: Patched handoff-result sweep that runs after the Vibe sweep.
        :param tmp_path: Temporary directory.
        :param monkeypatch: Pytest monkeypatch fixture.
        :param caplog: Captured log records.
        """
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.delete.return_value = 0
        log_dir = tmp_path / "logs"
        stores = {_make_vibe_dir(log_dir / "vibe", name) for name in ("a-term", "b-term")}
        monkeypatch.setattr("cli_agent_orchestrator.services.cleanup_service.LOG_DIR", log_dir)
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR", tmp_path / "none"
        )
        real_rmtree = shutil.rmtree
        attempts: list[Path] = []

        def rmtree(path, *args, **kwargs):
            """Fail the first deletion; delete the later ones as ``shutil.rmtree`` does."""
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError(13, "Permission denied", str(path))
            real_rmtree(path, *args, **kwargs)

        with (
            patch("cli_agent_orchestrator.services.cleanup_service.shutil.rmtree", rmtree),
            caplog.at_level(logging.WARNING, logger=_CLEANUP_LOGGER),
        ):
            cleanup_old_data()

        failed, removed = attempts
        assert {failed, removed} == stores
        assert failed.exists()
        assert not removed.exists()
        [warning] = [w for w in _warnings(caplog) if "Vibe session directory" in w]
        assert str(failed) in warning
        mock_handoff.assert_called_once()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permission bits")
    def test_read_only_plugin_package_copies_are_deleted(self, tmp_path, caplog):
        """A store holding Vibe's read-only copies of its plugin packages is deleted whole.

        Vibe 3.2 copies its own plugin packages under ``sessions/plugins/packages/`` with the
        read-only modes of their pinned checkout (``0o555`` directories, ``0o444`` files),
        and ``shutil.rmtree`` cannot unlink an entry of a directory without write access.
        The sweep gives the owner write access to each directory of the store first. It
        does not follow the symlink to a read-only directory outside the store, and it
        leaves file modes alone: the hard-linked file shares its mode with its path outside
        the store.

        :param tmp_path: Temporary directory.
        :param caplog: Captured log records.
        """
        vibe_root = tmp_path / "vibe"
        dead = _make_vibe_dir(vibe_root, "dead-term")
        packages = dead / "sessions" / "plugins" / "packages"
        package = packages / "pkg"
        package.mkdir(parents=True)
        (package / "plugin.toml").write_text("name = 'pkg'\n")
        outside_file = tmp_path / "outside.toml"
        outside_file.write_text("x\n")
        os.link(outside_file, package / "linked.toml")
        outside_dir = tmp_path / "outside-dir"
        outside_dir.mkdir()
        link = package / "outside-dir"
        link.symlink_to(outside_dir, target_is_directory=True)
        _age_tree(dead, days=10)
        old = (datetime.now() - timedelta(days=10)).timestamp()
        os.utime(link, (old, old), follow_symlinks=False)
        terminal_service = MagicMock()
        terminal_service.get_terminal_metadata.return_value = None
        cutoff_ts = (datetime.now() - timedelta(days=7)).timestamp()

        for path, mode in (
            (package / "plugin.toml", 0o444),
            (outside_file, 0o444),
            (outside_dir, 0o555),
            (package, 0o555),
            (packages, 0o555),
        ):
            path.chmod(mode)
        try:
            with caplog.at_level(logging.WARNING, logger=_CLEANUP_LOGGER):
                deleted = _cleanup_old_vibe_dirs(vibe_root, cutoff_ts, terminal_service)
        finally:
            for path in (packages, package):
                if path.exists():
                    path.chmod(0o700)

        assert deleted == 1
        assert not dead.exists()
        assert _warnings(caplog) == []
        assert stat.S_IMODE(outside_file.stat().st_mode) == 0o444
        assert stat.S_IMODE(outside_dir.stat().st_mode) == 0o555

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permission bits")
    @patch(
        "cli_agent_orchestrator.services.cleanup_service.delete_old_handoff_results",
        return_value=0,
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service.get_terminal_metadata",
        return_value=None,
    )
    @patch("cli_agent_orchestrator.services.cleanup_service.SessionLocal")
    @patch("cli_agent_orchestrator.services.cleanup_service.RETENTION_DAYS", 7)
    def test_an_unlistable_vibe_root_skips_only_the_vibe_sweep(
        self, mock_session_local, mock_get_meta, mock_handoff, tmp_path, monkeypatch, caplog
    ):
        """A ``logs/vibe`` that cannot be listed skips the Vibe sweep with a warning, and only it.

        The listing error must not reach the outer handler of :func:`cleanup_old_data`,
        which would skip the handoff-result sweep after it. The store inside is kept.

        :param mock_session_local: Patched database session factory.
        :param mock_get_meta: Patched terminal row lookup; no store has a row.
        :param mock_handoff: Patched handoff-result sweep that runs after the Vibe sweep.
        :param tmp_path: Temporary directory.
        :param monkeypatch: Pytest monkeypatch fixture.
        :param caplog: Captured log records.
        """
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.delete.return_value = 0
        log_dir = tmp_path / "logs"
        vibe_root = log_dir / "vibe"
        store = _make_vibe_dir(vibe_root, "dead-term")
        monkeypatch.setattr("cli_agent_orchestrator.services.cleanup_service.LOG_DIR", log_dir)
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.cleanup_service.TERMINAL_LOG_DIR", tmp_path / "none"
        )

        vibe_root.chmod(0o000)
        try:
            with caplog.at_level(logging.WARNING, logger=_CLEANUP_LOGGER):
                cleanup_old_data()
        finally:
            vibe_root.chmod(0o700)

        mock_handoff.assert_called_once()
        assert store.exists()
        [warning] = [w for w in _warnings(caplog) if str(vibe_root) in w]
        assert "skipping the Vibe session sweep" in warning
        mock_get_meta.assert_not_called()

    def test_an_entry_whose_type_cannot_be_read_is_kept_and_the_sweep_goes_on(
        self, tmp_path, caplog
    ):
        """An entry of ``logs/vibe`` whose type cannot be read is kept with a warning.

        For an entry of a directory that can be listed but not searched (mode ``0o400``),
        ``Path.is_symlink`` raises ``PermissionError`` on Python 3.11 and 3.12, the
        versions CI runs; later versions return False. The patch raises for one entry on
        every version. The aged sibling is still deleted.

        :param tmp_path: Temporary directory.
        :param caplog: Captured log records.
        """
        vibe_root = tmp_path / "vibe"
        kept = _make_vibe_dir(vibe_root, "kept-term")
        dead = _make_vibe_dir(vibe_root, "dead-term")
        real_is_symlink = Path.is_symlink

        def is_symlink(path):
            """Raise for ``kept`` as Python 3.11 does when ``lstat`` is refused."""
            if path == kept:
                raise PermissionError(13, "Permission denied", str(path))
            return real_is_symlink(path)

        terminal_service = MagicMock()
        terminal_service.get_terminal_metadata.return_value = None
        cutoff_ts = (datetime.now() - timedelta(days=7)).timestamp()

        with (
            patch.object(type(kept), "is_symlink", is_symlink),
            caplog.at_level(logging.WARNING, logger=_CLEANUP_LOGGER),
        ):
            deleted = _cleanup_old_vibe_dirs(vibe_root, cutoff_ts, terminal_service)

        assert deleted == 1
        assert kept.exists()
        assert not dead.exists()
        [warning] = _warnings(caplog)
        assert str(kept) in warning
