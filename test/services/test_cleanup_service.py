"""Tests for cleanup service."""

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome, TerminalCleanupResult
from cli_agent_orchestrator.clients import database as _database
from cli_agent_orchestrator.clients.database import (
    Base,
    HandoffResultModel,
    get_handoff_result,
    upsert_handoff_result,
)
from cli_agent_orchestrator.services import cleanup_service as _cleanup
from cli_agent_orchestrator.services import terminal_service as _terminal_service
from cli_agent_orchestrator.services.cleanup_service import (
    cleanup_old_data,
    stale_terminal_runtime_is_live,
)
from cli_agent_orchestrator.services.settings_service import IdleTimeoutSettings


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


# -- Idle-timeout sweep (#89) -------------------------------------------------------------

_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
_WINDOW = 30  # minutes


class _World:
    """Rows, inbox, keep marks, status rows and a delete log for one sweep."""

    def __init__(self):
        self.rows = {}
        self.meta = {}
        self.pending = {}
        self.kept = set()
        self.quiet_since = {}
        self.deleted = []
        self.delete_result = True

    def add(self, tid, status="idle", quiet_minutes=60, caller="sup00001", **row):
        self.rows[tid] = {"id": tid, "status": status, "kept_until": None, **row}
        self.meta[tid] = {"id": tid, "caller_id": caller, "last_active": None}
        self.quiet_since[tid] = (
            _NOW - timedelta(minutes=quiet_minutes) if quiet_minutes is not None else None
        )


@pytest.fixture
def world(monkeypatch):
    w = _World()

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return _NOW

    monkeypatch.setattr(_cleanup, "datetime", _FrozenDatetime)
    monkeypatch.setattr(
        _cleanup, "_idle_timeout_settings", lambda: IdleTimeoutSettings(True, _WINDOW)
    )
    monkeypatch.setattr(_cleanup, "_rows_with_status", lambda: list(w.rows.values()))
    monkeypatch.setattr(
        _database, "list_kept_terminals", lambda *a: [{"terminal_id": t} for t in w.kept]
    )
    monkeypatch.setattr(_database, "get_kept_terminal", lambda t: {} if t in w.kept else None)
    monkeypatch.setattr(
        _database,
        "get_pending_inbox_counts",
        lambda ids: {t: w.pending[t] for t in ids if w.pending.get(t)},
    )
    monkeypatch.setattr(
        _database, "get_quiet_since", lambda ids, statuses: {t: w.quiet_since[t] for t in ids}
    )
    monkeypatch.setattr(_database, "get_terminal_metadata", lambda t: w.meta.get(t))

    def delete(tid, registry=None, *, end_reason):
        w.deleted.append((tid, end_reason))
        return w.delete_result

    monkeypatch.setattr(_terminal_service, "delete_terminal", delete)
    return w


class TestSweepIdleTerminals:
    def test_off_does_nothing_and_reads_nothing(self, monkeypatch):
        monkeypatch.setattr(_cleanup, "_idle_timeout_settings", lambda: None)
        monkeypatch.setattr(
            _cleanup, "_rows_with_status", lambda: pytest.fail("read rows while off")
        )
        assert _cleanup.sweep_idle_terminals() == {}

    def test_closes_an_idle_child_past_the_window_with_its_own_end_reason(self, world):
        world.add("old00001", quiet_minutes=31)
        assert _cleanup.sweep_idle_terminals() == {"closed": 1}
        assert world.deleted == [("old00001", "idle_timeout")]

    @pytest.mark.parametrize("status", ["idle", "completed"])
    def test_idle_and_completed_both_count_as_quiet(self, world, status):
        world.add("old00002", status=status)
        assert _cleanup.sweep_idle_terminals() == {"closed": 1}

    def test_just_under_the_window_is_left_alone(self, world):
        world.add("new00001", quiet_minutes=29)
        assert _cleanup.sweep_idle_terminals() == {"recent": 1}
        assert world.deleted == []

    @pytest.mark.parametrize("status", ["processing", "waiting_user_answer", "error"])
    def test_a_working_or_waiting_child_is_never_closed(self, world, status):
        world.add("busy0001", status=status)
        assert _cleanup.sweep_idle_terminals() == {"busy": 1}
        assert world.deleted == []

    @pytest.mark.parametrize("status", ["unknown", None])
    def test_an_unanswerable_status_is_its_own_count_and_not_closed(self, world, status):
        world.add("unkn0001", status=status)
        assert _cleanup.sweep_idle_terminals() == {"unknown": 1}
        assert world.deleted == []

    def test_a_child_with_pending_inbox_messages_is_left_alone(self, world):
        world.add("inbx0001")
        world.pending["inbx0001"] = 2
        assert _cleanup.sweep_idle_terminals() == {"pending_inbox": 1}
        assert world.deleted == []

    def test_a_message_that_arrives_during_the_pass_still_saves_it(self, world, monkeypatch):
        world.add("late0001")
        calls = []

        def counts(ids):
            calls.append(list(ids))
            return {"late0001": 1} if len(calls) > 1 else {}

        monkeypatch.setattr(_database, "get_pending_inbox_counts", counts)
        assert _cleanup.sweep_idle_terminals() == {"pending_inbox": 1}
        assert world.deleted == []

    def test_a_kept_child_belongs_to_the_keep_reaper(self, world):
        world.add("kept0001")
        world.kept.add("kept0001")
        world.add("kept0002", kept_until=_NOW + timedelta(minutes=5))
        assert _cleanup.sweep_idle_terminals() == {"kept": 2}
        assert world.deleted == []

    def test_a_root_terminal_is_never_closed(self, world):
        world.add("root0001", caller=None)
        assert _cleanup.sweep_idle_terminals() == {"not_eligible": 1}
        assert world.deleted == []

    def test_a_deferred_init_row_is_never_closed(self, world):
        world.add("dfrd0001", deferred_init_failure={"reason": "x"})
        world.add("dfrd0002", deferred_init_external_owner=True)
        assert _cleanup.sweep_idle_terminals() == {"not_eligible": 2}

    def test_no_status_row_means_no_honest_start_so_it_is_kept(self, world):
        world.add("norc0001", quiet_minutes=None)
        assert _cleanup.sweep_idle_terminals() == {"no_record": 1}
        assert world.deleted == []

    def test_input_delivered_after_the_quiet_row_restarts_the_clock(self, world):
        world.add("inpt0001", quiet_minutes=120)
        world.meta["inpt0001"]["last_active"] = _NOW - timedelta(minutes=10)
        assert _cleanup.sweep_idle_terminals() == {"recent": 1}

    def test_a_naive_last_active_is_read_as_utc(self, world):
        world.add("naiv0001", quiet_minutes=120)
        world.meta["naiv0001"]["last_active"] = (_NOW - timedelta(minutes=10)).replace(tzinfo=None)
        assert _cleanup.sweep_idle_terminals() == {"recent": 1}

    def test_a_deferred_teardown_is_counted_not_reported_as_closed(self, world):
        world.add("dfer0001")
        world.delete_result = False
        assert _cleanup.sweep_idle_terminals() == {"deferred": 1}

    def test_one_failing_terminal_does_not_stop_the_pass(self, world, monkeypatch):
        world.add("bad00001")
        world.add("good0001")
        real = _database.get_terminal_metadata

        def metadata(tid):
            if tid == "bad00001":
                raise RuntimeError("boom")
            return real(tid)

        monkeypatch.setattr(_database, "get_terminal_metadata", metadata)
        assert _cleanup.sweep_idle_terminals() == {"errors": 1, "closed": 1}
        assert world.deleted == [("good0001", "idle_timeout")]

    def test_a_failing_pass_never_raises(self, world, monkeypatch):
        def broken():
            raise RuntimeError("database is locked")

        monkeypatch.setattr(_cleanup, "_rows_with_status", broken)
        assert _cleanup.sweep_idle_terminals() == {"errors": 1}
