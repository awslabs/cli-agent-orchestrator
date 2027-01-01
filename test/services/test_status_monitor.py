"""Tests for StatusMonitor — focus on backend-aware get_status().

get_status() is the single source of truth for terminal status. For pipe-pane
backends (tmux) it returns the pushed pipeline status; for event-inbox backends
(herdr), which never feed the pipeline, it derives status on demand from the
provider's native status. These tests pin both paths.
"""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services.status_monitor import (
    STALE_PROCESSING_BUFFER_QUIET_S,
    STALE_PROCESSING_CAPTURE_INTERVAL_S,
    STALE_PROCESSING_CONFIRM_TTL_S,
    StatusMonitor,
)


def _backend(event_inbox):
    backend = MagicMock()
    backend.supports_event_inbox.return_value = event_inbox
    return backend


class TestGetStatusTmux:
    """Pipe-pane backend: get_status returns the pushed _last_status, unchanged."""

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_returns_pushed_status(self, mock_get_backend):
        mock_get_backend.return_value = _backend(event_inbox=False)
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING

        assert sm.get_status("t1") == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_unknown_when_never_seen(self, mock_get_backend):
        mock_get_backend.return_value = _backend(event_inbox=False)
        sm = StatusMonitor()

        assert sm.get_status("missing") == TerminalStatus.UNKNOWN


class TestPollerRecheckInput:
    """The cheap re-check that get_status() runs for a poller while a terminal
    reads PROCESSING parses the raw buffer, unless the provider opts in to the
    screen with ``status_recheck_uses_screen``. A Codex raw buffer of a working
    turn parsed as IDLE; applied, it ended PROCESSING right after it began, and
    the latch then refused the turn's real PROCESSING (live, 2026-10-11)."""

    @staticmethod
    def _provider(screen_recheck):
        provider = MagicMock()
        provider.supports_screen_detection = True
        provider.supports_direct_status_probe = False
        provider.supports_stale_processing_capture = False
        provider.status_recheck_uses_screen = screen_recheck
        provider.get_status.return_value = TerminalStatus.IDLE  # the raw buffer
        provider.get_status_from_screen.return_value = TerminalStatus.PROCESSING
        return provider

    @staticmethod
    def _monitor():
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = "raw redraw fragments"
        sm._buffer_changed_at["t1"] = time.monotonic()
        with sm._lock:
            sm._feed_screen_locked("t1", "• Working (3s • esc to interrupt)")
        return sm

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_opted_in_provider_rechecks_the_screen(self, mock_pm, mock_get_backend):
        mock_get_backend.return_value = _backend(event_inbox=False)
        provider = self._provider(screen_recheck=True)
        mock_pm.get_provider.return_value = provider
        sm = self._monitor()

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        provider.get_status.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_polls_on_unchanged_output_reuse_the_verdict(self, mock_pm, mock_get_backend):
        """The render holds the lock that the output consumer needs."""
        mock_get_backend.return_value = _backend(event_inbox=False)
        provider = self._provider(screen_recheck=True)
        mock_pm.get_provider.return_value = provider
        sm = self._monitor()

        for _ in range(3):
            assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert provider.get_status_from_screen.call_count == 1

        sm._output_generation["t1"] = sm._output_generation.get("t1", 0) + 1
        sm.get_status("t1")
        assert provider.get_status_from_screen.call_count == 2

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_codex_recheck_reads_its_screen(self, mock_pm, mock_get_backend, mock_codex_backend):
        """A real Codex provider: its raw buffer parses IDLE, its screen shows
        a reply that is still streaming."""
        from cli_agent_orchestrator.providers.codex import CodexProvider

        provider = CodexProvider("t1", "s", "w")
        provider._codex_version = (0, 160, 0)
        provider._ends_turns_with_footer = True
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_native_status.return_value = None
        mock_get_backend.return_value = backend
        mock_codex_backend.return_value = backend
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = "› Ask Codex to do anything\n  gpt-6 · /tmp/project\n"
        sm._buffer_changed_at["t1"] = time.monotonic()
        with sm._lock:
            sm._feed_screen_locked(
                "t1",
                "\r\n".join(
                    [
                        "› Analyze Dataset A.",
                        "• The mean is 3, because the values are",
                        "› Ask Codex to do anything",
                        "  gpt-6 · /tmp/project",
                    ]
                ),
            )

        assert sm.get_status("t1") == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_codex_empty_dispatched_turn_transitions_processing_to_completed(
        self, mock_codex_backend
    ):
        """A real Codex screen verdict is applied and published by the monitor."""
        from cli_agent_orchestrator.providers.codex import CodexProvider

        fixture = (
            Path(__file__).parents[1] / "providers/fixtures/codex_empty_turn_completed.txt"
        ).read_text()
        backend = MagicMock()
        backend.get_history.return_value = "› Previous task\n› Ask Codex to do anything\n"
        mock_codex_backend.return_value = backend
        provider = CodexProvider("t1", "session", "window")
        provider._codex_version = (0, 162, 1)
        provider._ends_turns_with_footer = True
        provider.notify_status_buffer_reset(3)
        provider.mark_input_received()
        provider.record_dispatched_message(
            "ACK: agente disponible\n\n"
            "[Message from terminal worker. Use send_message MCP tool for any follow-up work.]"
        )
        detected = provider.get_status_from_screen(fixture.splitlines())
        assert detected == TerminalStatus.COMPLETED

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        with patch("cli_agent_orchestrator.services.status_monitor.bus") as bus:
            assert sm._apply_detection("t1", detected)

        assert sm._last_status["t1"] == TerminalStatus.COMPLETED
        bus.publish.assert_called_once_with(
            "terminal.t1.status", {"status": TerminalStatus.COMPLETED.value}
        )

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_codex_background_turns_transition_in_monitor(self, mock_codex_backend):
        from cli_agent_orchestrator.providers.codex import CodexProvider

        chrome = [
            "",
            "1 background terminal running · /ps to view · /stop to close",
            "",
            "",
            "› Ask Codex to do anything",
            "",
            "gpt-6 max · /tmp/project",
            "← for agents · ? for shortcuts · ⚠ 1 warning · f2 to view",
        ]
        previous = ["› old", "• old reply", "Worked for 1s • 3:42 AM"]
        backend = MagicMock()
        backend.get_history.return_value = "\n".join([*previous, *chrome])
        mock_codex_backend.return_value = backend
        provider = CodexProvider("t1", "session", "window")
        provider._codex_version = (0, 169, 0)
        provider._ends_turns_with_footer = True
        provider.mark_input_received()
        provider.record_dispatched_message("1+1")
        monitor = StatusMonitor()
        monitor._last_status["t1"] = TerminalStatus.PROCESSING

        first = [*previous, "› 1+1", "• 2", "Worked for 1s • 3:43 AM"]
        with patch("cli_agent_orchestrator.services.status_monitor.bus"):
            assert monitor._apply_detection(
                "t1", provider.get_status_from_screen([*first, *chrome])
            )
            assert monitor._last_status["t1"] == TerminalStatus.COMPLETED
            backend.get_history.return_value = "\n".join([*first, *chrome])
            monitor.notify_input_sent("t1")
            provider.mark_input_received()
            provider.record_dispatched_message("2+2")
            active = [*first, "› 2+2", "• 4"]
            assert monitor._apply_detection(
                "t1", provider.get_status_from_screen([*active, *chrome])
            )
            assert monitor._last_status["t1"] == TerminalStatus.PROCESSING
            completed = [*active, "Worked for 1s • 3:44 AM", *chrome]
            assert monitor._apply_detection("t1", provider.get_status_from_screen(completed))
            assert monitor._last_status["t1"] == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_codex_old_reply_and_footer_without_bar_do_not_complete_new_dispatch(
        self, mock_codex_backend
    ):
        """A historical completion keeps PROCESSING latched until new output ends."""
        from cli_agent_orchestrator.providers.codex import CodexProvider

        status_bar = "  gpt-6 max · /tmp/project                       ⚠ 1 warning · f2 to view"
        composer = "› Ask Codex to do anything"
        previous = [
            "› Previous task",
            "• Previous answer",
            "  Worked for 2s • 4:19 PM",
            composer,
            status_bar,
        ]
        backend = MagicMock()
        backend.get_history.return_value = "\n".join(previous)
        mock_codex_backend.return_value = backend
        provider = CodexProvider("t1", "session", "window")
        provider._codex_version = (0, 162, 1)
        provider._ends_turns_with_footer = True
        provider.notify_status_buffer_reset(3)
        provider.mark_input_received()
        provider.record_dispatched_message("new task")

        monitor = StatusMonitor()
        monitor._last_status["t1"] = TerminalStatus.PROCESSING
        old_frame = previous[:-1]
        old_verdict = provider.get_status_from_screen(old_frame)
        with patch("cli_agent_orchestrator.services.status_monitor.bus") as bus:
            assert old_verdict == TerminalStatus.UNKNOWN
            assert monitor._apply_detection("t1", old_verdict)
            assert monitor._last_status["t1"] == TerminalStatus.PROCESSING
            bus.publish.assert_not_called()

            completed_frame = [
                *previous[:-2],
                "• New answer after the previous turn",
                "  Worked for 5s • 4:20 PM",
                composer,
                status_bar,
            ]
            completed_verdict = provider.get_status_from_screen(completed_frame)
            assert completed_verdict == TerminalStatus.COMPLETED
            assert monitor._apply_detection("t1", completed_verdict)

        assert monitor._last_status["t1"] == TerminalStatus.COMPLETED
        bus.publish.assert_called_once_with(
            "terminal.t1.status", {"status": TerminalStatus.COMPLETED.value}
        )

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_ready_verdict_from_output_that_changed_during_the_read_is_not_applied(
        self, mock_pm, mock_get_backend
    ):
        """The read releases the lock. A chunk that lands meanwhile can show a
        new turn, and the old ready verdict would let the inbox type into it."""
        mock_get_backend.return_value = _backend(event_inbox=False)
        provider = self._provider(screen_recheck=True)
        mock_pm.get_provider.return_value = provider
        sm = self._monitor()

        def read_while_a_chunk_lands(_lines):
            with sm._lock:
                sm._output_generation["t1"] = sm._output_generation.get("t1", 0) + 1
            return TerminalStatus.COMPLETED

        provider.get_status_from_screen.side_effect = read_while_a_chunk_lands

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert "t1" not in sm._recheck_cache

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_ready_verdict_is_not_applied_after_newer_output(self, mock_pm, mock_get_backend):
        """Output can also land between the read and the apply."""
        mock_get_backend.return_value = _backend(event_inbox=False)
        provider = self._provider(screen_recheck=True)
        provider.get_status_from_screen.return_value = TerminalStatus.COMPLETED
        mock_pm.get_provider.return_value = provider
        sm = self._monitor()
        generation = sm._output_generation.get("t1", 0)

        assert (
            sm._apply_detection("t1", TerminalStatus.COMPLETED, output_generation=generation + 1)
            is False
        )
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert (
            sm._apply_detection("t1", TerminalStatus.COMPLETED, output_generation=generation)
            is True
        )
        assert sm._last_status["t1"] == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_other_providers_keep_the_raw_recheck(self, mock_pm, mock_get_backend):
        mock_get_backend.return_value = _backend(event_inbox=False)
        provider = self._provider(screen_recheck=False)
        mock_pm.get_provider.return_value = provider
        sm = self._monitor()

        assert sm.get_status("t1") == TerminalStatus.IDLE
        provider.get_status.assert_called_once_with("raw redraw fragments")


class TestGetStatusEventInbox:
    """Event-inbox backend (herdr): derive status on demand from the provider."""

    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_derives_from_provider_native_status(self, mock_get_backend, mock_pm):
        mock_get_backend.return_value = _backend(event_inbox=True)
        provider = MagicMock()
        provider.get_status.return_value = TerminalStatus.IDLE
        mock_pm.get_provider.return_value = provider

        sm = StatusMonitor()
        # _last_status is empty (herdr never feeds the pipeline) — the old code
        # would return UNKNOWN here.
        assert sm.get_status("t1") == TerminalStatus.IDLE
        provider.get_status.assert_called_once()

    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_unknown_when_no_provider(self, mock_get_backend, mock_pm):
        mock_get_backend.return_value = _backend(event_inbox=True)
        mock_pm.get_provider.return_value = None

        sm = StatusMonitor()
        assert sm.get_status("t1") == TerminalStatus.UNKNOWN

    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_unknown_when_provider_lookup_raises(self, mock_get_backend, mock_pm):
        mock_get_backend.return_value = _backend(event_inbox=True)
        mock_pm.get_provider.side_effect = ValueError("terminal not in db")

        sm = StatusMonitor()
        assert sm.get_status("t1") == TerminalStatus.UNKNOWN

    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_unknown_when_provider_get_status_raises(self, mock_get_backend, mock_pm):
        mock_get_backend.return_value = _backend(event_inbox=True)
        provider = MagicMock()
        provider.get_status.side_effect = RuntimeError("herdr cli failed")
        mock_pm.get_provider.return_value = provider

        sm = StatusMonitor()
        assert sm.get_status("t1") == TerminalStatus.UNKNOWN


class TestStaleProcessingCapturePane:
    """Stuck-PROCESSING self-heal (#558): a terminal that goes genuinely idle can leave
    get_status() reporting PROCESSING forever, because the cheap re-check re-derives from
    the SAME rolling buffer that stopped changing the moment the process stopped emitting
    output. These pin the fresh capture-pane fallback that self-heals this without waiting
    for a manual nudge, and the gates that keep it from firing during ordinary turns:

    1. Buffer-quiet gate: the fallback only even attempts once no new chunk has landed for
       STALE_PROCESSING_BUFFER_QUIET_S. Most tests set _buffer_changed_at directly rather
       than mocking the ``time`` module wholesale — real time.monotonic() is always far
       past its arbitrary reference point, so a large negative value is unconditionally
       quiet.
    2. Detector routing: a capture-pane snapshot is rendered content, so it only feeds a
       detector declared safe for that shape — get_status_from_screen() for
       supports_screen_detection providers, get_status() for supports_direct_status_probe
       providers, and NOTHING for providers with neither flag (fail closed).
    3. Two-read confirm with expiry: a ready verdict must repeat on the next eligible read
       within STALE_PROCESSING_CONFIRM_TTL_S, and a new turn (notify_input_sent) drops the
       pending candidate.
    """

    @staticmethod
    def _quiet_since():
        """A _buffer_changed_at value old enough to satisfy the quiet gate unconditionally."""
        return -1000.0

    @staticmethod
    def _probe_provider(status=TerminalStatus.IDLE):
        """A provider stub routed through get_status(): direct-status-probe capable.

        Flags are set explicitly — a bare MagicMock's auto-attributes are truthy, which
        would silently route through the screen path instead.
        """
        provider = MagicMock()
        provider.session_name = "s1"
        provider.window_name = "w1"
        provider.supports_screen_detection = False
        provider.supports_direct_status_probe = True
        provider.get_status.return_value = status
        return provider

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_stale_processing_self_heals_via_capture_pane_after_two_confirming_reads(
        self, mock_pm, mock_get_backend
    ):
        provider = self._probe_provider(TerminalStatus.IDLE)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "the real pane -- idle composer, fully rendered"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        # Empty buffer -- as if the process stopped emitting output entirely, exactly the
        # shape that leaves the cheap re-check (which requires a truthy buffer) unable to
        # help at all.
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        # First read: a genuine ready candidate, but a single sample is never trusted --
        # must NOT self-heal yet (a lone capture can catch an Ink repaint mid-clear/rewrite
        # and read the wrong turn's response box).
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert backend.get_history.call_count == 1

        # Second, matching read confirms it. Reset the internal rate-limit gate directly
        # instead of waiting out STALE_PROCESSING_CAPTURE_INTERVAL_S for real.
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.IDLE
        assert backend.get_history.call_count == 2
        provider.get_status.assert_called_with("the real pane -- idle composer, fully rendered")
        # Self-healing must actually update the latched status, not just this one return
        # value -- otherwise the very next poll would go right back through the same stale
        # path.
        assert sm._last_status["t1"] == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_capture_is_viewport_only_and_escape_free(self, mock_pm, mock_get_backend):
        """The pane read must be exactly the rendered viewport, escape-free -- the input
        shape the routed detectors are calibrated for. A tail_lines read is NOT that:
        capture-pane's ``-S -N`` starts N lines of scrollback ABOVE the viewport, so text
        from finished turns rides along, and detectors that match anywhere in their input
        resurrect it (a stale kimi/kiro error string in scrollback parses as ERROR, which
        is sticky and makes agent_step raise -- while the actual visible pane is IDLE)."""
        provider = self._probe_provider(TerminalStatus.IDLE)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "pane"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        sm.get_status("t1")

        backend.get_history.assert_called_once_with(
            "s1", "w1", strip_escapes=True, visible_only=True
        )

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_differing_second_read_never_confirms(self, mock_pm, mock_get_backend):
        """Two DIFFERENT ready candidates in a row must never be honored -- only two
        IDENTICAL consecutive reads count as confirmed."""
        provider = self._probe_provider()
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "some pane content"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        provider.get_status.return_value = TerminalStatus.IDLE
        assert sm.get_status("t1") == TerminalStatus.PROCESSING  # 1st read: pending=IDLE

        sm._last_stale_capture_check["t1"] = None
        provider.get_status.return_value = TerminalStatus.COMPLETED
        # 2nd read differs -> not confirmed; pending is now COMPLETED, not IDLE.
        assert sm.get_status("t1") == TerminalStatus.PROCESSING

        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert backend.get_history.call_count == 2

        # A THIRD read matching the second (COMPLETED) now confirms it.
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.COMPLETED
        assert sm._last_status["t1"] == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_capture_pane_still_processing_stays_processing_no_crash(
        self, mock_pm, mock_get_backend
    ):
        provider = self._probe_provider(TerminalStatus.PROCESSING)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "• Working (12s • esc to interrupt)"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        assert sm.get_status("t1") == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_capture_pane_read_failure_stays_processing_no_crash(self, mock_pm, mock_get_backend):
        provider = self._probe_provider()
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.side_effect = RuntimeError("tmux not reachable")
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        provider.get_status.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_no_provider_stays_processing_and_skips_capture_pane_entirely(
        self, mock_pm, mock_get_backend
    ):
        mock_pm.get_provider.return_value = None
        backend = _backend(event_inbox=False)
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_get_provider_raising_stays_processing_no_crash(self, mock_pm, mock_get_backend):
        # get_provider() raises (not returns None) for a terminal it no longer recognizes
        # -- matches get_status()'s own event-inbox branch, which already defends against
        # this.
        mock_pm.get_provider.side_effect = ValueError("terminal not in db")
        backend = _backend(event_inbox=False)
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_capture_pane_fallback_is_rate_limited(self, mock_pm, mock_get_backend):
        # get_status() is a hot path (every poll, across the whole fleet) -- the
        # capture-pane fallback is a real tmux subprocess call and must not fire on every
        # single poll while a terminal is stuck. Two calls back-to-back (real
        # time.monotonic(), so well within the rate-limit window) must only shell out once.
        provider = self._probe_provider(TerminalStatus.PROCESSING)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "still working"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        sm.get_status("t1")
        sm.get_status("t1")

        backend.get_history.assert_called_once()

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_capture_pane_fallback_retried_after_rate_limit_window(self, mock_pm, mock_get_backend):
        provider = self._probe_provider(TerminalStatus.PROCESSING)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "still working"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        sm.get_status("t1")
        # Simulate the rate-limit window having elapsed, without a real sleep.
        sm._last_stale_capture_check["t1"] = None
        sm.get_status("t1")

        assert backend.get_history.call_count == 2

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_buffer_recheck_resolving_skips_capture_pane_entirely(self, mock_pm, mock_get_backend):
        # When the existing cheap buffer re-check already resolves the status, the (more
        # expensive) capture-pane fallback must not run at all -- no regression in the
        # common case where the original mechanism already worked.
        provider = self._probe_provider(TerminalStatus.COMPLETED)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = "a real, non-empty buffer that resolves cleanly"

        assert sm.get_status("t1") == TerminalStatus.COMPLETED
        backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_recently_changed_buffer_skips_capture_pane_entirely(self, mock_pm, mock_get_backend):
        """A terminal mid-burst -- new chunks still actively arriving -- is not the stuck
        case this fallback exists for. Without the buffer-quiet gate, every ordinary busy
        turn would eat a real tmux subprocess call every ~3s for its entire duration."""
        provider = self._probe_provider()
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "some content"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        # A chunk "just arrived" -- well within STALE_PROCESSING_BUFFER_QUIET_S.
        sm._buffer_changed_at["t1"] = time.monotonic()

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_no_buffer_changed_at_recorded_skips_capture_pane_entirely(
        self, mock_pm, mock_get_backend
    ):
        """A terminal that has never had _process_chunk record a change must not be
        treated as "quiet since forever" -- the gate requires a real recorded quiet
        duration, not the absence of one."""
        provider = self._probe_provider()
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        # _buffer_changed_at deliberately left unset.

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_quiet_gate_tracks_real_chunk_arrivals(self, mock_pm, mock_get_backend, mock_settings):
        """The quiet gate must be driven by _process_chunk's own timestamp bump -- its
        real write site -- not by state the tests hand-set. Chunks streaming in keep the
        gate closed (no capture mid-burst); once the last recorded arrival ages past the
        window, exactly one capture fires. If _process_chunk ever stops recording
        arrivals, the aging step here has nothing to age and this fails."""
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = self._probe_provider(TerminalStatus.PROCESSING)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "pane content"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        # Drive the REAL ingestion path: each chunk lands in the rolling buffer and (with
        # no event loop) detects inline -- provider reports PROCESSING throughout.
        for chunk in ("spinner ", "frame ", "spinner ", "frame ", "spinner"):
            sm._process_chunk("t1", chunk)
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING

        # Mid-burst: the last chunk just landed, so the gate must hold the fallback shut.
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert backend.get_history.call_count == 0

        # Age the recorded arrival past the quiet window (KeyError here means the bump
        # never happened) and poll again: exactly one capture.
        sm._buffer_changed_at["t1"] = sm._buffer_changed_at["t1"] - (
            STALE_PROCESSING_BUFFER_QUIET_S + 0.5
        )
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert backend.get_history.call_count == 1

    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_real_chunk_between_reads_invalidates_the_candidate(
        self, mock_pm, mock_get_backend, mock_settings
    ):
        """Real output arriving between the candidate read and the confirming read means
        the terminal is demonstrably alive -- the earlier ready verdict no longer
        describes it, and it must not be confirmable even after the buffer goes quiet
        again. Otherwise a candidate from before the burst pairs with a read from after
        it, and the two-read confirm degrades back to a single-frame latch."""
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = self._probe_provider(TerminalStatus.IDLE)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "idle-looking pane"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        # Read 1 records the IDLE candidate.
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._pending_stale_capture["t1"][0] == TerminalStatus.IDLE

        # A real chunk lands via the real ingestion path -- provider reports PROCESSING
        # for the buffer-driven detection so only the candidate bookkeeping is exercised.
        provider.get_status.return_value = TerminalStatus.PROCESSING
        sm._process_chunk("t1", "fresh spinner frame")
        assert "t1" not in sm._pending_stale_capture

        # Quiet returns, rate limit reset, and the pane reads IDLE again: this must be a
        # FRESH candidate (returns PROCESSING), never a confirmation of the pre-chunk one.
        # Empty the rolling buffer again so the cheap buffer re-check can't resolve the
        # status on its own -- this test is about the capture path's candidate bookkeeping.
        provider.get_status.return_value = TerminalStatus.IDLE
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_new_turn_during_the_confirming_read_discards_the_verdict(
        self, mock_pm, mock_get_backend
    ):
        """notify_input_sent deliberately leaves _last_status == PROCESSING while arming
        the revert, so a status re-check alone cannot see a new turn. If new input lands
        while the confirming capture is in flight, the confirmed-but-stale verdict must
        be discarded: applying it would stamp a pre-turn IDLE over the new turn AND
        consume the revert arm it just set, latch-blocking the new turn's genuine
        PROCESSING -- the exact failure the self-heal must never introduce."""
        provider = self._probe_provider(TerminalStatus.IDLE)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "idle-looking pane"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        # Land the new input in the EXACT window: after _fresh_capture_pane_status has
        # confirmed and popped the candidate, before get_status applies the verdict.
        # (Input during the capture read itself is pinned separately by
        # test_new_turn_during_the_seeding_read_rejects_the_candidate; this pins the
        # later, narrower window.)
        real_probe = sm._fresh_capture_pane_status

        def probe_then_new_turn(terminal_id, generation):
            verdict = real_probe(terminal_id, generation)
            if verdict == TerminalStatus.IDLE:
                sm.notify_input_sent("t1")
            return verdict

        sm._fresh_capture_pane_status = probe_then_new_turn  # type: ignore[method-assign]

        assert sm.get_status("t1") == TerminalStatus.PROCESSING  # read 1: candidate only
        sm._last_stale_capture_check["t1"] = None
        result = sm.get_status("t1")  # read 2: confirmed, then the new turn intervenes

        assert result == TerminalStatus.PROCESSING
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        # The arm set by notify_input_sent must survive untouched for the new turn.
        assert sm._allow_processing_revert["t1"] is True

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_new_turn_during_the_seeding_read_rejects_the_candidate(
        self, mock_pm, mock_get_backend
    ):
        """New input landing while the FIRST (candidate-seeding) capture is in flight
        must reject that candidate outright, not merely fail to confirm it.
        notify_input_sent's own candidate pop cannot help here -- the pop runs while the
        read is still in flight, and the seeding write lands AFTER it. If that
        pre-boundary IDLE were seeded anyway, the next poll would pin the new (by then
        stable) generation, take its own IDLE read as the "second" of the pair, confirm,
        and apply -- consuming the revert arm the new turn just set and latch-blocking
        its genuine PROCESSING. The seeding mutation itself must be generation-gated."""
        provider = self._probe_provider(TerminalStatus.IDLE)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        # New input arrives DURING the first pane read -- inside the unlocked
        # subprocess window, after the caller pinned its generation.
        def new_turn_then_return_history(*args, **kwargs):
            sm.notify_input_sent("t1")
            return "idle-looking pane"

        backend.get_history.side_effect = new_turn_then_return_history

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        # The straddling read must not have (re)seeded the candidate map.
        assert "t1" not in sm._pending_stale_capture

        # Next poll reads the same idle-looking pane cleanly: with the stale candidate
        # correctly rejected this is a FIRST sighting, so nothing confirms, nothing is
        # applied, and the new turn's revert arm is still intact.
        backend.get_history.side_effect = None
        backend.get_history.return_value = "idle-looking pane"
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert sm._allow_processing_revert["t1"] is True

    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_real_chunk_during_the_seeding_read_rejects_the_candidate(
        self, mock_pm, mock_get_backend, mock_settings
    ):
        """Same straddling window as above, other boundary source: a real chunk through
        _process_chunk while the seeding capture is in flight. The chunk's candidate pop
        runs before the seeding write lands, so without the generation gate the
        pre-burst IDLE would be seeded after it and confirmable by the next quiet
        poll."""
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = self._probe_provider(TerminalStatus.IDLE)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        def chunk_then_return_history(*args, **kwargs):
            # The buffer-driven detection must keep reporting busy so only the
            # capture path's candidate bookkeeping is exercised.
            provider.get_status.return_value = TerminalStatus.PROCESSING
            sm._process_chunk("t1", "fresh spinner frame")
            provider.get_status.return_value = TerminalStatus.IDLE
            return "idle-looking pane"

        backend.get_history.side_effect = chunk_then_return_history

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert "t1" not in sm._pending_stale_capture

        # Quiet again; the next clean read is a FIRST sighting, never a confirmation.
        backend.get_history.side_effect = None
        backend.get_history.return_value = "idle-looking pane"
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_screen_provider_routes_through_get_status_from_screen(self, mock_pm, mock_get_backend):
        """A supports_screen_detection provider owns a detector calibrated for rendered
        viewport lines -- the fallback must feed the capture to THAT, never to the
        raw-stream get_status() (whose ordering heuristics invert on rendered frames)."""
        provider = MagicMock()
        provider.session_name = "s1"
        provider.window_name = "w1"
        provider.supports_screen_detection = True
        provider.get_status_from_screen.return_value = TerminalStatus.IDLE
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "line one\nline two\nline three"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        assert sm.get_status("t1") == TerminalStatus.PROCESSING  # 1st read: candidate
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.IDLE  # 2nd read: confirmed

        provider.get_status_from_screen.assert_called_with(["line one", "line two", "line three"])
        provider.get_status.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_unroutable_provider_fails_closed_busy_kiro_frame_never_latches_completed(
        self, mock_pm, mock_get_backend
    ):
        """The regression pin for the detector routing. kiro_cli sets neither
        supports_screen_detection nor supports_direct_status_probe: its raw-stream
        detector misreads a RENDERED busy frame as COMPLETED, because on screen the
        always-drawn composer placeholder sits physically below the working line and the
        credits line -- the opposite of the byte-stream ordering its checks were tuned
        against. Fed through the fallback, that deterministic misread would confirm
        itself (both reads see the same bytes), sticky-latch COMPLETED, disarm
        _allow_processing_revert, and block the agent's genuine PROCESSING for the rest
        of the turn. The fallback must therefore not consult a capture for this provider
        at all."""
        from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider

        # A plausible rendered pane of a BUSY kiro: finished previous turn (credits) with
        # the live working indicator, and the composer placeholder drawn at the bottom as
        # always.
        busy_pane = "\n".join(
            [
                "> summarize the repo layout",
                "",
                "────────────────────────────────",
                "The repository is organised into providers, services and backends.",
                "────────────────────────────────",
                "",
                "▸ Credits: 0.42 • Time: 12s",
                "",
                "⠧ Kiro is working... (esc to interrupt)",
                "",
                "Ask a question or describe a task ↵",
            ]
        )

        provider = KiroCliProvider("test1234", "s1", "w1", "developer")
        provider._initialized = True
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_native_status.return_value = None
        backend.get_history.return_value = busy_pane
        mock_get_backend.return_value = backend

        # Canary: the raw detector really does misread this rendered busy frame as
        # COMPLETED. If kiro's detector ever changes and this stops holding, the fixture
        # no longer exercises the hazard and needs refreshing.
        assert provider.get_status(busy_pane) == TerminalStatus.COMPLETED
        backend.get_history.reset_mock()

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        # Two eligible polls (rate limit reset in between): the fallback must not
        # capture, must not apply, and the terminal must still read PROCESSING.
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        backend.get_history.assert_not_called()
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        # The revert arm is untouched -- a later genuine ready detection from the real
        # pipeline is still free to land.
        assert sm._allow_processing_revert.get("t1") is None

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_stale_pending_candidate_expires_instead_of_confirming(self, mock_pm, mock_get_backend):
        """A pending candidate must be confirmed within STALE_PROCESSING_CONFIRM_TTL_S or
        dropped. Without the expiry, a candidate recorded long ago -- e.g. during a
        different phase of the same turn -- could be "confirmed" by one lone mid-repaint
        read much later, which is exactly the single-frame latch the confirm exists to
        prevent."""
        provider = self._probe_provider(TerminalStatus.IDLE)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "idle pane"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        assert sm.get_status("t1") == TerminalStatus.PROCESSING  # candidate recorded

        # Age the candidate past the TTL, as if the confirming read never arrived on time.
        pending_status, pending_ts, pending_gen = sm._pending_stale_capture["t1"]
        sm._pending_stale_capture["t1"] = (
            pending_status,
            pending_ts - (STALE_PROCESSING_CONFIRM_TTL_S + 0.5),
            pending_gen,
        )

        # The next matching read must NOT confirm the expired candidate -- it starts a
        # fresh one instead.
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING

        # The fresh candidate confirms normally on the read after that.
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_notify_input_sent_invalidates_pending_candidate(self, mock_pm, mock_get_backend):
        """A new turn invalidates whatever the pane showed before it: after
        notify_input_sent, one lone ready read must NOT be honored off the pre-turn
        candidate -- confirmation starts over."""
        provider = self._probe_provider(TerminalStatus.IDLE)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "idle pane"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        assert sm.get_status("t1") == TerminalStatus.PROCESSING  # candidate recorded

        # Turn boundary: new input goes to the terminal.
        sm.notify_input_sent("t1")

        # One post-input ready read is a FIRST sighting again, not a confirmation.
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_toctou_stale_capture_discarded_if_status_changed_meanwhile(
        self, mock_pm, mock_get_backend
    ):
        """The capture-pane read runs OUTSIDE the lock (a real subprocess call). If the
        real pipeline independently resolves the terminal to something else WHILE that
        read is in flight, the stale capture result must be discarded rather than applied
        over the fresher, real status."""
        provider = self._probe_provider(TerminalStatus.IDLE)
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_history.return_value = "idle pane"
        mock_get_backend.return_value = backend

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = self._quiet_since()

        # First read establishes the pending candidate.
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        sm._last_stale_capture_check["t1"] = None

        # Simulate the real pipeline resolving this terminal to ERROR WHILE the second,
        # confirming capture-pane read is "in flight" -- mutate _last_status from inside
        # the mocked backend call, which is where the real (slow, unlocked) subprocess
        # call happens.
        def mutate_then_return_history(*args, **kwargs):
            sm._last_status["t1"] = TerminalStatus.ERROR
            return "idle pane"

        backend.get_history.side_effect = mutate_then_return_history

        result = sm.get_status("t1")

        # The stale IDLE confirmation must be discarded, not applied over the real ERROR
        # that arrived while the capture-pane read was in flight.
        assert result == TerminalStatus.ERROR
        assert sm._last_status["t1"] == TerminalStatus.ERROR


class TestScreenDetection:
    """Rendered-screen detection should fail soft and keep monitoring alive."""

    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_kimi_private_dsr_invalid_model_frame_latches_error(self, mock_pm, mock_settings):
        """Regression for the live Kimi Code 2.1.1 invalid-model incident.

        The same output burst contains a DEC-private DSR query and an indented
        ``Error: Failed to start a session`` row. Before this fix pyte raised on
        the DSR before rendered-screen detection ran; even when replayed past
        that crash, Kimi's top-anchored error regex missed the indented row and
        the empty composer read as ready. Feed the whole shape through the real
        StatusMonitor ingestion path and pin the required terminal verdict.
        """

        from cli_agent_orchestrator.providers.kimi_cli import KimiCliProvider, KimiDialect

        provider = KimiCliProvider("t1", "s", "w")
        provider._dialect = KimiDialect.CODE
        mock_pm.get_provider.return_value = provider
        mock_settings.return_value = {"state_buffer_max": 32768}

        sm = StatusMonitor()
        sm._process_chunk(
            "t1",
            "\x1b[?6n"
            '   Error: Failed to start a session: Model "bad-model" is\r\n'
            " not configured in config.toml.\r\n"
            "╭────────────────────────────────────────────╮\r\n"
            "│ >                                          │\r\n"
            "╰────────────────────────────────────────────╯\r\n"
            "Never Ask  bad-model thinking  /tmp/project\r\n"
            "context: 0%\r\n",
        )

        assert sm._last_status["t1"] is TerminalStatus.ERROR

    def test_private_device_status_query_does_not_break_pyte_feed(self):
        """pyte 0.8.2 passes ``private=True`` to DSR handlers.

        Kimi Code 2.1.x emits ``CSI ? 6 n`` during ordinary TUI redraws. The
        stock ``pyte.Screen.report_device_status(mode)`` rejects that keyword,
        which used to abort the output chunk before StatusMonitor could
        schedule rendered-screen detection. CAO only needs a passive
        compositor, so the private query is ignored and the rest of the frame
        must still render.
        """

        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked(
                "t1",
                '\x1b[?6nError: Failed to start a session: Model "bad" is not configured.\r\n',
            )

        rendered, _ = sm._screen_lines("t1")
        assert rendered is not None
        assert any("Failed to start a session" in line for line in rendered)

    def test_multi_parameter_device_attributes_do_not_break_pyte_feed(self):
        """Passive composition ignores DA frames pyte 0.8.2 cannot dispatch."""

        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked(
                "t1",
                "\x1b[?1;2c\x1b[1;2cKimi frame survived\r\n",
            )

        rendered, _ = sm._screen_lines("t1")
        assert rendered is not None
        assert any("Kimi frame survived" in line for line in rendered)

    @pytest.mark.parametrize("reset", ["\x1b[;r", "\x1b[0;0r", "\x1b[r"])
    def test_scroll_region_reset_with_empty_params_restores_full_screen(self, reset):
        """``CSI ; r`` resets the scroll region to the full screen, as in xterm and tmux.

        pyte 0.8.2 parses the empty parameters as ``(0, 0)``, treats that as a
        one-row region, ignores it, and so keeps the previous region. A later
        cursor-down then stops at the old bottom margin. agy 1.5.0 ends its
        ready frame with ``CSI 1;46 r ... CSI ; r``, then ``CSI 46 d``,
        ``CSI 4 B`` and its "? for shortcuts" footer: with the stale margin,
        the footer landed on row 46 and the row-50 "esc to cancel" was never
        overwritten.
        """
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "\x1b[50;1Hstale footer")
            sm._feed_screen_locked(
                "t1", "\x1b[1;46r" + reset + "\x1b[46d\x1b[K\x1b[4B\rlive footer"
            )

        rendered, _ = sm._screen_lines("t1")
        assert rendered is not None
        assert rendered[49].startswith("live footer")
        assert rendered[45].strip() == ""

    @pytest.mark.parametrize("reset", ["\x1b[;r", "\x1b[0;0r", "\x1b[r"])
    def test_scroll_region_reset_homes_the_cursor(self, reset):
        """An accepted DECSTBM, including the reset, homes the cursor (VT-correct)."""
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "\x1b[1;46r\x1b[20;30H" + reset)
        screen = sm._screens["t1"][0]
        assert screen.margins is None
        assert (screen.cursor.y, screen.cursor.x) == (0, 0)

    def test_scroll_region_with_omitted_bottom_runs_to_the_last_line(self):
        """``CSI 5 ; r`` is rows 5..end, not a stale or one-row region."""
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "\x1b[1;46r\x1b[5;r")
        screen = sm._screens["t1"][0]
        assert (screen.margins.top, screen.margins.bottom) == (4, screen.lines - 1)

    def test_private_csi_r_is_ignored_not_raised(self):
        """``CSI ? Pm r`` (restore DEC private modes) must not break the feed."""
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "\x1b[1;46r\x1b[?1;46rframe survived\r\n")
        screen = sm._screens["t1"][0]
        assert (screen.margins.top, screen.margins.bottom) == (0, 45)
        rendered, _ = sm._screen_lines("t1")
        assert any("frame survived" in line for line in rendered)

    def test_scroll_region_with_real_bounds_still_clamps_cursor_down(self):
        """A non-degenerate DECSTBM keeps clamping CUD at its bottom margin."""
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "\x1b[1;46r\x1b[46d\x1b[4B\rclamped")

        rendered, _ = sm._screen_lines("t1")
        assert rendered is not None
        assert rendered[45].startswith("clamped")

    def test_hpa_moves_the_cursor_to_the_column(self):
        """HPA is ``CSI n ```; pyte 0.8.2 binds it to ``'`` and would drop it.

        agy sends ``CSI 3 ``` after a line feed in place of a carriage return.
        """
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "abcdef\n\x1b[3`XY")

        rendered, _ = sm._screen_lines("t1")
        assert rendered is not None
        assert rendered[0].rstrip() == "abcdef"
        assert rendered[1].rstrip() == "  XY"

    def test_hpa_without_a_parameter_goes_to_column_one(self):
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "abcdef\n\x1b[`Z")

        rendered, _ = sm._screen_lines("t1")
        assert rendered is not None
        assert rendered[1].rstrip() == "Z"

    def test_repeated_hpa_rows_do_not_wrap_and_drift_the_composite(self):
        """The drift: without HPA the column grows, the text wraps, rows go missing."""
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", ("\n\x1b[3`" + "x" * 150) * 4 + "\n\x1b[3`last")

        screen = sm._screens["t1"][0]
        rendered, _ = sm._screen_lines("t1")
        assert rendered is not None
        assert screen.cursor.y == 5
        assert [row.rstrip() for row in rendered[1:5]] == ["  " + "x" * 150] * 4
        assert rendered[5].rstrip() == "  last"

    def test_hpa_mapping_does_not_change_pyte_global_csi_table(self):
        import pyte

        before = dict(pyte.Stream.csi)
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "a\x1b[3`b")
        assert pyte.Stream.csi == before

    def test_hpa_mapping_survives_a_pyte_that_binds_hpa_itself(self, monkeypatch):
        """A later pyte that maps ``CSI n ``` itself must not break the mapping."""
        import pyte

        monkeypatch.setitem(pyte.Stream.csi, "`", "cursor_to_column")
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "abcdef\n\x1b[3`XY")

        rendered, _ = sm._screen_lines("t1")
        assert rendered is not None
        assert rendered[1].rstrip() == "  XY"

    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_render_error_falls_back_to_raw_buffer_detection(self, mock_pm):
        class BrokenScreen:
            @property
            def display(self):
                raise RuntimeError("torn pyte frame")

        provider = MagicMock()
        provider.get_status.return_value = TerminalStatus.IDLE
        mock_pm.get_provider.side_effect = AssertionError("provider should not be refetched")

        sm = StatusMonitor()
        sm._screens["t1"] = (BrokenScreen(), MagicMock())
        sm._buffers["t1"] = "raw buffer with idle footer"

        assert sm._detect_screen("t1", provider) == TerminalStatus.IDLE
        provider.get_status.assert_called_once_with("raw buffer with idle footer")
        mock_pm.get_provider.assert_not_called()


class _SequencedMonitor:
    """Drive _process_chunk with a scripted sequence of detected statuses.

    Patches provider get_status to pop from the script and the event bus to
    record published status events, so each test reads as: feed detections,
    assert latched status + published transitions.
    """

    def __init__(self, waiting_release_on_processing=None):
        self.sm = StatusMonitor()
        self.published = []
        self.waiting_release_on_processing = waiting_release_on_processing

    def _drive(self, status, action):
        provider = MagicMock()
        provider.get_status.return_value = status
        # These tests exercise the RAW detection path's latch logic. Pin
        # supports_screen_detection False so they are independent of the
        # CAO_PYTE_STATUS default (a bare MagicMock would be truthy and route
        # through the pyte screen path).
        provider.supports_screen_detection = False
        if self.waiting_release_on_processing is not None:
            provider.waiting_release_on_processing = self.waiting_release_on_processing
        bus = MagicMock()
        bus.publish.side_effect = lambda topic, data: self.published.append(data["status"])
        with (
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
            patch("cli_agent_orchestrator.services.status_monitor.bus", bus),
        ):
            mock_pm.get_provider.return_value = provider
            action()

    def feed(self, status):
        """One per-chunk read. The chunk has no frame markers, so it is not a settled read."""
        self._drive(status, lambda: self.sm._process_chunk("t1", "x"))

    def settle(self, status):
        """The quiescence re-detect (a settled read) of the current buffer."""
        self._drive(status, lambda: self.sm._on_raw_quiescent("t1"))

    def status(self):
        return self.sm._last_status.get("t1")


class TestStickyLatching:
    """Pin the sticky ready-status latch + notify_input_sent state machine."""

    def test_idle_to_processing_blocked_without_arm(self):
        m = _SequencedMonitor()
        m.feed(TerminalStatus.IDLE)
        m.feed(TerminalStatus.PROCESSING)  # eviction flap
        assert m.status() == TerminalStatus.IDLE
        assert m.published == ["idle"]

    def test_ready_to_unknown_blocked_without_arm(self):
        m = _SequencedMonitor()
        m.feed(TerminalStatus.COMPLETED)
        m.feed(TerminalStatus.UNKNOWN)
        assert m.status() == TerminalStatus.COMPLETED

    def test_completed_to_idle_blocked_without_arm(self):
        """Codex-style: user marker evicts before assistant bullet."""
        m = _SequencedMonitor()
        m.feed(TerminalStatus.COMPLETED)
        m.feed(TerminalStatus.IDLE)
        assert m.status() == TerminalStatus.COMPLETED

    def test_idle_to_completed_always_allowed(self):
        m = _SequencedMonitor()
        m.feed(TerminalStatus.IDLE)
        m.feed(TerminalStatus.COMPLETED)
        assert m.status() == TerminalStatus.COMPLETED

    def test_arm_allows_processing_then_reblocks(self):
        """The normal cycle: input → PROCESSING accepted → COMPLETED → flap blocked."""
        m = _SequencedMonitor()
        m.feed(TerminalStatus.IDLE)
        m.sm.notify_input_sent("t1")
        m.feed(TerminalStatus.PROCESSING)
        assert m.status() == TerminalStatus.PROCESSING
        m.feed(TerminalStatus.COMPLETED)
        m.feed(TerminalStatus.PROCESSING)  # post-completion eviction flap
        assert m.status() == TerminalStatus.COMPLETED

    def test_dispatch_can_publish_processing_before_first_tui_redraw(self):
        m = _SequencedMonitor()
        m.feed(TerminalStatus.COMPLETED)

        m.sm.notify_input_sent("t1", assume_processing=True)

        assert m.status() == TerminalStatus.PROCESSING
        assert m.sm._allow_processing_revert["t1"] is False

    def test_arm_survives_ready_to_ready_flap(self):
        """A large paste can evict the response markers BEFORE the agent
        starts working, flapping COMPLETED → IDLE. That flap must not consume
        the arm — otherwise the genuine PROCESSING that follows is blocked,
        the terminal reads IDLE while the agent is busy, and InboxService
        (which delivers on IDLE/COMPLETED) can paste a queued message into
        the middle of an active response."""
        m = _SequencedMonitor()
        m.feed(TerminalStatus.COMPLETED)
        m.sm.notify_input_sent("t1")
        m.feed(TerminalStatus.IDLE)  # paste evicted markers — flap
        assert m.status() == TerminalStatus.IDLE
        m.feed(TerminalStatus.PROCESSING)  # genuine cycle start
        assert m.status() == TerminalStatus.PROCESSING
        m.feed(TerminalStatus.COMPLETED)
        m.feed(TerminalStatus.PROCESSING)  # post-completion flap re-blocked
        assert m.status() == TerminalStatus.COMPLETED

    def test_arm_survives_waiting_user_answer_to_idle(self):
        """Answering a permission prompt (send_special_key arms the gate)
        can flap WAITING_USER_ANSWER → IDLE before the agent resumes."""
        m = _SequencedMonitor()
        m.feed(TerminalStatus.WAITING_USER_ANSWER)
        m.sm.notify_input_sent("t1")
        m.feed(TerminalStatus.IDLE)  # prompt cleared, redraw flap
        m.feed(TerminalStatus.PROCESSING)  # agent resumes the task
        assert m.status() == TerminalStatus.PROCESSING

    def test_opted_in_provider_releases_waiting_when_answered_in_the_pane(self):
        """The prompt was answered outside CAO (no notify_input_sent), and the agent resumed."""
        m = _SequencedMonitor(waiting_release_on_processing=True)
        m.feed(TerminalStatus.WAITING_USER_ANSWER)
        m.feed(TerminalStatus.PROCESSING)  # a per-chunk read may be mid-redraw: held
        assert m.status() == TerminalStatus.WAITING_USER_ANSWER
        m.settle(TerminalStatus.PROCESSING)  # the quiescence re-detect releases
        assert m.status() == TerminalStatus.PROCESSING
        assert m.published == ["waiting_user_answer", "processing"]
        m.feed(TerminalStatus.COMPLETED)
        m.feed(TerminalStatus.PROCESSING)  # post-completion flap still blocked
        assert m.status() == TerminalStatus.COMPLETED

    @pytest.mark.parametrize("opt_in", [None, False], ids=["unset", "false"])
    def test_provider_without_the_opt_in_keeps_waiting(self, opt_in):
        """Default: an unarmed PROCESSING may be an evicted dialog misread, so WAITING holds."""
        m = _SequencedMonitor(waiting_release_on_processing=opt_in)
        m.feed(TerminalStatus.WAITING_USER_ANSWER)
        m.feed(TerminalStatus.PROCESSING)
        assert m.status() == TerminalStatus.WAITING_USER_ANSWER

    def test_opted_in_release_ignores_unknown_and_is_one_shot(self):
        """UNKNOWN never overwrites WAITING; after an IDLE, an unarmed PROCESSING is blocked again."""
        m = _SequencedMonitor(waiting_release_on_processing=True)
        m.feed(TerminalStatus.WAITING_USER_ANSWER)
        m.feed(TerminalStatus.UNKNOWN)
        assert m.status() == TerminalStatus.WAITING_USER_ANSWER
        m.feed(TerminalStatus.IDLE)
        m.settle(TerminalStatus.PROCESSING)
        assert m.status() == TerminalStatus.IDLE

    def test_release_needs_a_settled_read(self):
        """A per-chunk PROCESSING that is not a complete frame is held; a settled one releases."""
        m = _SequencedMonitor(waiting_release_on_processing=True)
        m.feed(TerminalStatus.WAITING_USER_ANSWER)
        m.feed(TerminalStatus.PROCESSING)
        m.feed(TerminalStatus.PROCESSING)
        assert m.status() == TerminalStatus.WAITING_USER_ANSWER
        assert m.published == ["waiting_user_answer"]
        m.settle(TerminalStatus.PROCESSING)
        assert m.status() == TerminalStatus.PROCESSING

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("", False),
            ("plain text, no markers", False),
            ("\x1b[?2026hdraw\x1b[?2026l", True),
            ("\x1b[?2026hdraw\x1b[?2026l\x1b[3G\x1b[?25h", True),
            ("\x1b[?2026hdraw\x1b[?2026l\x1b[?2026hhalf a redraw", False),
            ("\x1b[?2026hhalf a redraw", False),
            ("tail of a frame\x1b[?2026l", True),
        ],
    )
    def test_ends_on_complete_frame(self, text, expected):
        from cli_agent_orchestrator.services.status_monitor import _ends_on_complete_frame

        assert _ends_on_complete_frame(text) is expected

    @pytest.mark.parametrize(
        "ready", [TerminalStatus.IDLE, TerminalStatus.COMPLETED, TerminalStatus.ERROR]
    )
    def test_opt_in_does_not_release_other_ready_statuses(self, ready):
        m = _SequencedMonitor(waiting_release_on_processing=True)
        m.feed(ready)
        m.settle(TerminalStatus.PROCESSING)
        assert m.status() == ready

    def test_opted_in_release_ignores_a_waiting_nothing_observed(self):
        """A WAITING with no pane stamp (published without evidence) is not released."""
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.WAITING_USER_ANSWER
        provider = MagicMock()
        provider.waiting_release_on_processing = True
        with patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm:
            mock_pm.get_provider.return_value = provider
            assert (
                sm._apply_detection_locked("t1", TerminalStatus.PROCESSING, settled=True) is False
            )
        assert sm._last_status["t1"] == TerminalStatus.WAITING_USER_ANSWER

    def test_opted_in_release_needs_a_waiting_newer_than_the_dispatch(self):
        """A WAITING read before the turn's dispatch does not count as this turn's dialog."""
        m = _SequencedMonitor(waiting_release_on_processing=True)
        m.feed(TerminalStatus.WAITING_USER_ANSWER)
        stamp = m.sm._waiting_generation["t1"]
        m.sm._dispatch_generation["t1"] = stamp
        m.settle(TerminalStatus.PROCESSING)
        assert m.status() == TerminalStatus.WAITING_USER_ANSWER
        m.sm._dispatch_generation["t1"] = stamp - 1
        assert m.sm._waiting_observed_this_turn_locked("t1") is True

    def test_provider_lookup_failure_keeps_waiting(self):
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.WAITING_USER_ANSWER
        with patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm:
            mock_pm.get_provider.side_effect = ValueError("terminal not found")
            assert (
                sm._apply_detection_locked("t1", TerminalStatus.PROCESSING, settled=True) is False
            )
        assert sm._last_status["t1"] == TerminalStatus.WAITING_USER_ANSWER

    def test_only_kiro_cli_opts_in(self):
        from cli_agent_orchestrator.providers.base import BaseProvider
        from cli_agent_orchestrator.providers.copilot_cli import CopilotCliProvider
        from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider

        assert BaseProvider.waiting_release_on_processing is False
        assert CopilotCliProvider.waiting_release_on_processing is False
        assert KiroCliProvider.waiting_release_on_processing is True

    def test_arm_consumed_by_init_style_upgrade(self):
        """non-ready → ready latch consumes the arm (CLI launch reaching its
        first idle prompt without a visible PROCESSING window)."""
        m = _SequencedMonitor()
        m.sm.notify_input_sent("t1")  # launch keystroke
        m.feed(TerminalStatus.IDLE)  # TUI ready
        m.feed(TerminalStatus.PROCESSING)  # redraw flap — must be blocked
        assert m.status() == TerminalStatus.IDLE

    def test_processing_consumes_arm_once(self):
        m = _SequencedMonitor()
        m.feed(TerminalStatus.IDLE)
        m.sm.notify_input_sent("t1")
        m.feed(TerminalStatus.PROCESSING)
        m.feed(TerminalStatus.IDLE)
        m.feed(TerminalStatus.PROCESSING)  # no new input — blocked
        assert m.status() == TerminalStatus.IDLE

    def test_reset_buffer_clears_arm(self):
        m = _SequencedMonitor()
        m.feed(TerminalStatus.IDLE)
        m.sm.notify_input_sent("t1")
        m.sm.reset_buffer("t1")
        m.feed(TerminalStatus.IDLE)
        m.feed(TerminalStatus.PROCESSING)  # arm gone — blocked
        assert m.status() == TerminalStatus.IDLE

    def test_clear_rolling_buffer_preserves_arm(self):
        """clear_rolling_buffer is byte-only — arm survives so the next
        IDLE→PROCESSING transition (after send_input) is honored.

        Regression guard for test_supervisor_assign_and_handoff: send_input
        must clear the rolling buffer to drop stale idle placeholders, but
        the arm must survive so the agent's PROCESSING signal isn't blocked
        by stickiness.
        """
        m = _SequencedMonitor()
        m.feed(TerminalStatus.IDLE)
        m.sm.notify_input_sent("t1")
        m.sm.clear_rolling_buffer("t1")
        # Arm and last-status preserved
        assert m.sm._allow_processing_revert.get("t1") is True
        assert m.sm._last_status.get("t1") == TerminalStatus.IDLE
        # PROCESSING transition honored (arm consumed on genuine PROCESSING)
        m.feed(TerminalStatus.PROCESSING)
        assert m.status() == TerminalStatus.PROCESSING

    def test_clear_terminal_clears_arm(self):
        m = _SequencedMonitor()
        m.feed(TerminalStatus.IDLE)
        m.sm.notify_input_sent("t1")
        m.sm.clear_terminal("t1")
        assert "t1" not in m.sm._allow_processing_revert

    def test_no_event_published_for_blocked_downgrade(self):
        """Blocked flaps must not publish status events — InboxService
        subscribes to them and a spurious ready event could double-deliver."""
        m = _SequencedMonitor()
        m.feed(TerminalStatus.COMPLETED)
        m.feed(TerminalStatus.PROCESSING)
        m.feed(TerminalStatus.UNKNOWN)
        m.feed(TerminalStatus.IDLE)
        assert m.published == ["completed"]

    def test_unknown_does_not_overwrite_known_processing(self):
        """UNKNOWN is 'no signal', not a state: a mid-turn UNKNOWN (e.g. the
        screen momentarily shows neither spinner nor prompt while a tool runs)
        must not downgrade a known PROCESSING. Observed live as a spurious
        processing→unknown→completed blip."""
        m = _SequencedMonitor()
        m.feed(TerminalStatus.IDLE)
        m.sm.notify_input_sent("t1")
        m.feed(TerminalStatus.PROCESSING)
        m.feed(TerminalStatus.UNKNOWN)
        assert m.status() == TerminalStatus.PROCESSING

    def test_armed_unknown_then_ready_rerender_keeps_processing(self):
        """Guards against a tempting-but-wrong "suppress UNKNOWN only when not
        armed" change (so an armed new turn could clear a stale ready status).

        If an armed terminal's rising-edge frame reads UNKNOWN (a torn paste
        frame) and then re-renders the PRIOR turn's COMPLETED before the new
        spinner draws, letting that UNKNOWN through would make the
        UNKNOWN->COMPLETED bounce a non-ready->ready upgrade that CONSUMES the
        revert arm. The genuine PROCESSING that follows would then be latch-
        blocked, stranding the terminal at COMPLETED for the whole busy turn —
        and InboxService (delivers on IDLE/COMPLETED) would paste into a working
        agent. Suppressing UNKNOWN unconditionally keeps the arm intact so the
        real PROCESSING wins."""
        m = _SequencedMonitor()
        m.feed(TerminalStatus.COMPLETED)
        m.sm.notify_input_sent("t1")
        m.feed(TerminalStatus.UNKNOWN)  # torn rising-edge frame after the paste
        m.feed(TerminalStatus.COMPLETED)  # prior turn re-rendered at quiescence
        m.feed(TerminalStatus.PROCESSING)  # genuine new-turn processing
        assert m.status() == TerminalStatus.PROCESSING
        assert m.published == ["completed", "processing"]

    def test_initial_unknown_is_published(self):
        """The first detection (last is None) may legitimately be UNKNOWN —
        e.g. a freshly created terminal before any marker renders."""
        m = _SequencedMonitor()
        m.feed(TerminalStatus.UNKNOWN)
        assert m.status() == TerminalStatus.UNKNOWN
        assert m.published == ["unknown"]


class TestQuiescenceTimerCancel:
    """The pyte quiescence timer is an asyncio.TimerHandle owned by the
    StatusMonitor's loop. clear_terminal/reset_buffer can run off that loop
    thread (cleanup_old_data is dispatched via asyncio.to_thread), and
    TimerHandle.cancel() is not thread-safe, so the cancel must be marshaled
    onto the owning loop, never called directly cross-thread."""

    def test_cancel_marshaled_when_off_loop_thread(self):
        sm = StatusMonitor()
        loop = MagicMock()
        sm._loop = loop
        handle = MagicMock()
        sm._quiesce_handle["t1"] = handle

        # clear_terminal from a worker thread (which has no running loop).
        t = threading.Thread(target=sm.clear_terminal, args=("t1",))
        t.start()
        t.join()

        handle.cancel.assert_not_called()
        loop.call_soon_threadsafe.assert_called_once_with(handle.cancel)

    def test_reset_buffer_cancel_marshaled_when_off_loop_thread(self):
        sm = StatusMonitor()
        loop = MagicMock()
        sm._loop = loop
        handle = MagicMock()
        sm._quiesce_handle["t1"] = handle

        t = threading.Thread(target=sm.reset_buffer, args=("t1",))
        t.start()
        t.join()

        handle.cancel.assert_not_called()
        loop.call_soon_threadsafe.assert_called_once_with(handle.cancel)

    def test_cancel_direct_when_no_loop_captured(self):
        """Offline/unit path (no loop ever scheduled a timer): a direct cancel
        is correct because there is no foreign loop to race."""
        sm = StatusMonitor()
        handle = MagicMock()
        sm._quiesce_handle["t1"] = handle
        sm.clear_terminal("t1")  # sm._loop is None
        handle.cancel.assert_called_once()

    def test_no_handle_is_a_noop(self):
        sm = StatusMonitor()
        sm._loop = MagicMock()
        # No timer scheduled for this terminal — must not blow up.
        sm.clear_terminal("missing")
        sm._loop.call_soon_threadsafe.assert_not_called()


class TestRawDebounceArmedDetection:
    """Regression: raw debounce must detect PROCESSING on later chunks while armed."""

    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_armed_ready_detects_processing_on_second_chunk(self, mock_get_backend, mock_pm):
        """When terminal is IDLE (armed), chunk 1 is UNKNOWN, chunk 2 has PROCESSING
        marker — PROCESSING must be detected immediately, not deferred to quiescence."""
        mock_get_backend.return_value = _backend(event_inbox=False)
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider

        sm = StatusMonitor()
        # Simulate terminal already at IDLE (armed state)
        sm._last_status["t1"] = TerminalStatus.IDLE
        sm._allow_processing_revert["t1"] = True

        # Mock _detect_status: first call returns UNKNOWN, second returns PROCESSING
        detect_results = iter([TerminalStatus.UNKNOWN, TerminalStatus.PROCESSING])
        sm._detect_status = lambda tid, buf: next(detect_results)

        # Chunk 1: UNKNOWN — should still attempt detection (terminal is ready)
        sm._process_chunk("t1", "neutral output")
        # Chunk 2: PROCESSING — must detect immediately, not wait for quiescence
        sm._process_chunk("t1", "● Working on task...")

        assert sm._last_status["t1"] == TerminalStatus.PROCESSING


class TestRawDetectionGeneration:
    @pytest.mark.parametrize(
        "detected", [TerminalStatus.PROCESSING, TerminalStatus.WAITING_USER_ANSWER]
    )
    @pytest.mark.parametrize("has_loop", [False, True])
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_pre_input_verdict_does_not_stamp_new_generation(
        self, mock_pm, mock_settings, has_loop, detected
    ):
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm = StatusMonitor()
        if has_loop:
            sm._loop = MagicMock()
        started = threading.Event()
        resume = threading.Event()

        def detect(_terminal_id, _buffer):
            started.set()
            assert resume.wait(timeout=5)
            return detected

        with patch.object(sm, "_detect_status", side_effect=detect):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(sm._process_chunk, "t1", "old pane")
                try:
                    assert started.wait(timeout=5)
                    previous_generation = sm._capture_generation["t1"]
                    sm.notify_input_sent("t1")
                    assert sm._capture_generation["t1"] == previous_generation + 1
                finally:
                    resume.set()
                future.result(timeout=5)

        assert sm._last_status.get("t1", TerminalStatus.UNKNOWN) == TerminalStatus.UNKNOWN
        assert "t1" not in sm._waiting_generation
        assert "t1" not in sm._processing_generation


class TestGetScreenDisplay:
    """The public screen read the fifo liveness probe uses. None and [] from
    _screen_lines (render failed / no screen yet) both collapse to None — for
    a caller asking "is there a rendered screen to compare against", both
    mean no."""

    def test_none_when_no_screen_yet(self):
        sm = StatusMonitor()
        assert sm._screens.get("t1") is None
        assert sm.get_screen_display("t1") is None

    def test_none_when_render_fails(self):
        sm = StatusMonitor()

        class _BrokenDisplay:
            @property
            def display(self):
                raise RuntimeError("pyte mid-redraw")

        sm._screens["t1"] = (_BrokenDisplay(), None)
        assert sm.get_screen_display("t1") is None

    def test_none_when_screen_is_all_blank(self):
        sm = StatusMonitor()
        sm._screens["t1"] = (type("_Blank", (), {"display": [" " * 80] * 200})(), None)
        assert sm.get_screen_display("t1") is None

    def test_screen_text_when_screen_exists(self):
        sm = StatusMonitor()
        with sm._lock:
            sm._feed_screen_locked("t1", "hello\r\nworld")
        text = sm.get_screen_display("t1")
        assert text is not None
        assert "hello" in text and "world" in text


class TestProcessChunkBufferTruncation:
    """_process_chunk truncates the rolling buffer to the live
    state_buffer_max server setting, not a fixed constant."""

    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_truncates_to_configured_state_buffer_max(
        self, mock_get_backend, mock_pm, mock_get_settings
    ):
        mock_get_backend.return_value = _backend(event_inbox=False)
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        mock_get_settings.return_value = {"state_buffer_max": 10}

        sm = StatusMonitor()
        sm._detect_status = lambda tid, buf: TerminalStatus.UNKNOWN

        sm._process_chunk("t1", "0123456789ABCDEF")  # 16 bytes, cap is 10

        assert sm.get_buffer("t1") == "6789ABCDEF"

    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_marker_evicted_at_small_cap_survives_at_larger_cap(
        self, mock_get_backend, mock_pm, mock_get_settings
    ):
        """Same real mechanism the live rig test proved end-to-end: a marker
        near the start of a chunk is evicted once enough trailing bytes
        follow it past the configured cap, and survives when the cap is
        raised — driven here purely by the configured setting, not a
        hardcoded 8192."""
        mock_get_backend.return_value = _backend(event_inbox=False)
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider

        payload = "MARKER" + "x" * 20  # 26 bytes total, marker is the first 6

        mock_get_settings.return_value = {"state_buffer_max": 10}
        sm_small = StatusMonitor()
        sm_small._detect_status = lambda tid, buf: TerminalStatus.UNKNOWN
        sm_small._process_chunk("t1", payload)
        assert "MARKER" not in sm_small.get_buffer("t1")

        mock_get_settings.return_value = {"state_buffer_max": 32768}
        sm_large = StatusMonitor()
        sm_large._detect_status = lambda tid, buf: TerminalStatus.UNKNOWN
        sm_large._process_chunk("t1", payload)
        assert "MARKER" in sm_large.get_buffer("t1")


class TestMidBurstProcessingProbe:
    """A TUI that redraws its spinner every second never goes quiescent, so the
    edge-only screen path saw IDLE for a whole busy turn (codex 0.153, live
    2026-09-08). While bursting, an opted-in provider's non-mutating
    ``probe_processing_from_screen()`` is asked at most every
    PYTE_MIDBURST_PROBE_S, and only a True answer is applied."""

    def _bursting_monitor(self, screen_lines=("• Working (3s • esc to interrupt)",)):
        sm = StatusMonitor()
        sm._loop = MagicMock()  # a loop exists -> edge-debounced path, not inline
        sm._arm_quiesce_timer = lambda *a, **k: None
        sm._cancel_quiesce_handle = lambda *a, **k: None
        # A real pyte screen holding the frame, so a probe reads it through the
        # same render path production uses rather than a stubbed accessor.
        with sm._lock:
            sm._feed_screen_locked("t1", "\r\n".join(screen_lines))
        sm._last_status["t1"] = TerminalStatus.IDLE
        sm._allow_processing_revert["t1"] = True
        return sm

    def _probing_provider(self, answers):
        provider = MagicMock()
        provider.supports_screen_detection = True
        provider.supports_midburst_processing_probe = True
        provider.probe_processing_from_screen.side_effect = list(answers)
        return provider

    def test_processing_seen_mid_burst_is_applied(self):
        sm = self._bursting_monitor()
        provider = self._probing_provider([True])
        sm._detect_screen = lambda tid, prov: TerminalStatus.IDLE  # rising edge: old ready box

        sm._schedule_screen_detection("t1", provider)
        assert sm._last_status["t1"] == TerminalStatus.IDLE
        sm._schedule_screen_detection("t1", provider)  # mid-burst probe: spinner visible
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING

    def test_probe_is_rate_limited_and_never_applies_ready(self, monkeypatch):
        # The window is real time.monotonic(): on a loaded runner (pytest-xdist,
        # #1408) more than the default 1.0 s passed between two calls and the
        # third call probed again. Widen the module's own constant so "within
        # the window" holds by construction, not by scheduling.
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.status_monitor.PYTE_MIDBURST_PROBE_S", 3600.0
        )
        sm = self._bursting_monitor()
        # False == "this half-drawn frame does not show work", e.g. a frame
        # caught mid-repaint that still parses as the previous response box.
        provider = self._probing_provider([False, False])
        sm._detect_screen = lambda tid, prov: TerminalStatus.IDLE

        sm._schedule_screen_detection("t1", provider)  # rising edge
        sm._schedule_screen_detection("t1", provider)  # first mid-burst probe
        sm._schedule_screen_detection("t1", provider)  # within the window: no probe
        assert provider.probe_processing_from_screen.call_count == 1
        assert sm._last_status["t1"] == TerminalStatus.IDLE

    def test_no_probe_once_processing(self):
        sm = self._bursting_monitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        # PROCESSING observed in THIS turn, which is what the skip means (#814):
        # a stamp newer than the dispatch generation. In production the turn's
        # own chunk advances the capture generation and _apply_detection stamps
        # it alongside the status; only the optimistic dispatch latch leaves the
        # stamp behind.
        sm._capture_generation["t1"] = 1  # the turn's first chunk landed
        sm._processing_generation["t1"] = 1
        provider = self._probing_provider([True])
        sm._bursting["t1"] = True
        sm._schedule_screen_detection("t1", provider)
        assert provider.probe_processing_from_screen.call_count == 0

    def test_provider_without_opt_in_is_never_probed(self):
        """Fail closed, like supports_screen_detection and
        supports_direct_status_probe: no flag, no mid-burst probe."""
        sm = self._bursting_monitor()
        provider = MagicMock()
        provider.supports_screen_detection = True
        provider.supports_midburst_processing_probe = False
        detector_calls = []
        sm._detect_screen = lambda tid, prov: detector_calls.append(tid) or TerminalStatus.IDLE

        sm._bursting["t1"] = True
        sm._schedule_screen_detection("t1", provider)
        assert provider.probe_processing_from_screen.call_count == 0
        assert detector_calls == []  # and the full detector is not run either
        assert sm._last_status["t1"] == TerminalStatus.IDLE

    def test_mid_burst_probe_leaves_a_stateful_provider_untouched(self):
        """A discarded verdict does not undo what a detector did to reach it.

        minimax_code opts into screen detection and commits turn bookkeeping
        inside get_status (``_last_completion_identity`` /
        ``_last_completion_buffer_epoch``, clearing ``_awaiting_turn``). Running
        it against a mid-redraw frame — here turn A's retained response with its
        user row momentarily erased, which changes the completion fingerprint —
        makes that frame look like a NEW completion. Even with the COMPLETED
        verdict thrown away, the bookkeeping would stick and the next settled
        frame would report turn B complete on turn A's output. minimax does not
        set supports_midburst_processing_probe, so the probe never asks it.
        """
        from pathlib import Path

        from cli_agent_orchestrator.providers.minimax_code import MiniMaxCodeProvider

        fixture = (
            Path(__file__).resolve().parents[1]
            / "providers"
            / "fixtures"
            / "minimax_code_completed.txt"
        ).read_text(encoding="utf-8")
        provider = MiniMaxCodeProvider(
            terminal_id="t1", session_name="s", window_name="w", agent_profile=None
        )
        assert provider.get_status(fixture) == TerminalStatus.IDLE  # turn A settles
        provider.notify_status_buffer_reset(1)
        provider.mark_input_received()  # turn B armed
        provider._last_dispatch_time = 0
        assert provider._awaiting_turn is True

        mid_redraw = [line for line in fixture.splitlines() if not line.startswith("› Explain")]
        sm = self._bursting_monitor(screen_lines=mid_redraw)
        before = dict(vars(provider))

        sm._bursting["t1"] = True
        sm._schedule_screen_detection("t1", provider)

        assert vars(provider) == before
        assert provider._awaiting_turn is True
        # The settled frame still reads IDLE: turn B is still pending, which is
        # the base behavior. (Feeding the same mid-redraw frame to the detector
        # would have returned COMPLETED and cleared _awaiting_turn.)
        assert provider.get_status_from_screen(fixture.splitlines()) == TerminalStatus.IDLE
        assert provider._awaiting_turn is True

    def test_codex_spinner_frame_probes_processing_without_mutating(self):
        """The regression this fix exists for, through the real provider."""
        from cli_agent_orchestrator.providers.codex import CodexProvider

        provider = CodexProvider(
            terminal_id="t1", session_name="s", window_name="w", agent_profile=None
        )
        assert provider.supports_midburst_processing_probe is True
        working = [
            "› Improve documentation in @filename",
            "• Working (3s • esc to interrupt)",
            "",
            "  gpt-5.6-terra high · /tmp/project",
        ]
        before = dict(vars(provider))
        assert provider.probe_processing_from_screen(working) is True
        assert vars(provider) == before  # the predicate is an observation only

        idle = [
            "› Improve documentation in @filename",
            "",
            "  gpt-5.6-terra high · /tmp/project",
        ]
        assert provider.probe_processing_from_screen(idle) is False

        sm = self._bursting_monitor(screen_lines=working)
        sm._bursting["t1"] = True
        sm._schedule_screen_detection("t1", provider)
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING

    def test_erased_composer_is_not_work_evidence_and_the_real_spinner_still_lands(self):
        """A partial redraw must not spend the dispatch arm.

        `CodexProvider.get_status` answers PROCESSING for two different reasons:
        a detected spinner, and a catch-all for a frame with no idle composer at
        the bottom. The second is right for settled detection and wrong for a
        mid-burst probe: erasing the composer while the previous response is
        still on screen carries no evidence of new work. Taken as busy it
        consumes the arm `notify_input_sent` set, the restored old completion
        then latches, and the genuine spinner that follows is refused by the
        sticky-ready rule — the terminal reads COMPLETED for the whole new turn.
        """
        from cli_agent_orchestrator.providers.codex import CodexProvider

        provider = CodexProvider(
            terminal_id="t1", session_name="s", window_name="w", agent_profile=None
        )
        old_response = [
            "› Explain the result",
            "• The integration is complete.",
            "",
            "  gpt-5.6-terra high · /tmp/project",
        ]
        erased_composer = ["• The integration is complete."]
        real_spinner = [
            "› Explain the result",
            "• Working (3s • esc to interrupt)",
            "",
            "  gpt-5.6-terra high · /tmp/project",
        ]

        # The frame with no composer and no spinner is exactly the one the full
        # detector calls PROCESSING through its fallback.
        assert provider.get_status_from_screen(erased_composer) == TerminalStatus.PROCESSING
        assert provider.probe_processing_from_screen(erased_composer) is False

        sm = self._bursting_monitor(screen_lines=erased_composer)
        sm._last_status["t1"] = TerminalStatus.COMPLETED  # previous turn
        sm.notify_input_sent("t1")  # new turn dispatched: arm the transition
        sm._bursting["t1"] = True

        sm._schedule_screen_detection("t1", provider)  # probe the erased frame
        assert sm._last_status["t1"] == TerminalStatus.COMPLETED
        assert sm._allow_processing_revert["t1"] is True  # the arm survives

        # The old completion is redrawn and settles; still armed, still COMPLETED.
        with sm._lock:
            sm._screens.pop("t1", None)
            sm._feed_screen_locked("t1", "\r\n".join(old_response))
        # Quiescence with no event loop detects inline, the same call
        # _on_screen_quiescent makes on its worker thread.
        sm._loop = None
        sm._on_screen_quiescent("t1", provider)
        sm._loop = MagicMock()
        assert sm._last_status["t1"] == TerminalStatus.COMPLETED
        assert sm._allow_processing_revert["t1"] is True

        # The genuine spinner appears mid-burst and must be honoured.
        with sm._lock:
            sm._screens.pop("t1", None)
            sm._feed_screen_locked("t1", "\r\n".join(real_spinner))
            sm._midburst_probe_at.pop("t1", None)
        sm._bursting["t1"] = True
        sm._schedule_screen_detection("t1", provider)
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING

    def test_dispatch_latched_processing_is_still_probed(self):
        """#814: ``assume_processing_on_dispatch`` must not disable the probe.

        ``notify_input_sent(assume_processing=True)`` publishes PROCESSING
        before the paste, deliberately WITHOUT evidence
        (``processing_evidence=False``), so ``_processing_generation`` stays
        behind the turn's ``_capture_generation``. Keyed on the status field
        alone, the mid-burst probe then saw "already PROCESSING" and returned
        for the whole window it exists to cover — the busy turn whose TUI never
        goes quiet. The spinner the probe sees is this turn's observation, and
        that stamp is what lets the probe and the raw-path debounce stop looking
        (``_processing_observed_this_turn_locked``). It feeds nothing else today:
        the stale-PROCESSING capture gate reads the same stamp, but only for
        providers that opt into that recovery, and none of those is probed.
        """
        sm = self._bursting_monitor()
        provider = self._probing_provider([True])
        sm._detect_screen = lambda tid, prov: TerminalStatus.IDLE

        sm._last_status["t1"] = TerminalStatus.COMPLETED  # previous turn
        sm.notify_input_sent("t1", assume_processing=True)
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        generation = sm._capture_generation["t1"]
        # The optimistic latch is not evidence for this generation.
        assert sm._processing_generation.get("t1") != generation

        sm._bursting["t1"] = True
        sm._schedule_screen_detection("t1", provider)

        assert provider.probe_processing_from_screen.call_count == 1
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        # The spinner the probe saw is real evidence: the turn is now recorded
        # as observed working in its own generation.
        assert sm._processing_generation.get("t1") == generation

    def test_evidence_backed_processing_is_not_reprobed(self):
        """Once PROCESSING is observed in THIS turn the probe adds nothing.

        The narrowing in #814 only distinguishes the optimistic dispatch latch
        from observed PROCESSING; it does not make the probe run against a
        terminal the edges already proved busy. "This turn" means from the
        turn's own output: the stamp has to be newer than the generation
        recorded at dispatch (see TestLatchSkipsThroughProcessChunk).
        """
        sm = self._bursting_monitor()
        provider = self._probing_provider([True])

        sm.notify_input_sent("t1")
        with sm._lock:
            sm._capture_generation["t1"] += 1  # the turn's first chunk landed
        sm._apply_detection("t1", TerminalStatus.PROCESSING)  # real evidence from it
        assert sm._processing_generation["t1"] > sm._dispatch_generation["t1"]

        sm._bursting["t1"] = True
        sm._schedule_screen_detection("t1", provider)
        assert provider.probe_processing_from_screen.call_count == 0

    def test_in_flight_probe_does_not_credit_a_newer_dispatch(self):
        """#814 follow-up: the probe snapshots a generation for the skip check
        but applied its verdict without pinning it, so a dispatch that lands
        while the provider call is in flight (outside the lock) could have
        turn N's stale frame stamp turn N+1 as observed-working.
        """
        sm = self._bursting_monitor()
        sm._last_status["t1"] = TerminalStatus.COMPLETED
        sm.notify_input_sent("t1", assume_processing=True)  # turn 1 dispatched
        turn_1_generation = sm._capture_generation["t1"]
        sm._bursting["t1"] = True

        def answer_and_redispatch(_lines):
            # Simulates a concurrent re-dispatch for turn 2 while turn 1's
            # probe is in flight.
            sm.notify_input_sent("t1", assume_processing=True)
            return True

        provider = MagicMock()
        provider.supports_screen_detection = True
        provider.supports_midburst_processing_probe = True
        provider.probe_processing_from_screen.side_effect = answer_and_redispatch

        sm._schedule_screen_detection("t1", provider)

        turn_2_generation = sm._capture_generation["t1"]
        assert turn_2_generation != turn_1_generation
        # Turn 1's stale verdict must not be credited to turn 2's generation.
        assert sm._processing_generation.get("t1") != turn_2_generation

    def test_dispatch_clears_the_previous_turns_probe_throttle(self):
        """#814 follow-up: ``notify_input_sent`` bumped the capture generation
        but left ``_midburst_probe_at`` in place, so the previous turn's
        throttle could swallow the new turn's first probe opportunity.
        """
        sm = self._bursting_monitor()
        sm._midburst_probe_at["t1"] = time.monotonic()  # previous turn just probed

        sm.notify_input_sent("t1", assume_processing=True)
        assert "t1" not in sm._midburst_probe_at

        provider = self._probing_provider([True])
        sm._bursting["t1"] = True
        sm._schedule_screen_detection("t1", provider)
        assert provider.probe_processing_from_screen.call_count == 1


class TestLatchSkipsThroughProcessChunk:
    """#814 through the production path: chunks enter via ``_process_chunk``.

    Every chunk advances ``_capture_generation``, so a skip keyed on "the
    PROCESSING stamp equals the current generation" can only be true in the same
    chunk that stamped it -- never on the next one. Mid-burst the two values
    always differ and the skip is dead: the probe runs every
    PYTE_MIDBURST_PROBE_S for the whole busy turn (review of PR #998). The unit
    that stays constant across a turn is the dispatch, so "already observed
    working" must be keyed on the stamp being newer than the turn's dispatch
    generation. These tests drive the same chunk sequence production does and
    would not have passed with the per-chunk key.
    """

    @staticmethod
    def _screen_monitor(rising_edge_verdict):
        sm = StatusMonitor()
        sm._loop = MagicMock()  # a loop exists -> edge-debounced path, as in production
        sm._arm_quiesce_timer = lambda *a, **k: None
        sm._cancel_quiesce_handle = lambda *a, **k: None
        sm._detect_screen = lambda tid, prov: rising_edge_verdict
        provider = MagicMock()
        provider.supports_screen_detection = True
        provider.supports_midburst_processing_probe = True
        provider.probe_processing_from_screen.return_value = True
        return sm, provider

    @staticmethod
    def _raw_monitor(verdicts):
        sm = StatusMonitor()
        sm._loop = MagicMock()
        sm._arm_quiesce_timer = lambda *a, **k: None
        sm._cancel_quiesce_handle = lambda *a, **k: None
        calls = []

        def detect(tid, buf):
            calls.append(buf)
            return verdicts[len(calls) - 1]

        sm._detect_status = detect
        provider = MagicMock()
        provider.supports_screen_detection = False
        return sm, provider, calls

    @staticmethod
    def _chunk(sm, provider, text):
        with (
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as mock_pm,
            patch(
                "cli_agent_orchestrator.services.status_monitor.get_server_settings",
                return_value={"state_buffer_max": 50000},
            ),
            patch("cli_agent_orchestrator.services.status_monitor.bus", MagicMock()),
        ):
            mock_pm.get_provider.return_value = provider
            sm._process_chunk("t1", text)

    def test_no_reprobe_after_evidence_through_process_chunk(self):
        """Evidence on the rising edge: no probe for the rest of the turn."""
        sm, provider = self._screen_monitor(TerminalStatus.PROCESSING)
        sm._last_status["t1"] = TerminalStatus.COMPLETED
        sm.notify_input_sent("t1", assume_processing=True)
        self._chunk(sm, provider, "\x1b[H• Working (0s)")  # rising edge: evidence stamped
        assert sm._processing_generation.get("t1") is not None
        for i in range(3):
            sm._midburst_probe_at.pop("t1", None)  # > PYTE_MIDBURST_PROBE_S between chunks
            self._chunk(sm, provider, f"\x1b[H• Working ({i}s)")
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert provider.probe_processing_from_screen.call_count == 0

    def test_dispatch_latch_without_evidence_is_probed_once_then_skipped(self):
        """The #814 window: latched without evidence, the probe runs -- once."""
        sm, provider = self._screen_monitor(TerminalStatus.UNKNOWN)  # torn rising-edge frame
        sm._last_status["t1"] = TerminalStatus.COMPLETED
        sm.notify_input_sent("t1", assume_processing=True)
        self._chunk(sm, provider, "\x1b[H(torn frame)")
        assert sm._processing_generation.get("t1") is None
        self._chunk(sm, provider, "\x1b[H• Working (0s)")  # #814: the probe must run
        assert provider.probe_processing_from_screen.call_count == 1
        assert sm._processing_generation.get("t1") is not None
        sm._midburst_probe_at.pop("t1", None)
        self._chunk(sm, provider, "\x1b[H• Working (1s)")  # evidence earned: skip
        assert provider.probe_processing_from_screen.call_count == 1

    def test_evidence_from_before_this_turns_output_does_not_suppress_the_probe(self):
        """A stamp AT the dispatch generation predates every chunk of the turn.

        Only the quiescence timer can stamp there: it fires after the dispatch
        but reads the frame the previous turn left. That is the previous turn's
        spinner, not this one's, so the probe must still run -- the same
        "previous turn's PROCESSING credited to this turn" class as #814.
        """
        sm, provider = self._screen_monitor(TerminalStatus.UNKNOWN)
        sm._last_status["t1"] = TerminalStatus.PROCESSING  # previous turn still working
        sm.notify_input_sent("t1", assume_processing=True)
        dispatch_generation = sm._capture_generation["t1"]
        sm._apply_detection("t1", TerminalStatus.PROCESSING)  # quiescence, pre-output frame
        assert sm._processing_generation["t1"] == dispatch_generation
        self._chunk(sm, provider, "\x1b[H(torn frame)")  # rising edge: no evidence
        self._chunk(sm, provider, "\x1b[H• Working (0s)")
        assert provider.probe_processing_from_screen.call_count == 1

    def test_raw_path_under_dispatch_latch_keeps_detecting_until_evidence(self):
        """The raw path has the same skip: once the status field reads
        PROCESSING it stops per-chunk detection until quiescence. Under the
        dispatch latch the field reads PROCESSING before any evidence, so the
        turn's genuine PROCESSING marker was never looked at (review of #998).
        """
        sm, provider, calls = self._raw_monitor(
            [TerminalStatus.UNKNOWN, TerminalStatus.PROCESSING, TerminalStatus.PROCESSING]
        )
        sm._last_status["t1"] = TerminalStatus.COMPLETED
        sm.notify_input_sent("t1", assume_processing=True)
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING  # latched, unobserved
        self._chunk(sm, provider, "echo of the paste")  # rising edge: UNKNOWN
        assert len(calls) == 1
        self._chunk(sm, provider, "● Working on task...")  # mid-burst: must still detect
        assert len(calls) == 2, "latched-but-unobserved PROCESSING must not debounce"
        assert sm._processing_generation["t1"] == sm._capture_generation["t1"]
        self._chunk(sm, provider, "● Working on task... (1s)")  # observed: debounce
        assert len(calls) == 2


class TestOutputGenerationIsOutputOnly:
    """PR #566: the delivery-confirmation gate needs a counter only OUTPUT can move.

    ``_capture_generation`` must advance on ``notify_input_sent`` too (a new turn
    invalidates in-flight capture verdicts), so it cannot serve: a redelivery's own
    arm would satisfy "output arrived since dispatch" on a still-cached COMPLETED.
    ``output_generation()`` therefore exposes a separate counter that only
    ``_process_chunk`` bumps.
    """

    def test_unknown_terminal_reads_zero(self):
        assert StatusMonitor().output_generation("never-seen") == 0

    def test_arming_a_turn_does_not_advance_it(self):
        sm = StatusMonitor()
        sm.notify_input_sent("t1")
        sm.notify_input_sent("t1", assume_processing=False)
        assert sm.output_generation("t1") == 0, (
            "notify_input_sent moved the output generation: a redelivery's own arm would "
            "now pass for post-dispatch output and confirm a stale COMPLETED"
        )
        # The capture generation, by contrast, MUST have moved -- that is its job.
        assert sm._capture_generation["t1"] == 2

    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_each_real_chunk_advances_it_by_one(self, mock_pm, mock_settings):
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.get_status.return_value = TerminalStatus.PROCESSING
        mock_pm.get_provider.return_value = provider

        sm = StatusMonitor()
        sm.notify_input_sent("t1")  # dispatch: arms, does not count
        boundary = sm.output_generation("t1")
        for chunk in ("thinking ", "done.\n", "> "):
            sm._process_chunk("t1", chunk)

        assert sm.output_generation("t1") == boundary + 3
        # Interleaving another arm (a redelivery) still adds nothing.
        sm.notify_input_sent("t1")
        assert sm.output_generation("t1") == boundary + 3

    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_forgetting_a_terminal_resets_it(self, mock_pm, mock_settings):
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.get_status.return_value = TerminalStatus.PROCESSING
        mock_pm.get_provider.return_value = provider

        sm = StatusMonitor()
        sm._process_chunk("t1", "x")
        assert sm.output_generation("t1") == 1
        sm.reset_buffer("t1")
        assert sm.output_generation("t1") == 0
        sm._process_chunk("t1", "y")
        sm.clear_terminal("t1")
        assert sm.output_generation("t1") == 0


class TestStatusObservationIsStampedWhenEarned:
    """PR #566 round 9: a status VALUE cannot say when it was earned, so the monitor
    stamps each applied status with the output generation it was computed from and
    ``status_observation`` returns the pair. Delivery confirmation compares that
    stamp (not the live counter) with the dispatch boundary.
    """

    @staticmethod
    def _tmux_backend():
        backend = MagicMock()
        backend.supports_event_inbox.return_value = False
        return backend

    def test_unknown_terminal_observes_unknown_at_generation_zero(self):
        with patch(
            "cli_agent_orchestrator.backends.registry.get_backend",
            return_value=self._tmux_backend(),
        ):
            observation = StatusMonitor().status_observation("never-seen")
        assert observation.status == TerminalStatus.UNKNOWN
        assert observation.output_generation == 0

    def test_unstamped_terminal_observes_get_status_verdict_not_unknown(self):
        """A terminal with a knowable status but no applied/stamped detection
        (e.g. recovered after a server restart, or a row written directly) must
        not read as UNKNOWN -- there is no turn to pair, so get_status()'s own
        verdict is trusted (#735 CI regression: get_terminal switched from
        get_status to status_observation and this case fell through to the
        UNKNOWN default instead)."""
        with patch(
            "cli_agent_orchestrator.backends.registry.get_backend",
            return_value=self._tmux_backend(),
        ):
            sm = StatusMonitor()
            with patch.object(sm, "get_status", return_value=TerminalStatus.ERROR):
                observation = sm.status_observation("never-stamped")
        assert observation.status == TerminalStatus.ERROR
        assert observation.output_generation == 0

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_a_changed_status_is_stamped_with_the_output_that_produced_it(
        self, mock_pm, mock_settings, mock_backend
    ):
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm = StatusMonitor()

        provider.get_status.return_value = TerminalStatus.IDLE
        sm._process_chunk("t1", "> ")  # generation 1
        assert sm.status_observation("t1") == (TerminalStatus.IDLE, 1)

        sm.notify_input_sent("t1")  # a dispatch arms the sticky latch; not output
        provider.get_status.return_value = TerminalStatus.PROCESSING
        sm._process_chunk("t1", "⠋")  # generation 2
        sm._process_chunk("t1", "⠙")  # generation 3, still PROCESSING: re-earned
        assert sm.status_observation("t1") == (TerminalStatus.PROCESSING, 3)

        provider.get_status.return_value = TerminalStatus.COMPLETED
        sm._process_chunk("t1", "✓ done\n> ")  # generation 4
        assert sm.status_observation("t1") == (TerminalStatus.COMPLETED, 4)

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_an_unchanged_ready_status_keeps_its_old_stamp(
        self, mock_pm, mock_settings, mock_backend
    ):
        """The round-9 defect in one assertion: unrelated output moves the counter,
        a sticky COMPLETED re-detected from a repaint must NOT move with it."""
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.get_status.return_value = TerminalStatus.COMPLETED
        mock_pm.get_provider.return_value = provider
        sm = StatusMonitor()

        sm._process_chunk("t1", "startup ✓\n> ")  # earned at 1
        sm.notify_input_sent("t1")  # a dispatch: arms, does not count
        sm.clear_rolling_buffer("t1")
        for frame in ("\x1b[2J", "(repaint) ✓\n> ", "\x1b[?25h"):
            sm._process_chunk("t1", frame)  # 2, 3, 4 -- all re-parse as COMPLETED
        assert sm.output_generation("t1") == 4
        assert sm.status_observation("t1") == (TerminalStatus.COMPLETED, 1)

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_optimistic_processing_latch_is_stamped_at_the_pre_send_generation(self, mock_backend):
        mock_backend.return_value = self._tmux_backend()
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.IDLE
        sm._output_generation["t1"] = 6
        sm.notify_input_sent("t1", assume_processing=True)
        boundary = sm.output_generation("t1")
        observation = sm.status_observation("t1")
        assert observation.status == TerminalStatus.PROCESSING
        assert (
            observation.output_generation == 6 == boundary
        ), "a guessed PROCESSING must never read as newer than the dispatch it was guessed at"

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_event_inbox_backends_report_no_generation(self, mock_backend):
        backend = MagicMock()
        backend.supports_event_inbox.return_value = True
        mock_backend.return_value = backend
        sm = StatusMonitor()
        with patch.object(sm, "get_status", return_value=TerminalStatus.COMPLETED):
            observation = sm.status_observation("herd1")
        assert observation == (TerminalStatus.COMPLETED, None)

    def test_forgetting_a_terminal_drops_the_stamp(self):
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.COMPLETED
        sm._status_generation["t1"] = 5
        sm.clear_terminal("t1")
        assert "t1" not in sm._status_generation
        sm._status_generation["t1"] = 5
        sm.reset_buffer("t1")
        assert "t1" not in sm._status_generation


class TestPollRederivesOnRegisteredDetector:
    """GH #865: while the cached status is PROCESSING, ``get_status`` re-derives
    on every poll. A provider that opts in with ``status_recheck_uses_screen``
    (claude_code) must be re-read from its composited screen, not the raw rolling
    window: Ink repaints only changed cells, so the window holds glyph fragments
    and, once a long answer has pushed the input box past the size cap, no box at
    all. Read from there, the raw detector called a streaming turn ready and
    ``run_step`` tore the worker down mid-answer. A screen-path provider that has
    not opted in (kimi_cli) keeps the raw re-check."""

    class _Screen:
        def __init__(self, rows):
            self.display = rows

    def _monitor(self, provider, rows):
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = "✢\n 3\n· thinking\n⏺\n❯\xa0\n"  # raw window: fragments, no box
        sm._buffer_changed_at["t1"] = time.monotonic()  # still streaming: not quiet
        sm._screens["t1"] = (self._Screen(rows), MagicMock())
        return sm

    @patch("cli_agent_orchestrator.services.status_monitor.CAO_PYTE_STATUS", True)
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_screen_provider_ready_verdict_from_the_composite_is_applied(
        self, mock_pm, mock_get_backend
    ):
        provider = MagicMock()
        provider.supports_screen_detection = True
        provider.status_recheck_uses_screen = True
        provider.get_status_from_screen.return_value = TerminalStatus.COMPLETED
        mock_pm.get_provider.return_value = provider
        mock_get_backend.return_value = _backend(event_inbox=False)

        sm = self._monitor(provider, ["⏺ done", "✻ Worked for 4s", "────", "❯", "────"])

        assert sm.get_status("t1") == TerminalStatus.COMPLETED
        assert sm._last_status["t1"] == TerminalStatus.COMPLETED
        provider.get_status.assert_not_called()

    @patch("cli_agent_orchestrator.services.status_monitor.CAO_PYTE_STATUS", True)
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_raw_provider_keeps_the_raw_rederivation(self, mock_pm, mock_get_backend):
        provider = MagicMock()
        provider.supports_screen_detection = False
        provider.status_recheck_uses_screen = False
        provider.get_status.return_value = TerminalStatus.COMPLETED
        mock_pm.get_provider.return_value = provider
        mock_get_backend.return_value = _backend(event_inbox=False)

        sm = self._monitor(provider, [])

        assert sm.get_status("t1") == TerminalStatus.COMPLETED
        provider.get_status.assert_called_once_with(sm._buffers["t1"])
        provider.get_status_from_screen.assert_not_called()

    @patch("cli_agent_orchestrator.services.status_monitor.CAO_PYTE_STATUS", True)
    @patch("cli_agent_orchestrator.providers.claude_code.get_backend")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_claude_valve_fires_through_the_stale_pane_recheck(
        self, mock_pm, mock_get_backend, mock_claude_backend
    ):
        """A real ClaudeCodeProvider through ``get_status``, polled once a second
        as a run-step waiter does, on an end state that paints no summary (the
        reply to ``/compact``). The poll re-check reads the composite once and
        reuses that verdict while the output stays the same (#907), so the grace
        valve runs again only through the stale-pane re-check (#558), every 3 s
        once the buffer is quiet. PROCESSING holds through the grace period; the
        fallback lands at the first capture read after it and is applied on the
        confirming read. The composite keeps a hint row the pane has cleared, so
        the two views are different frames (the P2 of the review)."""
        from cli_agent_orchestrator.providers.claude_code import (
            TURN_END_GRACE_S,
            ClaudeCodeProvider,
        )

        backend = _backend(event_inbox=False)
        backend.get_native_status.return_value = None
        backend.get_history.return_value = ""  # the dispatch snapshot: nothing on screen yet
        mock_get_backend.return_value = backend
        mock_claude_backend.return_value = backend
        provider = ClaudeCodeProvider("t1", "s", "w")
        provider.mark_input_received()
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]
        mock_pm.get_provider.return_value = provider

        rail = "─" * 40
        pane = ["❯ /compact", "  ⎿  Not enough messages to compact.", rail, "❯ ", rail]
        hint = "  ❯ /compact        Free up context by summarizing the conversation so far"
        composite = pane[:2] + [hint] + pane[2:]
        backend.get_history.return_value = "\n".join(pane)  # the capture-pane read

        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = "raw repaint fragments"
        sm._buffer_changed_at["t1"] = -1000.0  # quiet: the stale-pane re-check may run
        with sm._lock:
            sm._feed_screen_locked("t1", "\r\n".join(composite))
        composite_reads = []
        real_detect_screen = sm._detect_screen

        def counting_detect_screen(terminal_id, prov):
            composite_reads.append(clock["now"])
            return real_detect_screen(terminal_id, prov)

        sm._detect_screen = counting_detect_screen  # type: ignore[method-assign]

        ready_at = None
        for t in range(1, 61):
            clock["now"] = 1000.0 + t
            if t % 3 == 0:
                # The capture read is rate-limited on real time; release it on
                # the 3 s cadence it has live instead of sleeping.
                sm._last_stale_capture_check.pop("t1", None)
            status = sm.get_status("t1")
            if status != TerminalStatus.PROCESSING:
                ready_at = t
                break
            assert sm._last_status["t1"] == TerminalStatus.PROCESSING

        assert ready_at is not None, "the valve never fired through the stale-pane re-check"
        assert ready_at > TURN_END_GRACE_S
        # One capture read to fall back, one to confirm, on the 3 s cadence.
        assert ready_at <= TURN_END_GRACE_S + 2 * STALE_PROCESSING_CAPTURE_INTERVAL_S
        assert status == TerminalStatus.IDLE
        assert sm._last_status["t1"] == TerminalStatus.IDLE
        assert len(composite_reads) == 1, "the poll re-check must reuse its verdict"
        assert backend.get_history.call_count >= 3  # dispatch snapshot + fall back + confirm


class TestCopilotBoxedComposerRecovery:
    @pytest.mark.parametrize("layout", ["prompt", "box"])
    @pytest.mark.parametrize(
        "answer",
        [
            "● The utility asks before deleting: [y/n].",
            "● For instance:\n  Continue? [y/n]",
            "● The installer shows:\n  The prompt reads\n  Press enter to continue",
            " ● APT asks for confirmation.\n\n   Do you want to continue? [Y/n]\n\n ● Task complete",
            " ● ┌──────┬────────────────────────────────┐\n"
            "   │ Tool │ Question                       │\n"
            "   ├──────┼────────────────────────────────┤\n"
            "   │ apt  │ Do you want to continue? [Y/n] │\n"
            "   └──────┴────────────────────────────────┘",
        ],
    )
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_reported_choice_in_completed_reply_does_not_block_recovery(
        self, mock_pm, mock_backend, layout, answer
    ):
        from cli_agent_orchestrator.providers.copilot_cli import CopilotCliProvider

        provider = CopilotCliProvider("t1", "s", "w")
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_native_status.return_value = None
        mock_backend.return_value = backend
        composer = "❯\n" if layout == "prompt" else "╻▄▄▄▄▄▄▄▄\n┃\n╹▀▀▀▀▀▀▀▀\n"
        backend.get_history.return_value = (
            "❯ explain the confirmation prompt\n"
            "   including [y/n]\n"
            + answer
            + "\n"
            + composer
            + "← open sidebar · Autopilot · Allow All · / commands · tab next tab\n"
        )
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffer_changed_at["t1"] = time.monotonic() - STALE_PROCESSING_BUFFER_QUIET_S - 1
        sm._processing_generation["t1"] = 0

        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._pending_stale_capture["t1"][0] == TerminalStatus.COMPLETED
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.COMPLETED

    def test_confirmation_scheduling_during_shutdown_keeps_processing(self):
        sm = StatusMonitor()
        sm._loop = MagicMock()
        sm._loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._capture_generation["t1"] = 3
        candidate = (TerminalStatus.IDLE, 100.0, 3)
        sm._pending_stale_capture["t1"] = candidate
        with patch("cli_agent_orchestrator.services.status_monitor.bus.publish") as publish:
            sm._schedule_stale_capture_confirmation("t1", 3)
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert sm._pending_stale_capture["t1"] == candidate
        assert not sm._stale_capture_handle
        assert not sm._detect_tasks
        sm._loop.call_later.assert_not_called()
        publish.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("boundary", ["input", "candidate_cleared", "candidate_replaced"])
    async def test_queued_confirmation_revalidates_before_capture(self, boundary):
        sm = StatusMonitor()
        sm._loop = asyncio.get_running_loop()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._capture_generation["t1"] = 3
        sm._pending_stale_capture["t1"] = (TerminalStatus.IDLE, 100.0, 3)
        handle = MagicMock()
        sm._stale_capture_handle["t1"] = handle
        with (
            patch.object(sm, "get_status") as capture,
            patch("cli_agent_orchestrator.services.status_monitor.bus.publish") as publish,
        ):
            sm._on_stale_capture_confirmation("t1", 3, handle)
            # Invalidate after the timer fires but before its coroutine runs.
            if boundary == "input":
                sm.notify_input_sent("t1")
            elif boundary == "candidate_cleared":
                sm._pending_stale_capture.pop("t1")
            else:
                sm._pending_stale_capture["t1"] = (TerminalStatus.IDLE, 101.0, 4)
            await asyncio.gather(*list(sm._detect_tasks))
        capture.assert_not_called()
        publish.assert_not_called()
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert not sm._stale_capture_handle

    @pytest.mark.asyncio
    async def test_confirmation_read_failure_keeps_processing_and_is_reported(self):
        sm = StatusMonitor()
        sm._loop = asyncio.get_running_loop()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._capture_generation["t1"] = 3
        sm._pending_stale_capture["t1"] = (TerminalStatus.IDLE, 100.0, 3)
        handle = MagicMock()
        sm._stale_capture_handle["t1"] = handle
        with (
            patch.object(sm, "get_status", side_effect=RuntimeError("capture unavailable")),
            patch.object(sm, "_schedule_stale_capture_confirmation") as reschedule,
            patch("cli_agent_orchestrator.services.status_monitor.logger") as logger,
            patch("cli_agent_orchestrator.services.status_monitor.bus.publish") as publish,
        ):
            sm._on_stale_capture_confirmation("t1", 3, handle)
            await asyncio.gather(*list(sm._detect_tasks))
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert not sm._stale_capture_handle
        logger.exception.assert_called_once_with("Stale capture confirmation failed for %s", "t1")
        reschedule.assert_not_called()
        publish.assert_not_called()

    def test_cancelled_confirmation_cannot_remove_a_new_turn_timer(self):
        sm = StatusMonitor()
        old_handle = MagicMock()
        current_handle = MagicMock()
        sm._stale_capture_handle["t1"] = current_handle
        sm._capture_generation["t1"] = 2
        sm._pending_stale_capture["t1"] = (TerminalStatus.IDLE, 100.0, 2)
        sm._on_stale_capture_confirmation("t1", 1, old_handle)
        assert sm._stale_capture_handle["t1"] is current_handle
        assert not sm._detect_tasks

    @pytest.mark.parametrize(
        "cached", [TerminalStatus.PROCESSING, TerminalStatus.WAITING_USER_ANSWER]
    )
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_unearned_new_turn_never_schedules_a_capture(self, mock_pm, mock_backend, cached):
        from cli_agent_orchestrator.providers.copilot_cli import CopilotCliProvider

        provider = CopilotCliProvider("t1", "s", "w")
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        mock_backend.return_value = backend
        sm = StatusMonitor()
        sm._last_status["t1"] = cached
        sm._processing_generation["t1"] = 0
        sm._waiting_generation["t1"] = 0
        sm._buffer_changed_at["t1"] = -1000
        sm.notify_input_sent("t1")
        with patch.object(sm, "_schedule_stale_capture_confirmation") as schedule:
            assert sm.get_status("t1") == cached
        backend.get_history.assert_not_called()
        schedule.assert_not_called()

    @pytest.mark.parametrize("layout", ["prompt", "box"])
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_ready_box_requires_two_reads_and_busy_read_resets_candidate(
        self, mock_pm, mock_backend, layout
    ):
        from cli_agent_orchestrator.providers.copilot_cli import CopilotCliProvider

        provider = CopilotCliProvider("t1", "s", "w")
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_native_status.return_value = None
        mock_backend.return_value = backend
        composer = "╻▄▄▄▄▄▄▄▄\n┃\n╹▀▀▀▀▀▀▀▀\n" if layout == "box" else "────────\n❯\n────────\n"
        ready = composer + ("← open sidebar · Autopilot · Allow All · / commands · tab next tab\n")
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = ""
        sm._buffer_changed_at["t1"] = time.monotonic() - STALE_PROCESSING_BUFFER_QUIET_S - 1
        sm._processing_generation["t1"] = 0

        backend.get_history.return_value = ready
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert sm._pending_stale_capture["t1"][0] == TerminalStatus.IDLE
        backend.get_history.return_value = "∙ Thinking (Esc to cancel)\n" + ready
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        assert "t1" not in sm._pending_stale_capture
        backend.get_history.return_value = ready
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.PROCESSING
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.IDLE
        backend.get_history.assert_called_with("s", "w", strip_escapes=True, visible_only=True)


class TestCopilotStaleWaitingCapture:
    trust = "Confirm folder trust\n1. Yes\n2. Yes, and remember\n"
    hint = "← open sidebar · Autopilot · Allow All · / commands · tab next tab"

    @pytest.mark.parametrize("source", ["raw", "pane"])
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_framed_trust_is_waiting(self, mock_pm, mock_backend, source):
        from cli_agent_orchestrator.providers.copilot_cli import CopilotCliProvider

        provider = CopilotCliProvider("t1", "s", "w")
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_native_status.return_value = None
        mock_backend.return_value = backend
        trust = (
            "╭────────────╮\n"
            "│ Confirm folder trust │\n"
            "│ Do you trust the files in this folder? │\n"
            "│ ❯ 1. Yes │\n"
            "╰────────────╯\n"
        )
        sm = StatusMonitor()
        sm._last_status["t1"] = TerminalStatus.PROCESSING
        sm._buffers["t1"] = trust if source == "raw" else ""
        sm._buffer_changed_at["t1"] = time.monotonic() - STALE_PROCESSING_BUFFER_QUIET_S - 1
        sm._processing_generation["t1"] = 0
        backend.get_history.return_value = trust
        if source == "pane":
            assert sm.get_status("t1") == TerminalStatus.PROCESSING
            assert sm._pending_stale_capture["t1"][0] == TerminalStatus.WAITING_USER_ANSWER
            sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.asyncio
    @pytest.mark.parametrize("interruption", ["input", "idle", "reset"])
    async def test_old_raw_dialog_verdict_cannot_cross_a_new_state(self, interruption):
        sm = StatusMonitor()
        sm._loop = asyncio.get_running_loop()
        sm._buffers["t1"] = self.trust
        sm._last_status["t1"] = TerminalStatus.WAITING_USER_ANSWER
        sm._waiting_generation["t1"] = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def deferred_detection(*args):
            started.set()
            await release.wait()
            return TerminalStatus.WAITING_USER_ANSWER

        with patch(
            "cli_agent_orchestrator.services.status_monitor.asyncio.to_thread", deferred_detection
        ):
            sm._on_raw_quiescent("t1")
            await started.wait()
            if interruption == "input":
                sm.notify_input_sent("t1")
            elif interruption == "idle":
                sm._apply_detection("t1", TerminalStatus.IDLE)
            else:
                sm.reset_buffer("t1")
            release.set()
            await asyncio.gather(*list(sm._detect_tasks))

        if interruption == "input":
            assert sm._waiting_generation["t1"] == 0
        elif interruption == "idle":
            assert sm._last_status["t1"] == TerminalStatus.IDLE
        else:
            assert "t1" not in sm._last_status

    @pytest.mark.parametrize("layout", ["prompt", "box"])
    @pytest.mark.parametrize("redraw", ["lost", "cursor", "evicted"])
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_dismissed_trust_recovers_after_two_current_pane_reads(
        self, mock_pm, mock_backend, mock_settings, layout, redraw
    ):
        from cli_agent_orchestrator.providers.copilot_cli import CopilotCliProvider

        provider = CopilotCliProvider("t1", "s", "w")
        mock_pm.get_provider.return_value = provider
        backend = _backend(event_inbox=False)
        backend.get_native_status.return_value = None
        mock_backend.return_value = backend
        mock_settings.return_value = {"state_buffer_max": 32768}
        composer = "❯\n" if layout == "prompt" else "╻▄▄▄▄▄▄▄▄\n┃\n╹▀▀▀▀▀▀▀▀\n"
        ready = composer + self.hint + "\n"
        sm = StatusMonitor()
        with patch.object(sm, "_running_loop", return_value=None):
            sm._process_chunk("t1", self.trust)
            assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
            if redraw != "lost":
                if redraw == "evicted":
                    mock_settings.return_value = {"state_buffer_max": 40}
                # Stripping CSI does not reconstruct cursor-addressed rows.
                sm._process_chunk("t1", "\x1b[2J\x1b[H❯\x1b[2;1H" + self.hint)
        assert sm._last_status["t1"] == TerminalStatus.WAITING_USER_ANSWER
        assert provider.get_status(ready) == TerminalStatus.IDLE
        backend.get_history.return_value = ready
        backend.get_history.reset_mock()
        sm._buffer_changed_at["t1"] = -1000
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        assert sm._pending_stale_capture["t1"][0] == TerminalStatus.IDLE
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.IDLE
        assert sm._last_status["t1"] == TerminalStatus.IDLE
        backend.get_history.assert_called_with("s", "w", strip_escapes=True, visible_only=True)

    @pytest.fixture
    def waiting_monitor(self):
        from cli_agent_orchestrator.providers.copilot_cli import CopilotCliProvider

        provider = CopilotCliProvider("t1", "s", "w")
        backend = _backend(event_inbox=False)
        backend.get_native_status.return_value = None
        sm = StatusMonitor()
        with (
            patch(
                "cli_agent_orchestrator.services.status_monitor.provider_manager.get_provider",
                return_value=provider,
            ),
            patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
            patch(
                "cli_agent_orchestrator.services.status_monitor.get_server_settings",
                return_value={"state_buffer_max": 32768},
            ),
            patch.object(sm, "_running_loop", return_value=None),
        ):
            sm._process_chunk("t1", self.trust)
            sm._buffer_changed_at["t1"] = -1000
            backend.get_history.return_value = "❯\n" + self.hint
            yield sm, provider, backend

    def test_completed_table_recovers_cached_waiting(self, waiting_monitor):
        sm, _, backend = waiting_monitor
        backend.get_history.return_value = (
            "❯ show the confirmation table\n"
            " ● ┌──────┬────────────────────────────────┐\n"
            "   │ Tool │ Question                       │\n"
            "   ├──────┼────────────────────────────────┤\n"
            "   │ apt  │ Do you want to continue? [Y/n] │\n"
            "   └──────┴────────────────────────────────┘\n"
            "────────\n❯\n────────\n" + self.hint
        )
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        assert sm._pending_stale_capture["t1"][0] == TerminalStatus.COMPLETED
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.COMPLETED

    @pytest.mark.parametrize("layout", ["prompt", "draft", "box"])
    @pytest.mark.parametrize("placement", ["before", "after"])
    def test_live_approval_prevents_recovery_and_breaks_ready_confirmation(
        self, waiting_monitor, layout, placement
    ):
        sm, provider, backend = waiting_monitor
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        assert sm._pending_stale_capture["t1"][0] == TerminalStatus.IDLE
        composer = (
            "╻▄▄▄▄▄▄▄▄\n┃\n╹▀▀▀▀▀▀▀▀\n"
            if layout == "box"
            else "❯ draft\n" if layout == "draft" else "❯\n"
        )
        ready = composer + self.hint + "\n"
        approval = "Allow this tool to run? [y/n]\n"
        backend.get_history.return_value = (
            approval + ready if placement == "before" else ready + approval
        )
        assert (
            provider.probe_stale_processing_capture(backend.get_history.return_value)
            == TerminalStatus.WAITING_USER_ANSWER
        )
        for _ in range(2):
            sm._last_stale_capture_check["t1"] = None
            assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        backend.get_history.return_value = ready
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.IDLE

    @pytest.mark.parametrize(
        "pane",
        [
            "",
            "╻▄▄▄▄▄▄▄▄\n┃\n",
            "∙ Thinking (Esc to cancel)\n❯\n",
        ],
    )
    def test_blank_incomplete_or_busy_read_cannot_confirm_ready(self, waiting_monitor, pane):
        sm, provider, backend = waiting_monitor
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        ready = backend.get_history.return_value
        backend.get_history.return_value = pane
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        backend.get_history.return_value = ready
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER

    def test_waiting_recovery_is_opt_in_and_quiet_and_rate_limited(self, waiting_monitor):
        sm, provider, backend = waiting_monitor
        provider.supports_stale_waiting_capture = False
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        backend.get_history.assert_not_called()
        provider.supports_stale_waiting_capture = True
        sm._last_stale_capture_check["t1"] = None
        sm._buffer_changed_at["t1"] = time.monotonic()
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        backend.get_history.assert_not_called()
        sm._buffer_changed_at["t1"] = -1000
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        assert backend.get_history.call_count == 1

    @pytest.mark.parametrize("during_read", [False, True])
    def test_new_input_invalidates_waiting_capture_evidence(self, waiting_monitor, during_read):
        sm, provider, backend = waiting_monitor
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        ready = backend.get_history.return_value
        sm._last_stale_capture_check["t1"] = None
        if during_read:

            def new_input_then_ready(*args, **kwargs):
                sm.notify_input_sent("t1")
                return ready

            backend.get_history.side_effect = new_input_then_ready
        else:
            sm.notify_input_sent("t1")
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        assert "t1" not in sm._pending_stale_capture
        backend.get_history.side_effect = None
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        sm._process_chunk("t1", "\nConfirm folder trust\n")
        sm._buffer_changed_at["t1"] = -1000
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.WAITING_USER_ANSWER
        sm._last_stale_capture_check["t1"] = None
        assert sm.get_status("t1") == TerminalStatus.IDLE


class TestStartedOnLastInput:
    """Whether a terminal has shown work on the last input sent to it (PR #1247, P2-1).

    A ready status latched before an input stays cached after it, so the
    delegation callback asks this before it forwards a terminal's last response.
    """

    @pytest.fixture
    def tmux(self):
        no_provider = MagicMock()
        no_provider.get_provider.return_value = None
        with (
            patch(
                "cli_agent_orchestrator.backends.registry.get_backend",
                return_value=_backend(event_inbox=False),
            ),
            patch("cli_agent_orchestrator.services.status_monitor.provider_manager", no_provider),
            patch("cli_agent_orchestrator.services.status_monitor._queue_status_transition"),
            patch("cli_agent_orchestrator.services.status_monitor.bus"),
        ):
            yield StatusMonitor()

    @staticmethod
    def _output(sm, status):
        """One chunk of output landed and was detected as ``status``."""
        with sm._lock:
            sm._capture_generation["t1"] = sm._capture_generation.get("t1", 0) + 1
            sm._output_generation["t1"] = sm._output_generation.get("t1", 0) + 1
        sm._apply_detection("t1", status)

    def _latched_idle(self, sm):
        sm.notify_input_sent("t1")
        self._output(sm, TerminalStatus.PROCESSING)
        self._output(sm, TerminalStatus.IDLE)

    def test_no_input_seen_counts_as_started(self, tmux):
        assert tmux.started_on_last_input("t1") is True

    def test_latched_idle_after_new_input_is_not_started(self, tmux):
        self._latched_idle(tmux)
        tmux.notify_input_sent("t1")

        assert tmux.get_status("t1") == TerminalStatus.IDLE
        assert tmux.started_on_last_input("t1") is False

    def test_output_that_still_reads_idle_is_not_started(self, tmux):
        self._latched_idle(tmux)
        tmux.notify_input_sent("t1")
        self._output(tmux, TerminalStatus.IDLE)

        assert tmux.started_on_last_input("t1") is False

    def test_processing_observed_after_input_stays_started_once_done(self, tmux):
        self._latched_idle(tmux)
        tmux.notify_input_sent("t1")
        self._output(tmux, TerminalStatus.PROCESSING)
        self._output(tmux, TerminalStatus.IDLE)

        assert tmux.started_on_last_input("t1") is True

    def test_work_seen_before_a_text_was_last_seen_unsubmitted_does_not_count(self, tmux):
        """The dialog that held back the Enter, and its turn, are not work on the text (#1523)."""
        self._latched_idle(tmux)
        tmux.notify_input_sent("t1")
        self._output(tmux, TerminalStatus.WAITING_USER_ANSWER)
        self._output(tmux, TerminalStatus.PROCESSING)
        self._output(tmux, TerminalStatus.COMPLETED)
        assert tmux.started_on_last_input("t1") is True
        pasted_at = tmux.last_input_at("t1")
        tmux.note_input_not_submitted("t1")
        assert tmux.started_on_last_input("t1") is False
        assert tmux.last_input_at("t1") >= pasted_at

        self._output(tmux, TerminalStatus.PROCESSING)
        self._output(tmux, TerminalStatus.COMPLETED)
        assert tmux.started_on_last_input("t1") is True

    def test_the_next_input_replaces_an_unsubmitted_one(self, tmux):
        self._latched_idle(tmux)
        tmux.note_input_not_submitted("t1")
        tmux.notify_input_sent("t1")
        assert tmux._not_submitted_at == {}
        assert tmux.started_on_last_input("t1") is False

    def test_waiting_observed_after_input_is_started(self, tmux):
        self._latched_idle(tmux)
        tmux.notify_input_sent("t1")
        self._output(tmux, TerminalStatus.WAITING_USER_ANSWER)

        assert tmux.started_on_last_input("t1") is True

    def test_fast_turn_completed_after_input_is_started(self, tmux):
        """A turn can reach COMPLETED with no PROCESSING detected in between."""
        self._latched_idle(tmux)
        tmux.notify_input_sent("t1")
        self._output(tmux, TerminalStatus.COMPLETED)

        assert tmux.started_on_last_input("t1") is True

    def test_completed_latched_before_input_is_not_started(self, tmux):
        tmux.notify_input_sent("t1")
        self._output(tmux, TerminalStatus.PROCESSING)
        self._output(tmux, TerminalStatus.COMPLETED)
        tmux.notify_input_sent("t1")

        assert tmux.get_status("t1") == TerminalStatus.COMPLETED
        assert tmux.started_on_last_input("t1") is False

    def test_optimistic_dispatch_latch_is_not_started(self, tmux):
        self._latched_idle(tmux)
        tmux.notify_input_sent("t1", assume_processing=True)

        assert tmux.get_status("t1") == TerminalStatus.PROCESSING
        assert tmux.started_on_last_input("t1") is False

    def test_clear_terminal_forgets_the_input(self, tmux):
        self._latched_idle(tmux)
        tmux.notify_input_sent("t1")
        tmux.clear_terminal("t1")

        assert tmux.started_on_last_input("t1") is True
        assert tmux.last_input_at("t1") is None

    def test_last_input_at_is_the_latest_input(self, tmux):
        tmux.notify_input_sent("t1")
        first = tmux.last_input_at("t1")
        tmux.notify_input_sent("t1")

        assert first is not None and tmux.last_input_at("t1") >= first

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    def test_herdr_counts_native_activity_after_the_input(self, mock_get_backend):
        mock_get_backend.return_value = _backend(event_inbox=True)
        sm = StatusMonitor()
        assert sm.started_on_last_input("h1") is True

        sm.notify_input_sent("h1")
        assert sm.started_on_last_input("h1") is False

        sm.note_native_activity("h1")
        assert sm.started_on_last_input("h1") is True

        sm.notify_input_sent("h1")
        assert sm.started_on_last_input("h1") is False
