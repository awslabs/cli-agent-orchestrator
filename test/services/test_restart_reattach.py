"""Tests for re-attaching surviving terminal output pipelines after server restart (#1438)."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import logging
import os
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from test.api.test_lifespan_inbox import _patched_lifespan
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.api.main import app, lifespan
from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome, TerminalCleanupResult
from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.constants import (
    PIPE_LIVENESS_MAX_COLD_START_ATTEMPTS,
    PIPE_LIVENESS_STALL_CHECKS,
    PIPE_LIVENESS_TAIL_LINES,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import ephemeral_service, fifo_reader
from cli_agent_orchestrator.services import terminal_service as ts
from cli_agent_orchestrator.services.event_bus import bus
from cli_agent_orchestrator.services.fifo_reader import FifoManager
from cli_agent_orchestrator.services.status_monitor import StatusMonitor


def _make_pipe_backend(*, live_ids=None, viewport=""):
    live_set = set(live_ids or ())
    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    backend.get_history.return_value = viewport
    backend.cleanup_terminal_exact.side_effect = (
        lambda tid, session=None, window=None, close=True: TerminalCleanupResult(
            (
                TerminalCleanupOutcome.STILL_PRESENT
                if tid in live_set
                else TerminalCleanupOutcome.ABSENT
            ),
            "test probe",
        )
    )
    return backend


def _insert_ephemeral_row(
    name: str,
    terminal_id: str,
    *,
    state: str,
    session_name: str = "cao-sess",
) -> None:
    now = datetime.now(timezone.utc)
    with db.SessionLocal() as session:
        session.add(
            db.EphemeralAgentModel(
                name=name,
                owner_kind="terminal",
                owner_id="owner-1",
                session_name=session_name,
                state=state,
                launched_terminal_id=terminal_id,
                bound_at=now,
                provider="kiro_cli",
                effective_tools="[]",
                created_at=now,
                expires_at=now + timedelta(minutes=30),
                spec_sha256="0" * 64,
                profile_sha256="0" * 64,
                audit_path="/tmp/audit.json",
            )
        )
        session.commit()


def _open_writer(fifo_path, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
            break
        except OSError as error:
            if error.errno != errno.ENXIO:
                raise
            if time.monotonic() >= deadline:
                pytest.fail(f"no reader opened {fifo_path} within {timeout} s")
            time.sleep(0.01)
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
    return fd


class TestAttachOutputPipeline:
    """Tests for terminal_service.attach_output_pipeline()."""

    def test_replace_existing_order_is_reader_stop_pipe(self, monkeypatch, tmp_path):
        events: list[str] = []
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)

        fake_fifo = MagicMock()
        fake_fifo.create_reader.side_effect = lambda *a, **k: events.append("create_reader")
        monkeypatch.setattr(ts, "fifo_manager", fake_fifo)

        backend = MagicMock()
        backend.stop_pipe_pane.side_effect = lambda s, w: events.append(f"stop:{s}:{w}")
        backend.pipe_pane.side_effect = lambda s, w, p: events.append(f"pipe:{s}:{w}:{p}")
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        ts.attach_output_pipeline("term-1", "cao-s", "win-1", replace_existing=True)

        assert events == [
            "create_reader",
            "stop:cao-s:win-1",
            f"pipe:cao-s:win-1:{fifo_dir / 'term-1.fifo'}",
        ]
        # Verify watchdog callbacks use the same probe and stop-then-start re-arm.
        kwargs = fake_fifo.create_reader.call_args.kwargs
        kwargs["pane_probe"]()
        backend.get_history.assert_called_once_with(
            "cao-s", "win-1", tail_lines=PIPE_LIVENESS_TAIL_LINES
        )
        backend.stop_pipe_pane.reset_mock()
        backend.pipe_pane.reset_mock()
        kwargs["rearm"]()
        backend.stop_pipe_pane.assert_called_once_with("cao-s", "win-1")
        backend.pipe_pane.assert_called_once_with("cao-s", "win-1", str(fifo_dir / "term-1.fifo"))

    def test_create_path_skips_stop_pipe_pane(self, monkeypatch, tmp_path):
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)

        fake_fifo = MagicMock()
        monkeypatch.setattr(ts, "fifo_manager", fake_fifo)

        backend = MagicMock()
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        ts.attach_output_pipeline("term-2", "cao-s", "win-2", replace_existing=False)

        fake_fifo.create_reader.assert_called_once()
        backend.stop_pipe_pane.assert_not_called()
        backend.pipe_pane.assert_called_once_with("cao-s", "win-2", str(fifo_dir / "term-2.fifo"))

    def test_failure_during_pipe_pane_stops_reader_and_reraises(self, monkeypatch, tmp_path):
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)

        fake_fifo = MagicMock()
        monkeypatch.setattr(ts, "fifo_manager", fake_fifo)

        backend = MagicMock()
        backend.pipe_pane.side_effect = RuntimeError("pane gone")
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(RuntimeError, match="pane gone"):
            ts.attach_output_pipeline("term-3", "cao-s", "win-3", replace_existing=True)

        fake_fifo.create_reader.assert_called_once()
        assert fake_fifo.create_reader.call_args.kwargs["cold_start_check"] is False
        backend.stop_pipe_pane.assert_called_once_with("cao-s", "win-3")
        fake_fifo.stop_reader.assert_called_once_with("term-3")

    def test_replace_existing_disables_cold_start_check_and_create_enables_it(
        self, monkeypatch, tmp_path
    ):
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)

        fake_fifo = MagicMock()
        monkeypatch.setattr(ts, "fifo_manager", fake_fifo)
        monkeypatch.setattr(ts, "get_backend", lambda: MagicMock())

        ts.attach_output_pipeline("term-new", "cao-s", "win-1", replace_existing=False)
        assert fake_fifo.create_reader.call_args.kwargs["cold_start_check"] is True

        fake_fifo.create_reader.reset_mock()
        ts.attach_output_pipeline("term-surv", "cao-s", "win-2", replace_existing=True)
        assert fake_fifo.create_reader.call_args.kwargs["cold_start_check"] is False

    def test_redundant_attach_does_not_toggle_pipe_or_stop_existing_reader(
        self, monkeypatch, tmp_path
    ):
        """P3-1: when create_reader finds an existing reader, skip pipe_pane and stop_reader."""
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(fifo_reader, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)

        fresh_fifo = FifoManager()
        monkeypatch.setattr(ts, "fifo_manager", fresh_fifo)

        backend = MagicMock()
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        try:
            # First attach creates the reader and opens pipe-pane once.
            ts.attach_output_pipeline("term-dup", "cao-s", "win-dup", replace_existing=False)
            assert backend.pipe_pane.call_count == 1
            assert "term-dup" in fresh_fifo._readers

            # Redundant attach (even if pipe_pane would fail) must be a no-op:
            # no pipe_pane toggle, no stop_pipe_pane, and no stop_reader.
            backend.pipe_pane.reset_mock()
            backend.stop_pipe_pane.reset_mock()
            backend.pipe_pane.side_effect = RuntimeError("must not be called")

            ts.attach_output_pipeline("term-dup", "cao-s", "win-dup", replace_existing=False)
            ts.attach_output_pipeline("term-dup", "cao-s", "win-dup", replace_existing=True)

            backend.pipe_pane.assert_not_called()
            backend.stop_pipe_pane.assert_not_called()
            assert "term-dup" in fresh_fifo._readers
        finally:
            fresh_fifo.stop_reader("term-dup")
            fresh_fifo.stop_watchdog()

    def test_failure_during_pipe_pane_preserves_error_if_stop_reader_raises(
        self, monkeypatch, tmp_path
    ):
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)

        fake_fifo = MagicMock()
        fake_fifo.create_reader.return_value = True
        fake_fifo.stop_reader.side_effect = OSError("cleanup failed")
        monkeypatch.setattr(ts, "fifo_manager", fake_fifo)

        backend = MagicMock()
        backend.pipe_pane.side_effect = RuntimeError("original attach error")
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(RuntimeError, match="original attach error"):
            ts.attach_output_pipeline("term-err", "cao-s", "win-err")


class TestReattachSurvivingTerminals:
    """Tests for terminal_service.reattach_surviving_terminals()."""

    @pytest.fixture(autouse=True)
    def isolated_reattach(self, isolated_memory_db, monkeypatch, tmp_path):
        monkeypatch.setattr(ts, "TERMINAL_LOG_DIR", tmp_path / "logs")
        monkeypatch.setattr(ts, "FIFO_DIR", tmp_path / "fifos")
        (tmp_path / "fifos").mkdir()

    def test_skips_event_inbox_backend(self, monkeypatch):
        db.create_terminal("term-live", "cao-s", "win-live", "kiro_cli")
        backend = MagicMock()
        backend.supports_event_inbox.return_value = True
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        attach = MagicMock()
        monkeypatch.setattr(ts, "attach_output_pipeline", attach)

        assert ts.reattach_surviving_terminals() == 0
        attach.assert_not_called()
        backend.cleanup_terminal_exact.assert_not_called()

    def test_skips_error_kept_ephemeral_residue_and_dead_but_reattaches_live(self, monkeypatch):
        # 1. Live surviving non-ephemeral terminal -> RE-ATTACH
        db.create_terminal("term-live", "cao-s", "win-live", "kiro_cli")
        # 2. Live ephemeral helper (state == "launched") -> RE-ATTACH
        db.create_terminal("term-eph-live", "cao-s", "win-eph-live", "kiro_cli")
        _insert_ephemeral_row("ACDC-live-1111", "term-eph-live", state="launched")
        # 3. Ephemeral residue (state == "gc") -> SKIP
        db.create_terminal("term-eph-gc", "cao-s", "win-eph-gc", "kiro_cli")
        _insert_ephemeral_row("Queen-gc-2222", "term-eph-gc", state="gc")
        # 4. ERROR row (deferred_init_failure) -> SKIP
        db.create_terminal("term-err-fail", "cao-s", "win-err-fail", "kiro_cli")
        db.update_terminal_deferred_init_failure(
            "term-err-fail", {"kind": "interrupted_init", "message": "failed"}
        )
        # 5. Deferred-init external owner still pending retry -> SKIP
        db.create_terminal(
            "term-err-ext",
            "cao-s",
            "win-err-ext",
            "kiro_cli",
            deferred_init_external_owner=True,
        )
        # 6. Runtime already reclaimed -> SKIP
        db.create_terminal("term-err-reclaimed", "cao-s", "win-err-reclaimed", "kiro_cli")
        db.update_terminal_deferred_init_runtime_reclaimed("term-err-reclaimed", True)
        # 7. Failure fallback sidecar on disk -> SKIP
        db.create_terminal("term-err-sidecar", "cao-s", "win-err-sidecar", "kiro_cli")
        assert ts._publish_deferred_failure_fallback(
            "term-err-sidecar", {"kind": "interrupted_init", "message": "sidecar"}
        )
        # 8. Kept child -> SKIP
        db.create_terminal("term-kept", "cao-s", "win-kept", "kiro_cli", caller_id="term-live")
        db.mark_terminal_kept(
            "term-kept",
            "cao-s",
            kept_until=datetime.now(timezone.utc) + timedelta(minutes=15),
            reason="handoff",
        )
        # 9. Dead pane (not STILL_PRESENT in backend) -> SKIP
        db.create_terminal("term-dead", "cao-s", "win-dead", "kiro_cli")

        # Mark all of them as "present" in backend EXCEPT term-dead, so only our
        # policy filters decide which ones are skipped vs attached.
        live_ids = {
            "term-live",
            "term-eph-live",
            "term-eph-gc",
            "term-err-fail",
            "term-err-ext",
            "term-err-reclaimed",
            "term-err-sidecar",
            "term-kept",
        }
        backend = _make_pipe_backend(live_ids=live_ids)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        attached: list[tuple[str, str, str, bool]] = []
        monkeypatch.setattr(
            ts,
            "attach_output_pipeline",
            lambda tid, sess, win, replace_existing=False: attached.append(
                (tid, sess, win, replace_existing)
            ),
        )
        seeded: list[str] = []
        fake_sm = MagicMock()
        fake_sm.seed_from_viewport.side_effect = lambda tid, sess, win: seeded.append(tid)
        monkeypatch.setattr(ts, "status_monitor", fake_sm)

        count = ts.reattach_surviving_terminals()

        assert count == 2
        assert attached == [
            ("term-live", "cao-s", "win-live", True),
            ("term-eph-live", "cao-s", "win-eph-live", True),
        ]
        assert seeded == ["term-live", "term-eph-live"]
        backend.cleanup_terminal_exact.assert_any_call(
            "term-dead", "cao-s", "win-dead", close=False
        )

    def test_reattach_failure_is_isolated_and_logged(self, monkeypatch, caplog):
        db.create_terminal("term-bad", "cao-s", "win-bad", "kiro_cli")
        db.create_terminal("term-good", "cao-s", "win-good", "kiro_cli")

        backend = _make_pipe_backend(live_ids={"term-bad", "term-good"})
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        attached: list[str] = []

        def fake_attach(tid, sess, win, replace_existing=False):
            if tid == "term-bad":
                raise RuntimeError("pipe-pane boom")
            attached.append(tid)

        monkeypatch.setattr(ts, "attach_output_pipeline", fake_attach)
        fake_sm = MagicMock()
        monkeypatch.setattr(ts, "status_monitor", fake_sm)

        with caplog.at_level(logging.WARNING, logger=ts.__name__):
            count = ts.reattach_surviving_terminals()

        assert count == 1
        assert attached == ["term-good"]
        fake_sm.seed_from_viewport.assert_called_once_with("term-good", "cao-s", "win-good")
        assert "term-bad" in caplog.text
        assert "pipe-pane boom" in caplog.text

    def test_list_terminals_error_does_not_raise(self, monkeypatch, caplog):
        backend = _make_pipe_backend()
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        monkeypatch.setattr(
            ts, "list_all_terminals", MagicMock(side_effect=RuntimeError("db locked"))
        )

        with caplog.at_level(logging.WARNING, logger=ts.__name__):
            assert ts.reattach_surviving_terminals() == 0
        assert "db locked" in caplog.text

    def test_backend_unavailable_skips_reattach(self, monkeypatch, caplog):
        monkeypatch.setattr(ts, "get_backend", MagicMock(side_effect=RuntimeError("no backend")))

        with caplog.at_level(logging.WARNING, logger=ts.__name__):
            assert ts.reattach_surviving_terminals() == 0
        assert "backend unavailable" in caplog.text

    def test_skips_rows_missing_identity_or_tmux_coords(self, monkeypatch):
        backend = _make_pipe_backend(live_ids={"term-ok"})
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        monkeypatch.setattr(
            ts,
            "list_all_terminals",
            lambda: [
                {"id": "", "tmux_session": "s", "tmux_window": "w"},
                {"id": "term-no-sess", "tmux_session": "", "tmux_window": "w"},
                {"id": "term-no-win", "tmux_session": "s", "tmux_window": ""},
            ],
        )

        assert ts.reattach_surviving_terminals() == 0
        backend.cleanup_terminal_exact.assert_not_called()


class TestViewportSeeding:
    """Tests for StatusMonitor.seed_from_viewport() and subsequent output transitions."""

    def test_open_dialog_seeds_waiting_user_answer_via_screen_detector_and_later_output_moves_status(
        self, monkeypatch
    ):
        sm = StatusMonitor()
        backend = _make_pipe_backend(
            viewport=(
                "────────────────────────\n"
                " shell requires approval\n"
                " ❯ Yes, single permission\n"
                "────────────────────────\n"
                " esc to close"
            )
        )
        provider = MagicMock()
        provider.supports_screen_detection = True
        provider.get_status_from_screen.return_value = TerminalStatus.WAITING_USER_ANSWER

        with (
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
        ):
            mock_pm.get_provider.return_value = provider
            seeded = sm.seed_from_viewport("t1", "cao-s", "win-1")

        assert seeded == TerminalStatus.WAITING_USER_ANSWER
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        backend.get_history.assert_called_once_with(
            "cao-s", "win-1", strip_escapes=True, visible_only=True
        )
        provider.get_status_from_screen.assert_called_once()
        provider.get_status.assert_not_called()

        # Later output after user answers moves status normally.
        provider.get_status_from_screen.return_value = TerminalStatus.PROCESSING
        provider.get_status.return_value = TerminalStatus.PROCESSING
        sm.notify_input_sent("t1")
        with patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm:
            mock_pm.get_provider.return_value = provider
            sm._process_chunk("t1", "working...\n")
            with patch(
                "cli_agent_orchestrator.backends.registry.get_backend", return_value=backend
            ):
                assert sm.get_status("t1") == TerminalStatus.PROCESSING

            provider.get_status_from_screen.return_value = TerminalStatus.COMPLETED
            provider.get_status.return_value = TerminalStatus.COMPLETED
            sm._process_chunk("t1", "done\n")
            sm._apply_detection("t1", TerminalStatus.COMPLETED)
            with patch(
                "cli_agent_orchestrator.backends.registry.get_backend", return_value=backend
            ):
                assert sm.get_status("t1") == TerminalStatus.COMPLETED

    def test_open_kiro_dialog_seeds_waiting_user_answer_for_raw_stream_provider(self):
        from cli_agent_orchestrator.models.kiro_engine import KiroEngine
        from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider

        sm = StatusMonitor()
        kiro = KiroCliProvider("t-kiro", "cao-s", "win-kiro", "developer", engine=KiroEngine.V2)
        viewport = (
            "↓ Shell make test SUITE=unit\n"
            "    ╰ working_dir=/work/repo\n\n"
            "────────────────────────────────────────\n"
            " shell requires approval\n"
            " ❯ Yes, single permission\n"
            "   Trust, always allow in this session\n"
            "   No (Tab to edit)\n"
            "────────────────────────────────────────\n"
            " esc to close · ↑↓ to navigate · ↵ to select · Tab to edit\n"
        )
        backend = _make_pipe_backend(viewport=viewport)

        with (
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
        ):
            mock_pm.get_provider.return_value = kiro
            seeded = sm.seed_from_viewport("t-kiro", "cao-s", "win-kiro")

        assert seeded == TerminalStatus.WAITING_USER_ANSWER
        assert sm.get_status("t-kiro") == TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.parametrize(
        "verdict",
        [
            TerminalStatus.IDLE,
            TerminalStatus.COMPLETED,
            TerminalStatus.PROCESSING,
            TerminalStatus.UNKNOWN,
            TerminalStatus.ERROR,
        ],
    )
    def test_non_waiting_verdict_leaves_status_unknown(self, verdict):
        sm = StatusMonitor()
        backend = _make_pipe_backend(viewport="> ready")
        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.probe_stale_processing_capture = None
        provider.get_status.return_value = verdict

        with (
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
        ):
            mock_pm.get_provider.return_value = provider
            seeded = sm.seed_from_viewport("t2", "cao-s", "win-2")
            assert seeded is None
            assert sm.get_status("t2") == TerminalStatus.UNKNOWN

    def test_viewport_read_failure_seeds_nothing(self):
        sm = StatusMonitor()
        backend = _make_pipe_backend()
        backend.get_history.side_effect = RuntimeError("tmux capture-pane failed")
        provider = MagicMock()

        with (
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
        ):
            mock_pm.get_provider.return_value = provider
            assert sm.seed_from_viewport("t3", "cao-s", "win-3") is None
            assert sm.get_status("t3") == TerminalStatus.UNKNOWN

    def test_concurrent_stream_output_is_not_overwritten_by_stale_viewport_seed(self):
        sm = StatusMonitor()
        backend = _make_pipe_backend(viewport="approval dialog")
        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.probe_stale_processing_capture = None

        def get_history_while_stream_advances(*args, **kwargs):
            # Simulate a live FIFO chunk arriving while capture-pane is in flight.
            provider.get_status.return_value = TerminalStatus.COMPLETED
            sm._process_chunk("t4", "> done\n")
            sm._apply_detection("t4", TerminalStatus.COMPLETED)
            provider.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
            return "approval dialog"

        backend.get_history.side_effect = get_history_while_stream_advances

        with (
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
        ):
            mock_pm.get_provider.return_value = provider
            assert sm.seed_from_viewport("t4", "cao-s", "win-4") is None
            assert sm.get_status("t4") == TerminalStatus.COMPLETED

    def test_seed_from_viewport_skips_when_status_already_known(self):
        sm = StatusMonitor()
        sm._last_status["t-known"] = TerminalStatus.IDLE
        with patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm:
            assert sm.seed_from_viewport("t-known", "cao-s", "win") is None
            mock_pm.get_provider.assert_not_called()

    def test_seed_from_viewport_handles_missing_or_failing_provider_and_empty_viewport(self):
        sm = StatusMonitor()
        backend = _make_pipe_backend(viewport="")

        with patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm:
            mock_pm.get_provider.side_effect = RuntimeError("no provider")
            assert sm.seed_from_viewport("t-p1", "cao-s", "win") is None

            mock_pm.get_provider.side_effect = None
            mock_pm.get_provider.return_value = None
            assert sm.seed_from_viewport("t-p2", "cao-s", "win") is None

            provider = MagicMock()
            mock_pm.get_provider.return_value = provider
            with patch(
                "cli_agent_orchestrator.backends.registry.get_backend", return_value=backend
            ):
                assert sm.seed_from_viewport("t-empty", "cao-s", "win") is None
                provider.get_status.assert_not_called()

    def test_seed_from_viewport_uses_probe_and_handles_detection_error(self):
        sm = StatusMonitor()
        backend = _make_pipe_backend(viewport="approval prompt")

        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.probe_stale_processing_capture = MagicMock(
            return_value=TerminalStatus.WAITING_USER_ANSWER
        )
        with (
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
        ):
            mock_pm.get_provider.return_value = provider
            assert (
                sm.seed_from_viewport("t-probe", "cao-s", "win")
                == TerminalStatus.WAITING_USER_ANSWER
            )
            provider.probe_stale_processing_capture.assert_called_once_with("approval prompt")
            provider.get_status.assert_not_called()

        provider_err = MagicMock()
        provider_err.supports_screen_detection = False
        provider_err.probe_stale_processing_capture = None
        provider_err.get_status.side_effect = ValueError("parse boom")
        with (
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
        ):
            mock_pm.get_provider.return_value = provider_err
            assert sm.seed_from_viewport("t-det-err", "cao-s", "win") is None
            assert sm.get_status("t-det-err") == TerminalStatus.UNKNOWN


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs require a POSIX platform")
class TestRestartPipelineReproduction:
    """Reproduce stale UNKNOWN after restart and verify live FIFO re-attach restores updates."""

    @pytest.mark.asyncio
    async def test_surviving_terminal_stays_unknown_until_reattached_then_updates_via_fifo(
        self, isolated_memory_db, monkeypatch, tmp_path
    ):
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(fifo_reader, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(ts, "TERMINAL_LOG_DIR", tmp_path / "logs")

        db.create_terminal("term-e2e", "cao-s", "win-e2e", "mock_cli")
        backend = _make_pipe_backend(live_ids={"term-e2e"}, viewport="> idle\n")

        # Fresh post-restart managers (simulating a brand new cao-server process).
        fresh_fifo = FifoManager()
        fresh_sm = StatusMonitor()
        monkeypatch.setattr(ts, "fifo_manager", fresh_fifo)
        monkeypatch.setattr(ts, "status_monitor", fresh_sm)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.probe_stale_processing_capture = None
        provider.get_status.side_effect = lambda buf: (
            TerminalStatus.COMPLETED if "DONE_MARKER" in buf else TerminalStatus.IDLE
        )

        loop = asyncio.get_running_loop()
        bus.set_loop(loop)
        sm_task = asyncio.create_task(fresh_sm.run())
        await asyncio.sleep(0)

        writer_fd = None
        try:
            with (
                patch(
                    "cli_agent_orchestrator.backends.registry.get_backend",
                    return_value=backend,
                ),
                patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
            ):
                mock_pm.get_provider.return_value = provider

                # Before re-attach: StatusMonitor has no reader and stays UNKNOWN.
                assert fresh_sm.get_status("term-e2e") == TerminalStatus.UNKNOWN
                assert not (fifo_dir / "term-e2e.fifo").exists()

                # Re-attach surviving terminals (as cao-server startup now does).
                count = await asyncio.to_thread(ts.reattach_surviving_terminals)
                assert count == 1
                assert (fifo_dir / "term-e2e.fifo").exists()
                backend.stop_pipe_pane.assert_called_once_with("cao-s", "win-e2e")
                backend.pipe_pane.assert_called_once_with(
                    "cao-s", "win-e2e", str(fifo_dir / "term-e2e.fifo")
                )

                # Write completion output through the FIFO as pipe-pane's fifo_writer does.
                writer_fd = _open_writer(fifo_dir / "term-e2e.fifo")
                os.write(writer_fd, b"working output\nDONE_MARKER\n")

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if fresh_sm.get_status("term-e2e") == TerminalStatus.COMPLETED:
                        break
                    await asyncio.sleep(0.05)

                assert fresh_sm.get_status("term-e2e") == TerminalStatus.COMPLETED
                assert "DONE_MARKER" in ts.get_output("term-e2e")
        finally:
            if writer_fd is not None:
                os.close(writer_fd)
            fresh_fifo.stop_reader("term-e2e")
            sm_task.cancel()
            try:
                await sm_task
            except asyncio.CancelledError:
                pass
            bus.set_loop(None)


class TestLifespanReattachWiring:
    """Startup order and resilience in api/main.py lifespan."""

    @pytest.mark.asyncio
    async def test_reattach_runs_after_sweeps_and_before_yield(self) -> None:
        tasks: list = []
        order: list[str] = []

        async def rec_ext():
            order.append("deferred_ext")
            return True

        async def rec_init():
            order.append("initial_delivery")
            return True

        def fake_sweep(startup):
            order.append(f"ephemeral:{startup}")
            return {}

        def fake_recover_waits(_registry):
            order.append("waits")

        def fake_reattach():
            order.append("reattach")
            return 0

        with (
            _patched_lifespan(MagicMock(), tasks),
            patch.object(
                main.terminal_service,
                "recover_interrupted_deferred_init_external_owners",
                side_effect=rec_ext,
            ),
            patch.object(
                main.terminal_service,
                "recover_interrupted_initial_deliveries",
                side_effect=rec_init,
            ),
            patch.object(
                main.delegation_callback_service,
                "recover_waits_after_restart",
                side_effect=fake_recover_waits,
            ),
            patch.object(ephemeral_service, "sweep", side_effect=fake_sweep),
            patch.object(
                main.terminal_service,
                "reattach_surviving_terminals",
                side_effect=fake_reattach,
            ),
        ):
            async with lifespan(app):
                order.append("serving")

        assert order == [
            "deferred_ext",
            "initial_delivery",
            "waits",
            "ephemeral:True",
            "reattach",
            "serving",
        ]

    @pytest.mark.asyncio
    async def test_damaged_first_task_records_are_repaired_before_the_sweeps(self) -> None:
        order: list[str] = []

        def step(name):
            async def run():
                order.append(name)
                return True

            return patch.object(main.terminal_service, name, side_effect=run)

        names = [
            "repair_damaged_initial_deliveries",
            "recover_interrupted_deferred_init_external_owners",
            "recover_interrupted_initial_deliveries",
        ]
        with (
            _patched_lifespan(MagicMock(), []),
            step(names[0]),
            step(names[1]),
            step(names[2]),
            patch.object(ephemeral_service, "sweep", return_value={}),
            patch.object(main.terminal_service, "reattach_surviving_terminals", return_value=0),
        ):
            async with lifespan(app):
                pass
        assert order == names

    @pytest.mark.asyncio
    async def test_failing_reattach_does_not_block_startup(self, caplog) -> None:
        tasks: list = []
        served = False
        with (
            _patched_lifespan(MagicMock(), tasks),
            patch.object(ephemeral_service, "sweep", return_value={}),
            patch.object(
                main.terminal_service,
                "reattach_surviving_terminals",
                side_effect=RuntimeError("reattach boom"),
            ),
            caplog.at_level(logging.WARNING, logger=main.__name__),
        ):
            async with lifespan(app):
                served = True

        assert served
        assert "surviving terminal re-attach failed" in caplog.text


class TestIdleSurvivorWatchdog:
    """P2-1: re-attached idle survivors must not trigger cold-start 5x replay or watchdog drop."""

    def test_idle_survivor_no_cold_start_replay_stays_watched_and_catches_real_stall(
        self, monkeypatch, tmp_path, caplog
    ):
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(fifo_reader, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(fifo_reader, "PIPE_LIVENESS_COLD_START_GRACE_S", 0.0)

        fresh_fifo = FifoManager()
        monkeypatch.setattr(ts, "fifo_manager", fresh_fifo)
        # Prevent background watchdog thread from racing with deterministic ticks.
        monkeypatch.setattr(fresh_fifo, "_ensure_watchdog", lambda: None)

        pane_content = "> ready at prompt\n"
        backend = _make_pipe_backend(live_ids={"term-idle"})
        backend.get_history.side_effect = lambda *a, **k: pane_content
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        published: list[dict] = []
        monkeypatch.setattr(
            fifo_reader.bus,
            "publish",
            lambda topic, payload: (
                published.append(payload) if topic.endswith(".output") else None
            ),
        )

        try:
            with caplog.at_level(logging.WARNING, logger=fifo_reader.__name__):
                ts.attach_output_pipeline("term-idle", "cao-s", "win-idle", replace_existing=True)

                # Reset mocks after the initial replace_existing stop+pipe setup.
                backend.stop_pipe_pane.reset_mock()
                backend.pipe_pane.reset_mock()

                # Run more ticks than PIPE_LIVENESS_MAX_COLD_START_ATTEMPTS while pane is idle.
                for _ in range(PIPE_LIVENESS_MAX_COLD_START_ATTEMPTS + 3):
                    fresh_fifo._check_pipe_liveness("term-idle")

                assert published == []
                backend.stop_pipe_pane.assert_not_called()
                backend.pipe_pane.assert_not_called()
                assert [r for r in caplog.records if r.name == fifo_reader.__name__] == []
                assert "term-idle" in fresh_fifo._pane_probe

                # Now simulate a real stall: pane changes while FIFO delivers nothing.
                pane_content = "> working on new task\n"
                for _ in range(PIPE_LIVENESS_STALL_CHECKS):
                    fresh_fifo._check_pipe_liveness("term-idle")

                backend.stop_pipe_pane.assert_called_once_with("cao-s", "win-idle")
                backend.pipe_pane.assert_called_once_with(
                    "cao-s", "win-idle", str(fifo_dir / "term-idle.fifo")
                )
                assert published == [{"data": "> working on new task\r\n"}]
                assert "term-idle" in fresh_fifo._pane_probe
        finally:
            fresh_fifo.stop_reader("term-idle")

    def test_reattached_survivor_printing_new_line_does_not_rearm_or_replay(
        self, monkeypatch, tmp_path, caplog
    ):
        """Issue #1997: pre-restart pane lines must not make a working survivor look stalled."""
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(fifo_reader, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(fifo_reader, "PIPE_LIVENESS_COLD_START_GRACE_S", 0.0)

        fresh_fifo = FifoManager()
        monkeypatch.setattr(ts, "fifo_manager", fresh_fifo)
        monkeypatch.setattr(fresh_fifo, "_ensure_watchdog", lambda: None)

        sm = StatusMonitor()
        monkeypatch.setattr(ts, "status_monitor", sm)

        pane_content = "sh-4.2$ echo SURVIVOR_PRE_RESTART\nSURVIVOR_PRE_RESTART\nsh-4.2$\n"
        backend = _make_pipe_backend(live_ids={"term-surv"})
        # The watchdog's tail probe also returns scrollback above the viewport.
        scrollback = "old-1\nold-2\n"
        backend.get_history.side_effect = lambda *a, **k: (
            scrollback + pane_content if k.get("tail_lines") else pane_content
        )
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        published: list[dict] = []
        monkeypatch.setattr(
            fifo_reader.bus,
            "publish",
            lambda topic, payload: (
                published.append(payload) if topic.endswith(".output") else None
            ),
        )

        try:
            with caplog.at_level(logging.WARNING, logger=fifo_reader.__name__):
                ts.attach_output_pipeline("term-surv", "cao-s", "win-surv", replace_existing=True)
                sm.seed_from_viewport("term-surv", "cao-s", "win-surv")
                assert ts._prime_status_from_pane("term-surv", "cao-s", "win-surv") is True
                assert len(published) == 1 and published[0].get("replay") is True
                with patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as pm:
                    pm.get_provider.return_value = None
                    sm._process_chunk("term-surv", published.pop()["data"])
                backend.stop_pipe_pane.reset_mock()
                backend.pipe_pane.reset_mock()

                # Initial baseline observation while still idle.
                fresh_fifo._check_pipe_liveness("term-surv")

                # New output arrives through the new pipe (without pre-restart lines
                # and without the pre-restart prompt prefix).
                pane_content = (
                    "sh-4.2$ echo SURVIVOR_PRE_RESTART\n"
                    "SURVIVOR_PRE_RESTART\n"
                    "sh-4.2$ echo AFTER_RESTART_LINE\n"
                    "AFTER_RESTART_LINE\n"
                    "sh-4.2$\n"
                )
                with patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as pm:
                    pm.get_provider.return_value = None
                    sm._process_chunk(
                        "term-surv", "echo AFTER_RESTART_LINE\r\nAFTER_RESTART_LINE\r\nsh-4.2$ "
                    )
                with fresh_fifo._lock:
                    fresh_fifo._last_data_at["term-surv"] = time.monotonic()

                for _ in range(5):
                    fresh_fifo._check_pipe_liveness("term-surv")

                assert published == []
                backend.stop_pipe_pane.assert_not_called()
                backend.pipe_pane.assert_not_called()
                assert [r for r in caplog.records if r.name == fifo_reader.__name__] == []

                # A real stall after the survivor resumed still triggers re-arm.
                pane_content += "STALLED_LINE\nsh-4.2$\n"
                for _ in range(PIPE_LIVENESS_STALL_CHECKS):
                    fresh_fifo._check_pipe_liveness("term-surv")

                backend.stop_pipe_pane.assert_called_once_with("cao-s", "win-surv")
                backend.pipe_pane.assert_called_once_with(
                    "cao-s", "win-surv", str(fifo_dir / "term-surv.fifo")
                )
                assert len(published) == 1
                assert "STALLED_LINE" in published[0]["data"]
        finally:
            fresh_fifo.stop_reader("term-surv")


@pytest.mark.integration
class TestRealTmuxReattach:
    """Real tmux + FIFO tests for P2-1 (idle survivor) and P3-1 (duplicate attach)."""

    def test_real_tmux_idle_survivor_and_duplicate_attach_non_toggle(
        self, monkeypatch, tmp_path, caplog
    ):
        if not shutil.which("tmux"):
            pytest.skip("tmux not installed")

        import libtmux

        from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend
        from cli_agent_orchestrator.clients.tmux import TmuxClient

        socket_name = f"cao-test-reattach-{uuid.uuid4().hex[:12]}"
        subprocess.run(["tmux", "-L", socket_name, "kill-server"], capture_output=True)

        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(fifo_reader, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(fifo_reader, "PIPE_LIVENESS_COLD_START_GRACE_S", 0.0)

        client = TmuxClient()
        client.server = libtmux.Server(socket_name=socket_name)
        backend = TmuxBackend(client=client)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        fresh_fifo = FifoManager()
        monkeypatch.setattr(ts, "fifo_manager", fresh_fifo)
        monkeypatch.setattr(fresh_fifo, "_ensure_watchdog", lambda: None)

        published: list[str] = []
        monkeypatch.setattr(
            fifo_reader.bus,
            "publish",
            lambda topic, payload: published.append(payload.get("data", "")),
        )

        tid = "term-real-reattach"
        sess = "cao-reattach-test"
        try:
            win = client.create_session(sess, "win1", tid, str(tmp_path))
            # Produce pre-restart content in the pane and wait for it to settle idle.
            subprocess.run(
                [
                    "tmux",
                    "-L",
                    socket_name,
                    "send-keys",
                    "-t",
                    f"{sess}:{win}",
                    "echo SURVIVOR_PRE_RESTART",
                    "Enter",
                ],
                check=True,
            )
            # Wait for the echo's output line and the prompt after it. The typed command holds
            # the same text, and a slow shell shows it before its first prompt is drawn.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                lines = backend.get_history(sess, win).splitlines()
                done = [i for i, line in enumerate(lines) if line.strip() == "SURVIVOR_PRE_RESTART"]
                if done and any(line.strip() for line in lines[done[-1] + 1 :]):
                    break
                time.sleep(0.05)
            else:
                pytest.fail("Survivor did not show its pre-restart output and return to a prompt")
            time.sleep(0.2)

            # Re-attach survivor pipeline (as cao-server startup does).
            with caplog.at_level(logging.WARNING, logger=fifo_reader.__name__):
                ts.attach_output_pipeline(tid, sess, win, replace_existing=True)

                def _pane_pipe_flag() -> str:
                    res = subprocess.run(
                        [
                            "tmux",
                            "-L",
                            socket_name,
                            "display-message",
                            "-t",
                            f"{sess}:{win}",
                            "-p",
                            "#{pane_pipe}",
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    return res.stdout.strip()

                assert _pane_pipe_flag() == "1"

                # P3-1: redundant attach must NOT toggle #{pane_pipe} off to "0".
                ts.attach_output_pipeline(tid, sess, win, replace_existing=False)
                assert _pane_pipe_flag() == "1"

                # P2-1: idle survivor must NOT trigger cold-start replays or drop from watchdog.
                published.clear()
                for _ in range(PIPE_LIVENESS_MAX_COLD_START_ATTEMPTS + 2):
                    fresh_fifo._check_pipe_liveness(tid)

                assert published == []
                assert caplog.records == []
                assert tid in fresh_fifo._pane_probe

            # Real post-reattach output still flows through the real tmux pipe + FIFO.
            subprocess.run(
                [
                    "tmux",
                    "-L",
                    socket_name,
                    "send-keys",
                    "-t",
                    f"{sess}:{win}",
                    "echo POST_REATTACH_LIVE",
                    "Enter",
                ],
                check=True,
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if "POST_REATTACH_LIVE" in "".join(published):
                    break
                time.sleep(0.05)
            assert "POST_REATTACH_LIVE" in "".join(published)
        finally:
            fresh_fifo.stop_reader(tid)
            subprocess.run(["tmux", "-L", socket_name, "kill-server"], capture_output=True)


def _identity_backend(*outcomes, viewport="idle prompt ❯"):
    """A pipe-pane backend whose identity checks return ``outcomes`` in order."""
    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_history.return_value = viewport
    backend.cleanup_terminal_exact.side_effect = [
        TerminalCleanupResult(outcome, f"probe {outcome.value}") for outcome in outcomes
    ]
    return backend


class TestPrimeStatusFromPane:
    """Tests for terminal_service._prime_status_from_pane() (#663)."""

    def test_replays_visible_viewport_with_crlf(self, monkeypatch):
        backend = MagicMock()
        backend.get_history.return_value = "line one\nline two ❯"
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        published: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            bus, "publish", lambda topic, payload: published.append((topic, payload))
        )

        assert ts._prime_status_from_pane("term-1", "cao-s", "win-1") is True

        backend.get_history.assert_called_once_with("cao-s", "win-1", visible_only=True)
        assert published == [
            ("terminal.term-1.output", {"data": "line one\r\nline two ❯", "replay": True})
        ]

    @pytest.mark.parametrize("viewport", ["", "   \n  ", None])
    def test_empty_viewport_publishes_nothing(self, monkeypatch, viewport):
        backend = MagicMock()
        backend.get_history.return_value = viewport
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        publish = MagicMock()
        monkeypatch.setattr(bus, "publish", publish)

        assert ts._prime_status_from_pane("term-1", "cao-s", "win-1") is False
        publish.assert_not_called()

    def test_viewport_read_failure_publishes_nothing(self, monkeypatch):
        backend = MagicMock()
        backend.get_history.side_effect = ValueError("window gone")
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        publish = MagicMock()
        monkeypatch.setattr(bus, "publish", publish)

        assert ts._prime_status_from_pane("term-1", "cao-s", "win-1") is False
        publish.assert_not_called()

    def test_replayed_idle_prompt_moves_unknown_survivor_to_idle(self, monkeypatch):
        """The prime's own publish reaches the real detector: an idle survivor leaves UNKNOWN.

        Runs ``_prime_status_from_pane`` against a fake viewport and hands each
        payload it publishes to a real StatusMonitor exactly as
        ``StatusMonitor.run`` does (topic -> terminal id, payload -> ``_handle_output``).
        """
        from cli_agent_orchestrator.utils.event import terminal_id_from_topic

        backend = MagicMock()
        backend.get_history.return_value = "agent ready\n❯ "
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        published: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            bus, "publish", lambda topic, payload: published.append((topic, payload))
        )
        monitor = StatusMonitor()
        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.get_status.side_effect = lambda buf: (
            TerminalStatus.IDLE if "❯" in buf else TerminalStatus.UNKNOWN
        )
        with (
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as fake_pm,
            patch(
                "cli_agent_orchestrator.services.status_monitor.get_server_settings",
                return_value={"state_buffer_max": 8192},
            ),
        ):
            fake_pm.get_provider.return_value = provider
            assert monitor.get_status("term-1") == TerminalStatus.UNKNOWN
            assert ts._prime_status_from_pane("term-1", "cao-s", "win-1") is True
            assert len(published) == 1
            topic, payload = published[0]
            assert topic == "terminal.term-1.output"
            monitor._handle_output(terminal_id_from_topic(topic), payload)
            assert monitor.get_status("term-1") == TerminalStatus.IDLE


class TestStartupPassPrimes:
    def test_startup_pass_primes_each_reattached_terminal(
        self, isolated_memory_db, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(ts, "FIFO_DIR", tmp_path)
        db.create_terminal("term-live", "cao-s", "win-live", "kiro_cli")
        db.create_terminal("term-dead", "cao-s", "win-dead", "kiro_cli")
        backend = _make_pipe_backend(live_ids={"term-live"})
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        monkeypatch.setattr(ts, "attach_output_pipeline", MagicMock())
        monkeypatch.setattr(ts, "status_monitor", MagicMock())
        primed: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            ts, "_prime_status_from_pane", lambda tid, s, w: primed.append((tid, s, w)) or True
        )

        assert ts.reattach_surviving_terminals() == 1
        assert primed == [("term-live", "cao-s", "win-live")]


class TestOnDemandReattach:
    """Tests for terminal_service.reattach_terminal() (#663)."""

    @pytest.fixture(autouse=True)
    def isolated(self, isolated_memory_db, monkeypatch, tmp_path):
        monkeypatch.setattr(ts, "FIFO_DIR", tmp_path / "fifos")
        (tmp_path / "fifos").mkdir()
        self.events: list = []
        events = self.events
        fake_fifo = MagicMock()
        fake_fifo.stop_reader.side_effect = lambda tid: events.append(("stop_reader", tid)) or True
        monkeypatch.setattr(ts, "fifo_manager", fake_fifo)
        self.fifo = fake_fifo
        fake_sm = MagicMock()
        fake_sm.reset_buffer.side_effect = lambda tid, **kw: events.append(
            ("reset_buffer", tid, kw)
        )
        fake_sm.started_on_last_input.return_value = True
        fake_sm.seed_from_viewport.side_effect = lambda *a: events.append(("seed",) + a)
        monkeypatch.setattr(ts, "status_monitor", fake_sm)
        monkeypatch.setattr(
            ts,
            "attach_output_pipeline",
            lambda tid, s, w, replace_existing=False: events.append(
                ("attach", tid, s, w, replace_existing)
            ),
        )
        monkeypatch.setattr(
            ts,
            "_prime_status_from_pane",
            lambda tid, s, w: events.append(("prime", tid, s, w)) or True,
        )
        db.create_terminal("term-1", "cao-s", "win-1", "omp")

    def test_stamped_live_window_is_replaced_and_primed(self, monkeypatch):
        backend = _identity_backend(TerminalCleanupOutcome.STILL_PRESENT)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        result = ts.reattach_terminal("term-1")

        assert result == {
            "terminal_id": "term-1",
            "session_name": "cao-s",
            "window_name": "win-1",
            "adopted": False,
            "primed": True,
        }
        assert self.events == [
            ("stop_reader", "term-1"),
            ("reset_buffer", "term-1", {"keep_turn_tracking": True}),
            ("attach", "term-1", "cao-s", "win-1", True),
            ("seed", "term-1", "cao-s", "win-1"),
            ("prime", "term-1", "cao-s", "win-1"),
        ]
        backend.cleanup_terminal_exact.assert_called_once_with(
            "term-1", "cao-s", "win-1", close=False
        )
        backend.adopt_terminal_window.assert_not_called()

    def test_unstamped_window_is_refused_without_adopt(self, monkeypatch):
        backend = _identity_backend(TerminalCleanupOutcome.UNKNOWN)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ts.TerminalReattachError, match="adopt=true"):
            ts.reattach_terminal("term-1")

        backend.adopt_terminal_window.assert_not_called()
        assert self.events == []

    def test_unstamped_window_is_adopted_then_reattached(self, monkeypatch):
        backend = _identity_backend(
            TerminalCleanupOutcome.UNKNOWN, TerminalCleanupOutcome.STILL_PRESENT
        )
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        result = ts.reattach_terminal("term-1", adopt=True)

        assert result["adopted"] is True
        backend.adopt_terminal_window.assert_called_once_with("term-1", "cao-s", "win-1")
        assert ("attach", "term-1", "cao-s", "win-1", True) in self.events

    def test_adopt_refused_by_backend_is_a_reattach_error(self, monkeypatch):
        backend = _identity_backend(TerminalCleanupOutcome.UNKNOWN)
        backend.adopt_terminal_window.side_effect = ValueError("already carries terminal id x")
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ts.TerminalReattachError, match="already carries"):
            ts.reattach_terminal("term-1", adopt=True)
        assert self.events == []

    def test_backend_without_adopt_support_is_a_reattach_error(self, monkeypatch):
        from cli_agent_orchestrator.backends.base import TerminalBackend

        backend = _identity_backend(TerminalCleanupOutcome.UNKNOWN)
        # A backend that keeps the base default: adoption is not implemented.
        backend.adopt_terminal_window.side_effect = (
            lambda *args: TerminalBackend.adopt_terminal_window(backend, *args)
        )
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ts.TerminalReattachError, match="cannot adopt a terminal window"):
            ts.reattach_terminal("term-1", adopt=True)
        assert self.events == []

    def test_row_without_tmux_coordinates_is_refused(self, monkeypatch):
        backend = _identity_backend()
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        monkeypatch.setattr(
            ts,
            "get_terminal_metadata",
            lambda _tid: {"id": "term-1", "tmux_session": "cao-s", "tmux_window": None},
        )

        with pytest.raises(ts.TerminalReattachError, match="no tmux session/window recorded"):
            ts.reattach_terminal("term-1", adopt=True)
        backend.cleanup_terminal_exact.assert_not_called()
        assert self.events == []

    def test_adopted_window_that_still_fails_identity_is_not_attached(self, monkeypatch):
        backend = _identity_backend(TerminalCleanupOutcome.UNKNOWN, TerminalCleanupOutcome.UNKNOWN)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ts.TerminalReattachError, match="still fails"):
            ts.reattach_terminal("term-1", adopt=True)
        assert self.events == []

    def test_absent_window_is_refused_even_with_adopt(self, monkeypatch):
        backend = _identity_backend(TerminalCleanupOutcome.ABSENT)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ts.TerminalReattachError, match="no live window"):
            ts.reattach_terminal("term-1", adopt=True)
        backend.adopt_terminal_window.assert_not_called()
        assert self.events == []

    def test_unknown_terminal_raises_value_error(self, monkeypatch):
        backend = _identity_backend()
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ValueError, match="not found"):
            ts.reattach_terminal("nope")

    def test_event_inbox_backend_is_refused(self, monkeypatch):
        backend = _identity_backend()
        backend.supports_event_inbox.return_value = True
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ts.TerminalReattachError, match="no pipe"):
            ts.reattach_terminal("term-1")
        backend.cleanup_terminal_exact.assert_not_called()

    def test_ineligible_row_is_refused(self, monkeypatch):
        db.create_terminal("term-kept", "cao-s", "win-kept", "omp", caller_id="term-1")
        db.mark_terminal_kept(
            "term-kept",
            "cao-s",
            kept_until=datetime.now(timezone.utc) + timedelta(minutes=15),
            reason="handoff",
        )
        backend = _identity_backend(TerminalCleanupOutcome.STILL_PRESENT)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ts.TerminalReattachError, match="kept child"):
            ts.reattach_terminal("term-kept")
        backend.cleanup_terminal_exact.assert_not_called()

    def test_window_not_addressable_by_name_is_refused_before_teardown(self, monkeypatch):
        """F7: the id sits on a window under another name; nothing is torn down."""
        backend = _identity_backend(TerminalCleanupOutcome.STILL_PRESENT)
        backend.get_history.side_effect = ValueError("Window 'win-1' not found in session 'cao-s'")
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ts.TerminalReattachError, match="cannot be addressed by name"):
            ts.reattach_terminal("term-1")
        assert self.events == []

    def test_unreadable_listing_during_adopt_is_a_reattach_error(self, monkeypatch):
        """F3: a TmuxLookupError (a RuntimeError) from adopt is a 409 refusal, not a 500."""
        from cli_agent_orchestrator.clients.tmux import TmuxLookupError

        backend = _identity_backend(TerminalCleanupOutcome.UNKNOWN)
        backend.adopt_terminal_window.side_effect = TmuxLookupError("list-windows unreadable")
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        with pytest.raises(ts.TerminalReattachError, match="list-windows unreadable"):
            ts.reattach_terminal("term-1", adopt=True)
        assert self.events == []

    def test_window_gone_during_attach_is_a_reattach_error(self, monkeypatch):
        """F3: a window that vanishes mid-attach is a conflict, not an unknown terminal."""
        backend = _identity_backend(TerminalCleanupOutcome.STILL_PRESENT)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)

        def vanish(*args, **kwargs):
            raise ValueError("Window 'win-1' not found in session 'cao-s'")

        monkeypatch.setattr(ts, "attach_output_pipeline", vanish)

        with pytest.raises(ts.TerminalReattachError, match="re-attach of term-1 failed"):
            ts.reattach_terminal("term-1")
        assert not any(e[0] in ("seed", "prime") for e in self.events)

    def test_pending_input_does_not_block_the_prime(self, monkeypatch):
        """An input sent to the dead window never shows work; the prime still runs.

        The replay is flagged, so the StatusMonitor does not credit it to that
        input (see TestReplayViewport); skipping the prime would leave an idle
        agent UNKNOWN with its inbox stuck.
        """
        backend = _identity_backend(TerminalCleanupOutcome.STILL_PRESENT)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        ts.status_monitor.started_on_last_input.return_value = False

        result = ts.reattach_terminal("term-1")

        assert result["primed"] is True
        assert any(e[0] == "prime" for e in self.events)

    def test_reader_that_does_not_stop_blocks_the_attach(self, monkeypatch):
        backend = _identity_backend(TerminalCleanupOutcome.STILL_PRESENT)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        self.fifo.stop_reader.side_effect = lambda tid: False

        with pytest.raises(ts.TerminalReattachError, match="did not stop"):
            ts.reattach_terminal("term-1")
        assert not any(e[0] == "attach" for e in self.events)


@pytest.mark.integration
class TestRealTmuxOldTextAgain:
    """Real tmux and bash: a working pipe is never re-armed, so viewers do not get
    old text again. A pipe that stopped is still found."""

    # The start-up file of the test's bash, so that the machine's own prompt set-up
    # does not matter. MARKS is what a newer systemd adds to bash (Ubuntu 26.04):
    # invisible OSC 3008 codes right before each command's output and each prompt.
    BASHRC = """
PS1='again$ '
PS0=
unset PROMPT_COMMAND
bind 'set enable-bracketed-paste on'
"""
    MARKS = r"""
PS0='\e]3008;start=c1;type=command;user=me;cwd=/work\e\\'
PROMPT_COMMAND="printf '\033]3008;end=c1;exit=success\033\134\033]3008;start=s1;type=shell\033\134'"
"""

    @pytest.mark.parametrize("marks", [False, True], ids=["plain", "marks"])
    @pytest.mark.parametrize("survivor", [False, True], ids=["new", "restarted"])
    def test_inputs_do_not_replay_the_pane_and_a_dead_pipe_does(
        self, monkeypatch, tmp_path, survivor, marks
    ):
        if not shutil.which("tmux") or not shutil.which("bash"):
            pytest.skip("tmux or bash not installed")
        has_ps0 = "((BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] >= 404))"
        if marks and subprocess.run(["bash", "-c", has_ps0]).returncode:
            pytest.skip("the marks need PS0, so bash 4.4 or newer (macOS has 3.2)")

        import libtmux

        from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend
        from cli_agent_orchestrator.clients.tmux import TmuxClient
        from cli_agent_orchestrator.services import status_monitor as sm

        socket_name = f"cao-test-again-{uuid.uuid4().hex[:12]}"
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(fifo_reader, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)
        client = TmuxClient()
        client.server = libtmux.Server(socket_name=socket_name)
        backend = TmuxBackend(client=client)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        fifo = FifoManager()
        monkeypatch.setattr(ts, "fifo_manager", fifo)
        monkeypatch.setattr(fifo, "_ensure_watchdog", lambda: None)
        monitor = StatusMonitor()
        monkeypatch.setattr(ts, "status_monitor", monitor)
        monkeypatch.setattr(sm.provider_manager, "get_provider", lambda _tid: None)

        tid, sess = "term-again", "cao-again-test"
        published: list[str] = []

        def _publish(topic, payload):
            if topic == f"terminal.{tid}.output":
                monitor._process_chunk(tid, payload["data"])
                published.append(payload["data"])

        monkeypatch.setattr(bus, "publish", _publish)

        def _until(condition, what: str) -> None:
            deadline = time.monotonic() + 10.0
            while not condition():
                assert time.monotonic() < deadline, f"timed out waiting for {what}"
                time.sleep(0.05)

        def _keys(*keys: str) -> None:
            subprocess.run(
                ["tmux", "-L", socket_name, "send-keys", "-t", f"{sess}:{win}", *keys], check=True
            )

        def _pane() -> str:
            return backend.get_history(sess, win)

        def _piped(start: int = 0) -> str:
            """What came through the pipe, without the invisible codes."""
            return fifo_reader._normalize_stream_text("".join(published[start:]))

        def _shows(text: str, screen: str) -> bool:
            """The output and a prompt after it; the prompt before it is not enough."""
            rows = [row.strip() for row in screen.splitlines()]
            return text in rows and "again$" in rows[rows.index(text) + 1 :]

        def _run(text: str, *, carried: bool = True) -> None:
            """One input, as ``send_input`` does it: clear the buffer, then type."""
            monitor.clear_rolling_buffer(tid)
            seen = len(published)
            _keys(f"echo {text}", "Enter")
            _until(lambda: _shows(text, _pane()), f"{text} on the pane")
            if carried:
                _until(lambda: _shows(text, _piped(seen)), f"{text} in the pipe")

        def _check(times: int) -> None:
            for _ in range(times):
                fifo._check_pipe_liveness(tid)

        try:
            win = client.create_session(sess, "win1", tid, str(tmp_path))
            bashrc = tmp_path / "bashrc"
            bashrc.write_text(self.BASHRC + (self.MARKS if marks else ""))
            _keys(f"exec bash --noprofile --rcfile '{bashrc}'", "Enter")
            _until(lambda: _pane().rstrip().endswith("\nagain$"), "the test's own prompt")
            _run("OLD_TEXT", carried=False)
            ts.attach_output_pipeline(tid, sess, win, replace_existing=survivor)
            if not survivor:
                _keys("Enter")  # as terminal creation does
                _until(lambda: published, "the first prompt in the pipe")
            _check(1)

            for text in ("FIRST", "SECOND", "THIRD"):
                _run(text)
                _check(PIPE_LIVENESS_STALL_CHECKS + 3)
            monitor.clear_rolling_buffer(tid)
            _keys("read -r", "Enter")  # shows nothing more
            _until(lambda: "read -r" in "".join(published), "the silent command")
            _check(PIPE_LIVENESS_STALL_CHECKS + 3)
            _keys("Enter")
            _run("FOURTH")
            _check(PIPE_LIVENESS_STALL_CHECKS + 3)
            stream = "".join(published)
            assert "OLD_TEXT" not in stream
            assert _piped().splitlines().count("SECOND") == 1
            # The codes sit where a newer systemd puts them: right before the output.
            assert ("\x1b\\SECOND\r\n" in stream) == marks

            backend.stop_pipe_pane(sess, win)
            published.clear()
            _run("LOST", carried=False)
            assert published == []
            _check(PIPE_LIVENESS_STALL_CHECKS)
            assert len(published) == 1 and _piped().splitlines().count("LOST") == 1
            published.clear()
            _run("AFTER_REARM")
            assert _piped().splitlines().count("AFTER_REARM") == 1
        finally:
            fifo.stop_reader(tid)
            subprocess.run(["tmux", "-L", socket_name, "kill-server"], capture_output=True)


class TestRealTmuxAdoptAndReattach:
    """Real tmux (private socket) + FIFO: adopt an operator-recreated window (#663)."""

    def test_adopt_unstamped_window_then_reattach_delivers_output(self, monkeypatch, tmp_path):
        if not shutil.which("tmux"):
            pytest.skip("tmux not installed")

        import libtmux

        from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend
        from cli_agent_orchestrator.clients.tmux import TmuxClient

        socket_name = f"cao-test-adopt-{uuid.uuid4().hex[:12]}"
        fifo_dir = tmp_path / "fifos"
        fifo_dir.mkdir()
        monkeypatch.setattr(fifo_reader, "FIFO_DIR", fifo_dir)
        monkeypatch.setattr(ts, "FIFO_DIR", fifo_dir)

        client = TmuxClient()
        client.server = libtmux.Server(socket_name=socket_name)
        backend = TmuxBackend(client=client)
        monkeypatch.setattr(ts, "get_backend", lambda: backend)
        fresh_fifo = FifoManager()
        monkeypatch.setattr(ts, "fifo_manager", fresh_fifo)
        monkeypatch.setattr(fresh_fifo, "_ensure_watchdog", lambda: None)
        monkeypatch.setattr(ts, "status_monitor", MagicMock())
        published: list[str] = []
        monkeypatch.setattr(
            fifo_reader.bus,
            "publish",
            lambda topic, payload: published.append(payload.get("data", "")),
        )

        tid = "term-adopt"
        sess = "cao-adopt-test"
        tmux = ["tmux", "-L", socket_name]
        try:
            # An operator recreates the window by hand: right name, env var set,
            # but no @cao_terminal_id stamp.
            subprocess.run(
                tmux
                + ["new-session", "-d", "-s", sess, "-n", "win1", "-e", f"CAO_TERMINAL_ID={tid}"],
                check=True,
            )
            subprocess.run(tmux + ["new-window", "-d", "-t", sess, "-n", "other"], check=True)
            assert (
                backend.cleanup_terminal_exact(tid, sess, "win1", close=False).outcome
                == TerminalCleanupOutcome.UNKNOWN
            )
            monkeypatch.setattr(
                ts,
                "get_terminal_metadata",
                lambda _tid: {"id": tid, "tmux_session": sess, "tmux_window": "win1"},
            )

            with pytest.raises(ts.TerminalReattachError, match="adopt=true"):
                ts.reattach_terminal(tid)

            result = ts.reattach_terminal(tid, adopt=True)
            assert result["adopted"] is True
            assert (
                backend.cleanup_terminal_exact(tid, sess, "win1", close=False).outcome
                == TerminalCleanupOutcome.STILL_PRESENT
            )
            pipe = subprocess.run(
                tmux + ["display-message", "-t", f"{sess}:win1", "-p", "#{pane_pipe}"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            assert pipe == "1"

            # A second re-attach of the now-stamped window needs no adopt and
            # still leaves exactly one live pipe.
            assert ts.reattach_terminal(tid)["adopted"] is False

            subprocess.run(
                tmux + ["send-keys", "-t", f"{sess}:win1", "echo AFTER_ADOPT_LIVE", "Enter"],
                check=True,
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and "AFTER_ADOPT_LIVE" not in "".join(published):
                time.sleep(0.05)
            assert "AFTER_ADOPT_LIVE" in "".join(published)

            # Adoption refuses windows that are provably someone else's.
            with pytest.raises(ValueError, match="already carry"):
                client.adopt_terminal_window(tid, sess, "other")
            with pytest.raises(ValueError, match="already carries terminal id"):
                client.adopt_terminal_window("term-other", sess, "win1")
            with pytest.raises(ValueError, match="exactly one window"):
                client.adopt_terminal_window("term-other", sess, "missing")
            with pytest.raises(ValueError, match="no terminal id to stamp"):
                client.adopt_terminal_window("", sess, "other")
            with pytest.raises(ValueError, match="not found"):
                client.adopt_terminal_window("term-other", "no-such-session", "other")
            # An unstamped window whose pane carries another terminal's id.
            subprocess.run(tmux + ["new-window", "-d", "-t", sess, "-n", "panewin"], check=True)
            subprocess.run(
                tmux
                + ["set-option", "-p", "-t", f"{sess}:panewin", "@cao_terminal_id", "term-pane"],
                check=True,
            )
            with pytest.raises(ValueError, match="a pane of 'panewin' already carries"):
                client.adopt_terminal_window("term-other", sess, "panewin")
            # spawn_mode=pane: the name is a pane mark, not a window name.
            subprocess.run(tmux + ["split-window", "-d", "-t", f"{sess}:other"], check=True)
            subprocess.run(
                tmux + ["set-option", "-p", "-t", f"{sess}:other.1", "@cao_terminal", "pane-term"],
                check=True,
            )
            with pytest.raises(ValueError, match="pane-spawned terminal"):
                client.adopt_terminal_window("term-pane-new", sess, "pane-term")
        finally:
            fresh_fifo.stop_reader(tid)
            subprocess.run(tmux + ["kill-server"], capture_output=True)


class TestResetBufferKeepsTurnTracking:
    """F5: an on-demand re-attach must not rewind the counters waiters compare against."""

    def _monitor(self):
        monitor = StatusMonitor()
        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.get_status.return_value = TerminalStatus.UNKNOWN
        return monitor, provider

    def test_keep_turn_tracking_preserves_generations_and_dispatch_markers(self):
        monitor, provider = self._monitor()
        backend = MagicMock()
        backend.supports_event_inbox.return_value = False
        with (
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as fake_pm,
            patch(
                "cli_agent_orchestrator.services.status_monitor.get_server_settings",
                return_value={"state_buffer_max": 8192},
            ),
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
        ):
            fake_pm.get_provider.return_value = provider
            for _ in range(3):
                monitor._process_chunk("term-1", "output\r\n")
            monitor.notify_input_sent("term-1")
            before = monitor._output_generation["term-1"]
            assert monitor.started_on_last_input("term-1") is False

            monitor.reset_buffer("term-1", keep_turn_tracking=True)

            assert monitor._buffers["term-1"] == ""
            assert monitor._output_generation["term-1"] == before
            # The in-flight input is still tracked: no work shown yet.
            assert monitor.started_on_last_input("term-1") is False

            monitor.reset_buffer("term-1")
            assert "term-1" not in monitor._output_generation
            assert monitor.started_on_last_input("term-1") is True


def _detecting_provider():
    """A provider whose status is read from the last line of the buffer."""
    provider = MagicMock()
    provider.supports_screen_detection = False

    def status(buffer):
        last = buffer.rstrip().splitlines()[-1] if buffer.strip() else ""
        if "DONE" in last:
            return TerminalStatus.COMPLETED
        if "working" in last:
            return TerminalStatus.PROCESSING
        if "❯" in last:
            return TerminalStatus.IDLE
        return TerminalStatus.UNKNOWN

    provider.get_status.side_effect = status
    return provider


class TestReplayViewport:
    """A flagged viewport replay sets status without crediting a pending input (#663)."""

    @pytest.fixture
    def monitor(self):
        monitor = StatusMonitor()
        backend = MagicMock()
        backend.supports_event_inbox.return_value = False
        with (
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as fake_pm,
            patch(
                "cli_agent_orchestrator.services.status_monitor.get_server_settings",
                return_value={"state_buffer_max": 8192},
            ),
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
        ):
            fake_pm.get_provider.return_value = _detecting_provider()
            yield monitor

    def test_pending_input_to_dead_window_still_reaches_idle(self, monitor):
        """F1: the input went to the dead window; the idle survivor leaves UNKNOWN."""
        monitor.notify_input_sent("term-1")
        monitor.replay_viewport("term-1", "agent ready\r\n❯ ")

        assert monitor.get_status("term-1") == TerminalStatus.IDLE
        assert monitor.started_on_last_input("term-1") is False

    def test_previous_answer_on_screen_is_not_the_pending_turns_completion(self, monitor):
        """An old completion on screen does not count as the pending input's work.

        Neither for the delegation callback (started_on_last_input) nor for the
        generation gate of send --wait and inbox pickup (status_observation
        compared with the output generation sampled at the send).
        """
        monitor.notify_input_sent("term-1")
        sent_at_generation = monitor._dispatch_output_generation["term-1"]
        monitor.replay_viewport("term-1", "previous answer\r\nDONE")

        assert monitor.get_status("term-1") == TerminalStatus.COMPLETED
        assert monitor.started_on_last_input("term-1") is False
        observation = monitor.status_observation("term-1")
        assert observation.status == TerminalStatus.COMPLETED
        assert observation.output_generation <= sent_at_generation

        # The input's own work still flips the replayed ready latch.
        monitor._process_chunk("term-1", "\r\nworking on it\r\n")
        assert monitor.get_status("term-1") == TerminalStatus.PROCESSING
        assert monitor.started_on_last_input("term-1") is True

    def test_input_dispatched_while_the_replay_is_queued_is_not_credited(self, monitor):
        """F4: the in-flight check is taken when the replay is processed, not published."""
        process = monitor._process_chunk

        def input_lands_first(terminal_id, chunk):
            monitor.notify_input_sent(terminal_id)
            return process(terminal_id, chunk)

        monitor._process_chunk = input_lands_first
        monitor.replay_viewport("term-1", "previous answer\r\nDONE")
        sent_at_generation = 0  # sampled by notify_input_sent before the replay chunk

        assert monitor.started_on_last_input("term-1") is False
        assert monitor.status_observation("term-1").output_generation <= sent_at_generation

    def test_input_sent_after_the_replay_keeps_its_own_boundary(self, monitor):
        monitor.replay_viewport("term-1", "agent ready\r\n❯ ")
        monitor.notify_input_sent("term-1")
        monitor._process_chunk("term-1", "working on it\r\n")

        assert monitor.started_on_last_input("term-1") is True

    def test_turn_credited_before_the_replay_stays_credited(self, monitor):
        monitor.notify_input_sent("term-1")
        monitor._process_chunk("term-1", "working on it\r\n")
        assert monitor.started_on_last_input("term-1") is True

        monitor.replay_viewport("term-1", "working on it\r\n")

        assert monitor.started_on_last_input("term-1") is True

    def test_live_output_is_not_treated_as_a_replay(self, monitor):
        monitor.notify_input_sent("term-1")
        monitor._handle_output("term-1", {"data": "previous answer\r\nDONE"})

        assert monitor.started_on_last_input("term-1") is True


class TestReplayViewportDeferredDetection:
    """The replay's detection can be deferred to the quiescence timer (with a loop)."""

    def test_status_detected_at_quiescence_stays_below_the_send_boundary(self):
        """A live chunk leaves the terminal bursting, so the replay is detected later.

        That later stamp must not land past the generation the pending send
        sampled, or send --wait / inbox pickup would take the old answer.
        """
        import asyncio

        from cli_agent_orchestrator.constants import PYTE_QUIESCENCE_DELAY_S

        monitor = StatusMonitor()
        loop = asyncio.new_event_loop()
        monitor._loop = loop
        backend = MagicMock()
        backend.supports_event_inbox.return_value = False
        try:
            with (
                patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as fake_pm,
                patch(
                    "cli_agent_orchestrator.services.status_monitor.get_server_settings",
                    return_value={"state_buffer_max": 8192},
                ),
                patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
            ):
                fake_pm.get_provider.return_value = _detecting_provider()
                monitor.notify_input_sent("term-1")
                sent_at_generation = monitor._dispatch_output_generation["term-1"]
                # Live output that detects as nothing yet: the terminal is now bursting.
                monitor._process_chunk("term-1", "\r\nloading")
                assert monitor._bursting.get("term-1") is True

                monitor.replay_viewport("term-1", "\r\nprevious answer\r\nDONE")
                assert monitor.get_status("term-1") != TerminalStatus.COMPLETED  # deferred

                loop.run_until_complete(asyncio.sleep(PYTE_QUIESCENCE_DELAY_S + 0.5))

                observation = monitor.status_observation("term-1")
                assert observation.status == TerminalStatus.COMPLETED
                assert observation.output_generation <= sent_at_generation
                assert monitor.started_on_last_input("term-1") is False

                # The input's own output ends the pin and is stamped normally.
                monitor._loop = None
                monitor._process_chunk("term-1", "\r\nworking on it\r\n")
                observation = monitor.status_observation("term-1")
                assert observation.status == TerminalStatus.PROCESSING
                assert observation.output_generation > sent_at_generation
        finally:
            loop.close()
