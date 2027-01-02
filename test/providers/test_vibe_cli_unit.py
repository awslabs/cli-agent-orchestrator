"""Unit tests for the Mistral Vibe provider.

The status tests replay raw pane bytes recorded from Vibe 3.2.0; the extraction
tests read a recorded session-journal segment. See ``fixtures/VIBE_FIXTURES.md``.
"""

import asyncio
import json
import logging
import os
import re
import shlex
import stat
import subprocess
import threading
import tomllib
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.agent_plugins.mcp_delivery import McpDeliveryResult
from cli_agent_orchestrator.constants import SECURITY_PROMPT
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import OutputExtractionError
from cli_agent_orchestrator.providers.vibe_cli import (
    _OSC_CARRY_MAX,
    _RESTORE_LOG_TAIL_BYTES,
    ProviderError,
    VibeCliProvider,
)
from cli_agent_orchestrator.services import agent_step, inbox_service, terminal_service
from cli_agent_orchestrator.services.agent_step import StepExecutionError
from cli_agent_orchestrator.services.inbox_service import InboxService
from cli_agent_orchestrator.services.status_monitor import StatusMonitor
from cli_agent_orchestrator.utils.start_failure import start_failure_of

MODULE = "cli_agent_orchestrator.providers.vibe_cli"
FIXTURES_DIR = Path(__file__).parent / "fixtures"
TWO_TURNS = "vibe_two_turns_hook_retry.raw.txt"
JOURNAL = "vibe_hook_retry.journal.jsonl"
# The watermark of the last projection record in JOURNAL; a record after it may not go below.
JOURNAL_WATERMARK = 32
REPEATED_ANSWER_JOURNAL = "vibe_multi_tool_hook_retry.journal.jsonl"
REPORT = re.compile(r"\x1b\]7501;state=([a-z]+)[^\x07\x1b]*\x1b\\")
SIZES = [37, 333, 4096]

PROCESSING = TerminalStatus.PROCESSING
COMPLETED = TerminalStatus.COMPLETED
UNKNOWN = TerminalStatus.UNKNOWN


def load_fixture(name: str) -> str:
    """Return a recorded fixture as text."""
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def report_end(stream: str, state: str, nth: int = 1) -> int:
    """Return the offset just after the ``nth`` OSC 7501 report of ``state``."""
    return [m.end() for m in REPORT.finditer(stream) if m.group(1) == state][nth - 1]


def make_provider(**kwargs) -> VibeCliProvider:
    """Return a provider for terminal ``term-1``."""
    return VibeCliProvider("term-1", "cao-session", "window-0", **kwargs)


def make_profile(**kwargs) -> AgentProfile:
    """Return a profile named ``developer_vibe``."""
    return AgentProfile(name="developer_vibe", description="test profile", **kwargs)


def replay(provider: VibeCliProvider, stream: str, size: int) -> list:
    """Feed ``stream`` in ``size``-character chunks as StatusMonitor does; return the status changes."""
    statuses: list = []
    for start in range(0, len(stream), size):
        provider.record_status_chunk(stream[start : start + size], epoch=1)
        status = provider.get_status(stream[: start + size])
        if not statuses or statuses[-1] != status:
            statuses.append(status)
    return statuses


@contextmanager
def fake_vibe(profile=None, registers=None, which="/usr/bin/vibe", plugin_servers=()):
    """Patch the pane, waits, profile lookup and agent plugins so ``initialize()`` runs offline.

    A launch line typed into a window stands for Vibe starting there: for each MCP server that
    ``registers`` lists for the window, a descriptor record appears where Vibe 3.2.0 keeps its
    cache, ``Path(save_dir).parent / "mcp-descriptors" / "unified"`` (``app_server/_runtime.py``).

    Each profile lookup returns a new copy, as the real loader parses the file again: the
    agent-plugin merge rewrites the profile that it is given.

    :param profile: Profile that ``load_agent_profile`` returns a copy of.
    :param registers: ``{window_name: [server_name, ...]}``, the servers that register at launch.
    :param which: What ``shutil.which("vibe")`` returns.
    :param plugin_servers: Names of the stdio MCP servers that installed agent plugins deliver.
    :returns: A context manager that yields the fake backend.
    """
    registers = registers or {}
    plugins = McpDeliveryResult(
        servers={name: {"type": "stdio", "command": name} for name in plugin_servers},
        owners={name: "toolbox" for name in plugin_servers},
    )

    def start_vibe(session: str, window: str, command: str) -> None:
        """Act as Vibe starting in ``window``: write the records of the servers that register.

        :param session: Tmux session of the pane (unused).
        :param window: Window of the pane.
        :param command: The typed launch line.
        """
        if not registers.get(window):
            return
        save_dir = Path(launch_env(command)["VIBE_SESSION_LOGGING__SAVE_DIR"])
        cache = save_dir.parent / "mcp-descriptors" / "unified" / "v2"
        cache.mkdir(parents=True, exist_ok=True)
        for name in registers[window]:
            record = {"sourceName": name, "lastUsedAt": "2026-12-18T11:27:12Z", "descriptors": []}
            (cache / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")

    backend = MagicMock()
    backend.get_pane_current_command.return_value = "zsh"
    backend.send_keys.side_effect = start_vibe
    with (
        patch(f"{MODULE}.get_backend", return_value=backend),
        patch(f"{MODULE}.wait_for_shell", AsyncMock(return_value=True)),
        patch(f"{MODULE}.wait_until_status", AsyncMock(return_value=True)),
        patch(
            f"{MODULE}.load_agent_profile",
            side_effect=lambda _name: None if profile is None else profile.model_copy(deep=True),
        ),
        patch(
            "cli_agent_orchestrator.agent_plugins.mcp_delivery.collect_plugin_mcp_servers",
            return_value=plugins,
        ),
        patch(f"{MODULE}.shutil.which", return_value=which),
        patch(f"{MODULE}._MCP_WAIT_POLL_S", 0.01),
    ):
        yield backend


def launch(provider: VibeCliProvider, profile=None, which="/usr/bin/vibe") -> str:
    """Run ``initialize()`` against a fake pane, without the MCP wait.

    :param provider: Provider to start.
    :param profile: Profile that ``load_agent_profile`` returns.
    :param which: What ``shutil.which("vibe")`` returns.
    :returns: The command typed into the pane.
    """
    with (
        fake_vibe(profile, which=which) as backend,
        patch.object(provider, "_wait_for_mcp_servers", AsyncMock(return_value=())),
    ):
        assert asyncio.run(provider.initialize()) is True
    return backend.send_keys.call_args.args[2]


def launch_env(command: str) -> dict:
    """Run the environment part of a launch command in ``sh``; return the variables it sets."""
    prefix = command.split(" vibe --", 1)[0]
    out = subprocess.run(["sh", "-c", f"{prefix} env"], capture_output=True, text=True, check=True)
    return dict(line.split("=", 1) for line in out.stdout.splitlines() if line.startswith("VIBE_"))


@pytest.fixture(autouse=True)
def native_status_is_unavailable():
    """Exercise the OSC 7501 detector, not a backend-native shortcut."""
    with patch.object(VibeCliProvider, "_resolve_native_status", return_value=None):
        yield


@pytest.fixture
def cao_home(tmp_path, monkeypatch):
    """Point the provider's ``CAO_HOME_DIR`` and ``LOG_DIR`` at a temporary directory."""
    monkeypatch.setattr(f"{MODULE}.CAO_HOME_DIR", tmp_path)
    monkeypatch.setattr(f"{MODULE}.LOG_DIR", tmp_path / "logs")
    return tmp_path


# -- Status from OSC 7501 reports -----------------------------------------


@pytest.mark.parametrize("size", SIZES)
def test_startup_reads_idle(size):
    """Vibe's first ``idle`` report, before any dispatch, is IDLE."""
    stream = load_fixture(TWO_TURNS)
    provider = make_provider()
    assert replay(provider, stream[: report_end(stream, "idle")], size)[-1] == TerminalStatus.IDLE


@pytest.mark.parametrize("size", SIZES)
def test_hook_retry_turn_completes_only_at_done(size):
    """A turn that a post_agent hook sends back stays PROCESSING until Vibe reports ``done``."""
    stream = load_fixture(TWO_TURNS)
    idle, first_done = report_end(stream, "idle"), report_end(stream, "done", 1)
    provider = make_provider()
    provider.record_status_chunk(stream[:idle], epoch=0)
    provider.mark_input_received()
    assert replay(provider, stream[idle:first_done], size) == [UNKNOWN, PROCESSING, COMPLETED]

    provider.mark_input_received()
    # The first turn's ``done`` is still the last report: no verdict on the new message.
    assert provider.get_status("") == UNKNOWN
    second = stream[first_done:]
    done_start = second.index("\x1b]7501;state=done")
    assert "Requested turn revision" in second[:done_start]
    # A chunk that ends before the turn's ``working`` report gives no verdict.
    before = [UNKNOWN] if size < report_end(second, "working") else []
    assert replay(provider, second[:done_start], size) == [*before, PROCESSING]
    assert replay(provider, second[done_start:], size)[-1] == COMPLETED


@pytest.mark.parametrize("size", SIZES)
def test_permission_dialog_reads_waiting_user_answer(size):
    """The ``blocked`` report of the permission dialog is WAITING_USER_ANSWER."""
    startup = load_fixture("vibe_two_turns_hook_retry.raw.txt")
    provider = make_provider()
    provider.record_status_chunk(startup[: report_end(startup, "idle")], epoch=0)
    provider.mark_input_received()
    assert replay(provider, load_fixture("vibe_approval_turn.raw.txt"), size) == [
        UNKNOWN,
        PROCESSING,
        TerminalStatus.WAITING_USER_ANSWER,
        PROCESSING,
        COMPLETED,
    ]


@pytest.mark.parametrize("size", SIZES)
def test_failed_turn_reads_error(size):
    """The ``error`` report of a failed turn (invalid API key) is ERROR."""
    stream = load_fixture("vibe_error_turn.raw.txt")
    idle = report_end(stream, "idle")
    provider = make_provider()
    provider.record_status_chunk(stream[:idle], epoch=0)
    provider.mark_input_received()
    # A chunk that ends before the turn's ``working`` report gives no verdict.
    before = [UNKNOWN] if size < report_end(stream, "working") - idle else []
    assert replay(provider, stream[idle:], size) == [*before, PROCESSING, TerminalStatus.ERROR]


def test_report_split_at_any_character_is_read():
    """A report cut by a FIFO read at any position is read once its rest arrives."""
    stream = load_fixture("vibe_approval_turn.raw.txt")
    report = re.search(r"\x1b\]7501;state=blocked[^\x1b]*\x1b\\", stream).group(0)
    for cut in range(1, len(report)):
        provider = make_provider()
        provider.record_status_chunk("output" + report[:cut], epoch=1)
        provider.record_status_chunk(report[cut:], epoch=1)
        assert provider.get_status("") == TerminalStatus.WAITING_USER_ANSWER, cut


def test_unterminated_osc_fragment_carry_is_bounded():
    """An unterminated OSC fragment longer than the carry cap is cut; the next report is read.

    The fragment comes as a chunk of its own, so the carry is cut before the report arrives.
    """
    provider = make_provider()
    provider.record_status_chunk("\x1b]7501;state=idle\x07", epoch=1)
    provider.record_status_chunk("\x1b]0;" + "x" * (_OSC_CARRY_MAX + 1000), epoch=1)
    assert len(provider._osc_carry) <= _OSC_CARRY_MAX
    assert provider.get_status("") == TerminalStatus.IDLE

    provider.record_status_chunk("\x1b]7501;state=working\x07", epoch=1)
    assert provider.get_status("") == PROCESSING
    assert provider._osc_carry == ""


def test_shell_prompt_after_vibe_exits_reads_error(cao_home):
    """When the pane runs the launch shell again, Vibe has exited: ERROR."""
    provider = make_provider()
    launch(provider)
    provider.record_status_chunk("\x1b]7501;state=idle:app=vibe\x1b\\", epoch=0)
    backend = MagicMock()
    with patch(f"{MODULE}.get_backend", return_value=backend):
        backend.get_pane_current_command.return_value = "vibe-rs"
        assert provider.get_status("") == TerminalStatus.IDLE
        backend.get_pane_current_command.return_value = "zsh"
        assert provider.get_status("") == TerminalStatus.ERROR


def test_restored_provider_seeds_state_from_terminal_log(cao_home):
    """A provider rebuilt after a restart seeds status from ``logs/terminal/<id>.log``."""
    log_dir = cao_home / "logs" / "terminal"
    log_dir.mkdir(parents=True)
    (log_dir / "term-1.log").write_text("\x1b]7501;state=idle:app=vibe\x1b\\", encoding="utf-8")
    assert make_provider().get_status("") == TerminalStatus.IDLE

    (log_dir / "term-2.log").write_text("\x1b]7501;state=done:app=vibe\x1b\\", encoding="utf-8")
    restored = VibeCliProvider("term-2", "cao-session", "window-0")
    assert restored.get_status("") == TerminalStatus.COMPLETED

    missing = VibeCliProvider("term-missing", "cao-session", "window-0")
    assert missing.get_status("") == TerminalStatus.UNKNOWN


@pytest.mark.parametrize("last_report", ["idle", "done"])
def test_swallowed_submit_reads_error_until_a_new_message_or_a_late_turn(monkeypatch, last_report):
    """A message sent with no turn running has no verdict, then ERROR after 15 s with no report.

    Until Vibe reports the new turn, the last report is its startup ``idle`` or the earlier
    turn's ``done``. Read as COMPLETED, it would make the caller take that turn's answer as the
    answer to this message, and an IDLE after PROCESSING settles the caller the same way;
    StatusMonitor keeps its dispatch PROCESSING meanwhile. A turn that starts late ends the
    ERROR, and so does a new message, although ``dispatch_input`` sends none to a terminal in
    ERROR.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param last_report: Vibe's last report before the message.
    """
    clock = [100.0]
    monkeypatch.setattr(f"{MODULE}.time.monotonic", lambda: clock[0])
    provider = make_provider()
    provider.record_status_chunk(f"\x1b]7501;state={last_report}:app=vibe\x1b\\", epoch=0)
    provider.mark_input_received()
    assert provider.get_status("") == UNKNOWN
    clock[0] += 20.0
    assert provider.get_status("") == TerminalStatus.ERROR

    provider.mark_input_received()
    assert provider.get_status("") == UNKNOWN
    clock[0] += 20.0
    assert provider.get_status("") == TerminalStatus.ERROR
    provider.record_status_chunk("\x1b]7501;state=working:app=vibe\x1b\\", epoch=1)
    assert provider.get_status("") == PROCESSING
    provider.record_status_chunk("\x1b]7501;state=done:app=vibe\x1b\\", epoch=1)
    assert provider.get_status("") == COMPLETED


def test_an_idle_report_after_a_turn_reads_idle():
    """``idle`` reads IDLE also after a turn; only ``done``, the end of a turn, reads COMPLETED."""
    provider = make_provider()
    provider.record_status_chunk("\x1b]7501;state=idle:app=vibe\x1b\\", epoch=0)
    provider.mark_input_received()
    provider.record_status_chunk(
        "\x1b]7501;state=working:app=vibe\x1b\\\x1b]7501;state=done:app=vibe\x1b\\", epoch=0
    )
    assert provider.get_status("") == COMPLETED
    provider.record_status_chunk("\x1b]7501;state=idle:app=vibe\x1b\\", epoch=0)
    assert provider.get_status("") == TerminalStatus.IDLE


@pytest.mark.parametrize("expired", [True, False], ids=["latch-expired", "done-before-expiry"])
def test_latch_expiry_during_a_turn_keeps_the_turn_status(monkeypatch, expired):
    """A message sent while a turn runs reads as that turn: PROCESSING, then COMPLETED at ``done``.

    Vibe reports no second ``working`` for such a message, so the latch expires while the turn
    still runs, or the turn's ``done`` comes before the latch expires.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param expired: Whether the latch expires before the turn's ``done``.
    """
    clock = [100.0]
    monkeypatch.setattr(f"{MODULE}.time.monotonic", lambda: clock[0])
    provider = make_provider()
    provider.record_status_chunk("\x1b]7501;state=idle:app=vibe\x1b\\", epoch=0)
    provider.mark_input_received()
    provider.record_status_chunk("\x1b]7501;state=working:app=vibe\x1b\\", epoch=0)
    provider.mark_input_received()
    if expired:
        clock[0] += 20.0
    assert provider.get_status("") == PROCESSING
    provider.record_status_chunk("\x1b]7501;state=done:app=vibe\x1b\\", epoch=0)
    assert provider.get_status("") == COMPLETED


@pytest.mark.parametrize("live_first", [False, True], ids=["status-read-first", "live-done-first"])
@pytest.mark.parametrize(
    ("seeded", "seeded_status"),
    [("working", PROCESSING), ("blocked", TerminalStatus.WAITING_USER_ANSWER)],
    ids=["working", "blocked"],
)
def test_provider_rebuilt_during_a_turn_completes_at_the_live_done(
    cao_home, seeded, seeded_status, live_first
):
    """A provider rebuilt while a turn runs reads that turn's live ``done`` as COMPLETED.

    The turn report in the terminal log shows that a message was dispatched before the
    restart. The log is read before the first status, also when a live report comes first,
    and that live report stays the state.

    :param cao_home: Temporary CAO home.
    :param seeded: The last state in the terminal log.
    :param seeded_status: The status that ``seeded`` reads as.
    :param live_first: Whether the live ``done`` comes before the first status read.
    """
    log_dir = cao_home / "logs" / "terminal"
    log_dir.mkdir(parents=True)
    (log_dir / "term-1.log").write_text(
        f"\x1b]7501;state=idle:app=vibe\x1b\\\x1b]7501;state={seeded}:app=vibe\x1b\\",
        encoding="utf-8",
    )
    provider = make_provider()
    if not live_first:
        assert provider.get_status("") == seeded_status
    provider.record_status_chunk("\x1b]7501;state=done:app=vibe\x1b\\", epoch=1)
    assert provider.get_status("") == COMPLETED


def test_message_to_a_rebuilt_provider_before_its_first_status_read_keeps_the_turn(
    cao_home, monkeypatch
):
    """A message that reaches a rebuilt provider before any status read sees the running turn.

    After a restart, input can arrive before the first output chunk makes the status monitor
    read the status. The log tail shows a running turn, which reports no new ``working`` for
    the message: its status counts after the latch, and its ``done`` reads as COMPLETED.

    :param cao_home: Temporary CAO home.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    clock = [100.0]
    monkeypatch.setattr(f"{MODULE}.time.monotonic", lambda: clock[0])
    log_dir = cao_home / "logs" / "terminal"
    log_dir.mkdir(parents=True)
    (log_dir / "term-1.log").write_text(
        "\x1b]7501;state=idle:app=vibe\x1b\\\x1b]7501;state=working:app=vibe\x1b\\",
        encoding="utf-8",
    )
    provider = make_provider()
    provider.mark_input_received()
    clock[0] += 20.0
    assert provider.get_status("") == PROCESSING
    provider.record_status_chunk("\x1b]7501;state=done:app=vibe\x1b\\", epoch=1)
    assert provider.get_status("") == COMPLETED


def test_a_silent_message_to_a_provider_rebuilt_without_a_report_reads_error_after_15_s(
    cao_home, monkeypatch
):
    """A message to a provider rebuilt with no report in the log tail still expires to ERROR.

    With no report there is no state, and the UNKNOWN for "no report yet" came before the
    deadline, so StatusMonitor kept its dispatch PROCESSING for a message that started no turn.

    :param cao_home: Temporary CAO home.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    clock = [100.0]
    monkeypatch.setattr(f"{MODULE}.time.monotonic", lambda: clock[0])
    log_dir = cao_home / "logs" / "terminal"
    log_dir.mkdir(parents=True)
    (log_dir / "term-1.log").write_text("pane rows without a report", encoding="utf-8")
    provider = make_provider()
    assert provider.get_status("") == UNKNOWN
    provider.mark_input_received()
    assert provider.get_status("") == UNKNOWN
    clock[0] += 15.0
    assert provider.get_status("") == TerminalStatus.ERROR
    provider.record_status_chunk("\x1b]7501;state=working:app=vibe\x1b\\", epoch=1)
    assert provider.get_status("") == PROCESSING


@pytest.mark.parametrize("size", SIZES)
def test_provider_rebuilt_inside_a_long_turn_completes_at_the_live_done(cao_home, size):
    """A provider rebuilt when the log tail holds no report reads the live ``done`` as COMPLETED.

    The recorded second turn writes 111,114 bytes between its ``working`` and its ``done``,
    more than the tail of the terminal log that a rebuilt provider reads. Rebuilt before that
    ``done``, the provider finds no report and no sign of a dispatch.

    :param cao_home: Temporary CAO home.
    :param size: Characters per chunk of the live output.
    """
    stream = load_fixture(TWO_TURNS)
    working_end = report_end(stream, "working", 2)
    done_start = stream.index("\x1b]7501;state=done", working_end)
    assert len(stream[working_end:done_start].encode("utf-8")) > _RESTORE_LOG_TAIL_BYTES
    log_dir = cao_home / "logs" / "terminal"
    log_dir.mkdir(parents=True)
    (log_dir / "term-1.log").write_text(stream[:done_start], encoding="utf-8")
    provider = make_provider()
    assert provider.get_status("") == TerminalStatus.UNKNOWN
    assert replay(provider, stream[done_start:], size)[-1] == COMPLETED


@pytest.fixture
def vibe_world(cao_home, monkeypatch):
    """Wire terminal ``term-1`` into a real StatusMonitor and ``terminal_service.dispatch_input``.

    The pane is a mock. Output reaches the monitor through ``_process_chunk``, as the pipe-pane
    reader feeds it, and ``agent_step`` and ``inbox_service`` read the same monitor. Vibe has
    started and reported ``idle``.

    :param cao_home: Temporary CAO home, so that the provider reads no real terminal log.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: The monitor, and the clock as a one-item list that a test can advance.
    """
    clock = [100.0]
    monkeypatch.setattr(f"{MODULE}.time.monotonic", lambda: clock[0])
    monitor = StatusMonitor()
    provider = make_provider()
    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    monkeypatch.setattr("cli_agent_orchestrator.backends.registry._backend", backend)
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda _id: provider)
    for module in (terminal_service, agent_step, inbox_service):
        monkeypatch.setattr(module, "status_monitor", monitor)
    monkeypatch.setattr(
        terminal_service,
        "get_terminal_metadata",
        lambda _id: {"tmux_session": "cao-session", "tmux_window": "window-0"},
    )
    monkeypatch.setattr(terminal_service, "inject_memory_context", lambda message, *_: message)
    monkeypatch.setattr(terminal_service, "update_last_active", lambda _id: None)
    monitor._process_chunk("term-1", "\x1b]7501;state=idle:app=vibe\x1b\\")
    return monitor, clock


@pytest.fixture
def dispatch_world(vibe_world):
    """Run a first turn in :func:`vibe_world`: a message, then Vibe's ``working`` and ``done``.

    :param vibe_world: The monitor and clock of a terminal whose Vibe has started.
    :returns: The monitor and the clock, after the first turn.
    """
    monitor, clock = vibe_world
    terminal_service.dispatch_input("term-1", "first task")
    monitor._process_chunk("term-1", "\x1b]7501;state=working:app=vibe\x1b\\")
    monitor._process_chunk("term-1", "\x1b]7501;state=done:app=vibe\x1b\\")
    assert monitor.get_status("term-1") == COMPLETED
    return monitor, clock


def test_message_after_a_turn_reads_processing_then_error_on_a_silent_pane(dispatch_world):
    """A message after a finished turn reads PROCESSING at once, and ERROR after 15 s of silence.

    Without the dispatch latch, the finished turn's COMPLETED stayed cached until Vibe's next
    report, and ``agent_step`` took that turn's answer as the answer to this message. When the
    Enter is swallowed the pane stays silent, so the buffer that ``dispatch_input`` cleared
    stays empty: only a re-check on the empty buffer lets the wait for a turn report expire.

    :param dispatch_world: The monitor and clock of a terminal whose first turn has finished.
    """
    monitor, clock = dispatch_world
    terminal_service.dispatch_input("term-1", "second task")
    assert monitor.get_status("term-1") == PROCESSING
    with pytest.raises(StepExecutionError) as waited:
        asyncio.run(agent_step._wait_for_completion("term-1", timeout=0))
    assert waited.value.kind == "timeout"

    clock[0] += 15.0
    assert monitor.get_buffer("term-1") == ""
    assert monitor.get_status("term-1") == TerminalStatus.ERROR
    with pytest.raises(StepExecutionError) as waited:
        asyncio.run(agent_step._wait_for_completion("term-1", timeout=0))
    assert waited.value.kind == "error"


def test_paste_echo_is_no_evidence_that_vibe_started_the_turn(dispatch_world, monkeypatch):
    """Paste echo confirms no delivery; Vibe's ``working`` report confirms it.

    The pane echoes the pasted text also when Vibe swallows the Enter. Read as PROCESSING, the
    echo stamped a started turn past the dispatch boundary, and ``assign`` and the inbox took
    the message as delivered.

    :param dispatch_world: The monitor and clock of a terminal whose first turn has finished.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monitor, _ = dispatch_world
    monkeypatch.setattr(inbox_service, "INBOX_SUBMIT_CONFIRM_TIMEOUT", 0)
    boundary = terminal_service.dispatch_input("term-1", "second task")

    def confirmed() -> list:
        """Return what the monitor, the ``assign`` wait and the inbox wait say about the start."""
        return [
            monitor.started_on_last_input("term-1"),
            asyncio.run(terminal_service._wait_for_post_dispatch_start("term-1", boundary, 0)),
            InboxService()._wait_for_pickup("term-1", boundary),
        ]

    monitor._process_chunk("term-1", "\x1b[2K> second task")
    assert monitor.output_generation("term-1") > boundary
    assert monitor.get_status("term-1") == PROCESSING
    assert monitor.status_observation("term-1").output_generation <= boundary
    assert confirmed() == [False, False, False]

    monitor._process_chunk("term-1", "\x1b]7501;state=working:app=vibe\x1b\\")
    assert monitor.status_observation("term-1").output_generation > boundary
    assert confirmed() == [True, True, True]


def test_a_status_poll_during_dispatch_does_not_read_the_last_turn(dispatch_world, monkeypatch):
    """A status poll right after ``dispatch_input`` publishes PROCESSING keeps PROCESSING.

    The poll re-checks the cached PROCESSING with the provider. While Vibe did not wait yet for
    the turn report of this message, it read the finished turn's ``done`` as COMPLETED, and
    ``agent_step`` took that turn's answer as the answer to this message.

    :param dispatch_world: The monitor and clock of a terminal whose first turn has finished.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monitor, _ = dispatch_world
    notify = monitor.notify_input_sent
    polls = []

    def notify_then_poll(terminal_id, **kwargs):
        """Publish the dispatch status, then poll as a concurrent reader can."""
        notify(terminal_id, **kwargs)
        polls.append(monitor.get_status(terminal_id))

    monkeypatch.setattr(monitor, "notify_input_sent", notify_then_poll)
    terminal_service.dispatch_input("term-1", "second task")
    assert polls == [PROCESSING]
    with pytest.raises(StepExecutionError) as waited:
        asyncio.run(agent_step._wait_for_completion("term-1", timeout=0))
    assert waited.value.kind == "timeout"


def test_a_first_task_with_no_turn_report_in_8_s_is_pasted_again(vibe_world, monkeypatch):
    """A worker's first task that Vibe does not report within 8 s is pasted again in full.

    ``assign`` and ``handoff`` confirm the first task with
    ``_confirm_worker_started_or_resubmit``. Vibe has no composer reader, so CAO cannot see
    whether the first paste still sits in Vibe's input box, and that path re-sends the whole
    task (``redeliver_dropped_message_with_boundary``). When only the Enter was swallowed,
    the two copies join: the known limit in ``docs/vibe-cli.md``.

    :param vibe_world: The monitor and clock of a terminal whose Vibe has started.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(terminal_service, "_DEFERRED_SUBMIT_CONFIRM_TIMEOUT", 0)
    monkeypatch.setattr(terminal_service, "_DEFERRED_SUBMIT_MAX_RESUBMITS", 1)
    task = "first task of the new worker"
    boundary = terminal_service.dispatch_input("term-1", task)
    started = asyncio.run(
        terminal_service._confirm_worker_started_or_resubmit(
            "term-1",
            task,
            None,
            None,
            None,
            dispatch_generation=boundary,
            pre_dispatch_status=TerminalStatus.IDLE,
        )
    )
    backend = terminal_service.get_backend()
    assert started is False
    assert [call.args[2] for call in backend.send_keys.call_args_list] == [task, task]
    backend.send_special_key.assert_not_called()


# -- Launch command ----------------------------------------------------------


def test_launch_scopes_cao_additions_to_the_terminal(cao_home):
    """Agent file and MCP overlay live in the terminal's directory, the session next to its logs.

    :param cao_home: Temporary CAO home.
    """
    profile = make_profile(
        system_prompt="You are the developer.",
        mcpServers={"cao-mcp-server": {"type": "stdio", "command": "cao-mcp-server", "args": []}},
    )
    provider = make_provider(agent_profile="developer_vibe", model="mistral-medium", effort="high")
    command = launch(provider, profile)
    root = cao_home / "tmp" / "vibe" / "term-1"

    assert shlex.split(command.split(" vibe ", 1)[1]) == [
        "--trust",
        "--auto-approve",
        "--model",
        "mistral-medium",
        "--thinking",
        "high",
        "--agent",
        "cao-term-1",
    ]
    env = launch_env(command)
    assert env["VIBE_EXPERIMENTAL_ENABLE_TAB_STATUS"] == "true"
    assert env["VIBE_SESSION_LOGGING__ENABLED"] == "true"
    sessions = cao_home / "logs" / "vibe" / "term-1" / "sessions"
    assert env["VIBE_SESSION_LOGGING__SAVE_DIR"] == str(sessions)
    assert json.loads(env["VIBE_AGENT_PATHS"]) == [str(root / "agents")]

    agent_file = root / "agents" / "cao-term-1.toml"
    agent = tomllib.loads(agent_file.read_text(encoding="utf-8"))
    assert agent["display_name"] == "developer_vibe"
    assert agent["instructions"] == "You are the developer."

    [server] = json.loads(env["VIBE_MCP_SERVERS"])
    assert server["name"] == "cao-mcp-server"
    assert server["transport"] == "stdio"
    assert server["env"]["CAO_TERMINAL_ID"] == "term-1"
    # The server entry reaches Vibe through a private file, not the typed command.
    assert "CAO_TERMINAL_ID" not in command
    for private in (root, sessions.parent, sessions):
        assert stat.S_IMODE(private.stat().st_mode) == 0o700
    for private in (agent_file, root / "mcp.json"):
        assert stat.S_IMODE(private.stat().st_mode) == 0o600


def test_launch_tightens_existing_private_directories(cao_home):
    """Private directories that exist before the launch with a looser mode end at ``0o700``.

    :param cao_home: Temporary CAO home.
    """
    private = [
        cao_home / "tmp" / "vibe" / "term-1",
        cao_home / "logs" / "vibe" / "term-1",
        cao_home / "logs" / "vibe" / "term-1" / "sessions",
    ]
    for directory in private:
        directory.mkdir(parents=True)
        directory.chmod(0o755)
    launch(make_provider())
    assert [oct(stat.S_IMODE(directory.stat().st_mode)) for directory in private] == ["0o700"] * 3


def test_launch_without_profile_adds_no_agent_or_servers(cao_home):
    """Without a profile Vibe starts on the user's own agent and MCP servers."""
    command = launch(make_provider())
    assert command.endswith(" vibe --trust --auto-approve")
    assert "VIBE_AGENT_PATHS" not in command
    assert "VIBE_MCP_SERVERS" not in command


def test_profile_model_is_used_when_no_launch_model_is_given(cao_home):
    """The profile's ``model`` goes to ``vibe --model`` when no launch override is set."""
    command = launch(
        make_provider(agent_profile="developer_vibe"), make_profile(model="devstral-small")
    )
    args = shlex.split(command.split(" vibe ", 1)[1])
    idx = args.index("--model")
    assert args[idx + 1] == "devstral-small"


def test_restricted_tools_put_the_security_prompt_first(cao_home):
    """A restricted tool list reaches Vibe only as prompt text, before the profile prompt."""
    provider = make_provider(agent_profile="developer_vibe", allowed_tools=["fs_read"])
    launch(provider, make_profile(system_prompt="Body"))
    agent_file = cao_home / "tmp" / "vibe" / "term-1" / "agents" / "cao-term-1.toml"
    instructions = tomllib.loads(agent_file.read_text(encoding="utf-8"))["instructions"]
    assert instructions.startswith(SECURITY_PROMPT)
    assert instructions.endswith("Body")


def test_url_mcp_server_is_refused(cao_home):
    """The provider passes only stdio MCP servers and names the one it cannot pass."""
    profile = make_profile(
        mcpServers={"remote": {"type": "http", "url": "https://example.test/mcp"}}
    )
    with pytest.raises(ProviderError, match="remote"):
        launch(make_provider(agent_profile="developer_vibe"), profile)


def test_mcp_command_is_one_argument_so_a_path_with_spaces_stays_whole(cao_home):
    """The command goes to Vibe as a one-item list: Vibe splits a command string at spaces.

    :param cao_home: Temporary CAO home.
    """
    profile = make_profile(
        mcpServers={"tools": {"command": "/My App/bin/cao-mcp-server", "args": ["--port", "0"]}}
    )
    command = launch(make_provider(agent_profile="developer_vibe"), profile)
    [server] = json.loads(launch_env(command)["VIBE_MCP_SERVERS"])
    assert server["command"] == ["/My App/bin/cao-mcp-server"]
    assert server["args"] == ["--port", "0"]


def test_mcp_server_with_an_empty_command_is_refused(cao_home):
    """An MCP server with an empty command fails the launch: Vibe would have nothing to run.

    :param cao_home: Temporary CAO home.
    """
    profile = make_profile(mcpServers={"tools": {"command": ""}})
    with pytest.raises(ProviderError, match="'tools' has an empty command"):
        launch(make_provider(agent_profile="developer_vibe"), profile)


@pytest.mark.parametrize(
    ("servers", "message"),
    [
        (
            {"db.prod": {"command": "a"}, "db_prod": {"command": "b"}},
            "'db_prod' becomes 'db_prod' in Vibe, as 'db.prod' does",
        ),
        ({"...": {"command": "a"}}, "'...' has no letter or digit"),
        (
            {"a" * 255: {"command": "a"}, "a" * 255 + ".b": {"command": "b"}},
            f"'{'a' * 255}.b' becomes '{'a' * 255}' in Vibe, as '{'a' * 255}' does",
        ),
    ],
    ids=["two-servers-one-vibe-name", "no-vibe-name", "cut-at-256-characters"],
)
def test_profile_mcp_server_without_a_vibe_name_of_its_own_is_refused(cao_home, servers, message):
    """A profile server whose Vibe name is empty or another profile server's fails the launch.

    Vibe would run the two servers as one, or refuse its whole configuration; nothing is typed.

    :param cao_home: Temporary CAO home.
    :param servers: The profile's MCP servers.
    :param message: Part of the error.
    """
    provider = make_provider(agent_profile="developer_vibe")
    with (
        fake_vibe(make_profile(mcpServers=servers)) as backend,
        patch.object(provider, "_wait_for_mcp_servers", AsyncMock(return_value=())),
        pytest.raises(ProviderError, match=re.escape(message)),
    ):
        asyncio.run(provider.initialize())
    backend.send_keys.assert_not_called()


def test_mcp_name_cut_at_256_characters_ends_as_vibe_reads_it_back(cao_home):
    """A Vibe name cut at 256 characters loses the ``_`` or ``-`` that the cut leaves at its end.

    Vibe normalizes the names in ``mcp.json`` once more, so with that character the server
    would register under another name than the one that CAO waits for.

    :param cao_home: Temporary CAO home.
    """
    name = "a" * 255 + ".b"
    profile = make_profile(mcpServers={name: {"command": "server"}})
    [(own, entry)] = make_provider()._mcp_servers(profile, frozenset({name}))
    assert (own, entry["name"]) == (True, "a" * 255)


def test_profile_mcp_server_keeps_its_vibe_name_whatever_the_merge_order(cao_home, caplog):
    """A profile server keeps its Vibe name although an agent-plugin server comes before it.

    :param cao_home: Temporary CAO home.
    :param caplog: Captured log records.
    """
    merged = make_profile(
        mcpServers={"db.prod": {"command": "plugin"}, "db_prod": {"command": "own"}}
    )
    with caplog.at_level(logging.WARNING, logger=MODULE):
        servers = make_provider()._mcp_servers(merged, frozenset({"db_prod"}))
    assert [(own, entry["name"], entry["command"]) for own, entry in servers] == [
        (True, "db_prod", ["own"])
    ]
    [warning] = vibe_warnings(caplog)
    assert "'db.prod' becomes 'db_prod' in Vibe, as 'db_prod' does" in warning


def test_missing_binary_is_a_provider_error(cao_home):
    """Without ``vibe`` on PATH the launch fails before anything is typed."""
    with pytest.raises(ProviderError, match="not on \\$PATH"):
        launch(make_provider(), which=None)


# -- Answer extraction -------------------------------------------------------


def session_dir(cao_home: Path) -> Path:
    """Return the directory of the recorded Vibe session of terminal ``term-1``.

    :param cao_home: Temporary CAO home.
    :returns: ``logs/vibe/term-1/sessions/unified/<session-id>`` under ``cao_home``.
    """
    return cao_home / "logs" / "vibe" / "term-1" / "sessions" / "unified" / "74301e7c"


def install_journal(cao_home: Path, lines: list, tail: str = "", watermark: int = 0) -> Path:
    """Write ``lines`` as the segment that the current generation of ``term-1`` names.

    The generation's snapshot is empty. Vibe numbers every journal record and reads a segment
    only when the numbers run on from the manifest's ``first_sequence``. The recorded
    segments keep only some records (``fixtures/VIBE_FIXTURES.md``), so their numbers have
    gaps: the lines are numbered again, on from the first line's ``sequence`` (1 without one).

    :param cao_home: Temporary CAO home.
    :param lines: Complete journal lines, each ending in a newline.
    :param tail: The start of a line that Vibe is still writing.
    :param watermark: Watermark of the snapshot.
    :returns: Path of the segment.
    """
    records = [json.loads(line) for line in lines]
    first = records[0].get("sequence", 1)
    segment = install_generation(session_dir(cao_home), first - 1, [], watermark=watermark)
    numbered = [
        json.dumps({**record, "sequence": first + index}) + "\n"
        for index, record in enumerate(records)
    ]
    segment.write_text("".join(numbered) + tail, encoding="utf-8")
    return segment


def message(entry_id: str, role: str, text: str) -> dict:
    """Return a history entry for a message with one text part.

    :param entry_id: Entry id.
    :param role: ``user`` or ``assistant``.
    :param text: Text of the message.
    :returns: The entry as Vibe stores it.
    """
    return {
        "id": entry_id,
        "type": "message",
        "role": role,
        "content": [{"type": "text", "text": text}],
    }


def write_projection_state(generation_dir: Path, sequence: int, watermark: int = 0) -> None:
    """Write a generation's ``projection-state.json`` as Vibe 3.2.0 writes it for a new session.

    The history lies in the chunks, so the document's own is empty. The bytes are those that
    Vibe's own ``_detach_projection_history`` and ``_write_document`` give
    (``vibe/_storage.py:6681``, ``:7082``), printed with its models, not recorded.

    :param generation_dir: Directory of the generation.
    :param sequence: Snapshot sequence of the generation.
    :param watermark: Watermark of the snapshot.
    """
    state = {
        "projection_state_version": 1,
        "session_id": "74301e7c",
        "snapshot": new_session_envelope()["state"],
        "snapshot_sequence": sequence,
        "watermark": watermark,
    }
    document = json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n"
    (generation_dir / "projection-state.json").write_text(document, encoding="utf-8")


def install_generation(
    session: Path, sequence: int, entries: list, parent=None, watermark: int = 0
) -> Path:
    """Write a compacted generation that ``CURRENT`` names, laid out as Vibe 3.2.0 does.

    The snapshot is one chunk, the runtime state records the parent session, and the manifest
    names the recovery segment that starts right after the snapshot.

    :param session: The session store, ``sessions/unified/<session-id>``.
    :param sequence: Snapshot sequence of the generation.
    :param entries: History entries of the snapshot.
    :param parent: Id of the parent session; None for a root session.
    :param watermark: Watermark of the snapshot.
    :returns: Path of the named recovery segment, which this does not write.
    """
    generation = f"{sequence:016d}"
    generation_dir = session / "generations" / generation
    generation_dir.mkdir(parents=True)
    for directory in ("chunks", "journal"):
        (session / directory).mkdir(exist_ok=True)
    (session / "chunks" / f"{generation}.json").write_text(json.dumps(entries), encoding="utf-8")
    segment = f"journal/{sequence + 1:016d}.jsonl"
    manifest = {
        "generation": generation,
        "projection_state": {"path": "projection-state.json", "chunks": [generation]},
        "runtime_state": {"path": "runtime-state.json"},
        "recovery_journal_segment": {"path": segment, "first_sequence": sequence + 1},
    }
    (generation_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    runtime = {"session_metadata": {"parent_session_id": parent}}
    (generation_dir / "runtime-state.json").write_text(json.dumps(runtime), encoding="utf-8")
    write_projection_state(generation_dir, sequence, watermark)
    (session / "CURRENT").write_text(json.dumps({"generation": generation}), encoding="utf-8")
    return session / segment


def test_hook_retry_keeps_the_answer_it_replaced(cao_home):
    """After a hook retry, the answer that Vibe discarded comes first, then the final one."""
    install_journal(cao_home, load_fixture(JOURNAL).splitlines(keepends=True))
    answer = make_provider().extract_last_message_from_script("pane text")
    assert answer == "hello-from-probe\n\nSKIPPED"


def test_an_answer_that_the_final_answer_repeats_comes_once(cao_home):
    """A final answer that only repeats the answer the hook sent back is not given twice.

    The recording keeps no watermarks (``fixtures/VIBE_FIXTURES.md``); Vibe reads a projection
    record only with one, so the records get rising ones.
    """
    records = [json.loads(line) for line in load_fixture(REPEATED_ANSWER_JOURNAL).splitlines()]
    lines = [
        json.dumps({**record, "payload": {**record["payload"], "watermark": index}}) + "\n"
        for index, record in enumerate(records)
    ]
    install_journal(cao_home, lines)
    assert make_provider().extract_last_message_from_script("pane text") == "FILES 9"


def test_two_consecutive_hook_retries_keep_both_discarded_answers(cao_home):
    """Two ``post_agent`` hook retries keep both discarded answers before the final one."""
    base_lines = load_fixture(JOURNAL).splitlines(keepends=True)
    user_idx = next(i for i, line in enumerate(base_lines) if '"role":"user"' in line)

    def _retry_msg(msg_id: str, text: str) -> str:
        op = {
            "op": "append_entry",
            "entry": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
                "outcome": {"type": "discarded", "cause": "retry"},
            },
        }
        return journal_record(op)

    final_op = final_answer_op()
    final_op["entry"].update(
        id="assistant-final", content=[{"type": "text", "text": "final-answer"}]
    )
    lines = [
        *base_lines[: user_idx + 1],
        _retry_msg("retry-1", "first-attempt"),
        _retry_msg("retry-2", "second-attempt"),
        journal_record(final_op),
    ]
    install_journal(cao_home, lines)
    assert (
        make_provider().extract_last_message_from_script("pane text")
        == "first-attempt\n\nsecond-attempt\n\nfinal-answer"
    )


def test_partial_multibyte_utf8_at_journal_tail_is_ignored(cao_home):
    """An incomplete UTF-8 character at the unfinished journal tail does not fail extraction.

    :param cao_home: Temporary CAO home.
    """
    segment = install_journal(cao_home, load_fixture(JOURNAL).splitlines(keepends=True))
    with segment.open("ab") as handle:
        handle.write(b'{"type":"projection_delta","payload":"' + "…".encode("utf-8")[:2])
    assert (
        make_provider().extract_last_message_from_script("pane text")
        == "hello-from-probe\n\nSKIPPED"
    )


def new_session_envelope() -> dict:
    """Return the ``set_envelope`` op that Vibe 3.2.0 writes for the state of a new session.

    Not recorded (the fixtures drop these ops, see ``fixtures/VIBE_FIXTURES.md``): Vibe's own
    models printed it. The op is ``SetEnvelopeOp`` (``vibe/_storage.py:1767``) as
    ``_append_record_locked`` serializes it (``_storage.py:4205``), for the state that
    ``_host.py:6438`` builds, with the ids and times of this test.

    :returns: A new copy of the op.
    """
    return {
        "op": "set_envelope",
        "state": {
            "format": "harness.public-session-state/v1",
            "session": {
                "id": "74301e7c",
                "rootSessionId": "74301e7c",
                "parentSessionId": None,
                "title": None,
                "titleSource": "auto",
                "preview": "",
                "status": {"type": "idle"},
                "createdAt": 1764700000000,
                "updatedAt": 1764700000000,
                "tokenUsage": None,
                "contextUsage": None,
            },
            "history": {
                "entries": [],
                "cursor": {"before": None, "after": None},
                "range": "latest",
            },
            "activeCallbacks": [],
            "latestTurn": None,
            "turnQueue": {"items": [], "paused": False, "maxItems": 32},
        },
    }


def final_answer_op() -> dict:
    """Return the fixture's delta that appends the final answer (``SKIPPED``)."""
    line = next(x for x in load_fixture(JOURNAL).splitlines() if '"SKIPPED"' in x)
    delta = json.loads(line)["payload"]["delta"]
    return next(op for op in delta if (op.get("entry") or {}).get("role") == "assistant")


def journal_record(op: dict, sequence: int | None = None) -> str:
    """Return one journal line that applies ``op``, numbered ``sequence`` when it is given.

    The record keeps the watermark of the last record in ``JOURNAL``, which Vibe allows.
    """
    record: dict = {
        "type": "projection_delta",
        "payload": {"watermark": JOURNAL_WATERMARK, "delta": [op]},
    }
    if sequence is not None:
        record["sequence"] = sequence
    return json.dumps(record) + "\n"


def later_answer(text: str) -> str:
    """Return a journal line that appends a later assistant message with ``text``."""
    op = final_answer_op()
    op["entry"].update(id="assistant-later", content=[{"type": "text", "text": text}])
    return journal_record(op)


def test_a_line_that_vibe_is_still_writing_is_not_read(cao_home):
    """The journal is read while Vibe appends to it: an unfinished last line is skipped."""
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, lines, tail=later_answer("partial")[:60])
    assert make_provider().extract_last_message_from_script("pane text").endswith("SKIPPED")


def test_an_answer_without_text_does_not_replace_the_answer(cao_home):
    """An assistant message with no text after the answer leaves the answer as it is."""
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, later_answer(" ")])
    assert make_provider().extract_last_message_from_script("pane text").endswith("SKIPPED")


def test_a_removed_answer_is_not_returned(cao_home):
    """The journal is a projection: an entry that Vibe removes is no longer the answer."""
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    remove = {"op": "remove_entry", "id": final_answer_op()["entry"]["id"]}
    install_journal(cao_home, [*lines, journal_record(remove)])
    assert make_provider().extract_last_message_from_script("pane text") == "hello-from-probe"


def recorded_user_message() -> list:
    """Return the lines of the recorded journal up to and including the user message."""
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    return lines[: next(i for i, line in enumerate(lines) if '"role":"user"' in line) + 1]


def discarded_answer(text: str, outcome) -> str:
    """Return a journal line that appends an assistant message with ``text`` and ``outcome``.

    :param text: Text of the message.
    :param outcome: Its ``outcome``; Vibe writes ``{"type": "discarded", "cause": ...}``.
    :returns: The journal line.
    """
    op = final_answer_op()
    op["entry"].update(
        id="assistant-discarded", content=[{"type": "text", "text": text}], outcome=outcome
    )
    return journal_record(op)


@pytest.mark.parametrize(
    "outcome",
    [
        {"type": "discarded", "cause": "failure"},
        {"type": "discarded", "cause": "interrupt"},
        {"type": "discarded", "cause": "steer"},
        "discarded",
    ],
    ids=["failure", "interrupt", "steer", "outcome-not-an-object"],
)
def test_text_that_vibe_discarded_is_no_answer(cao_home, outcome):
    """Text that Vibe discarded after a failure, an interrupt or a steer is not the answer.

    Only a hook retry keeps a discarded answer (see the retry tests). An outcome that is not an
    object is a malformed record.

    :param cao_home: Temporary CAO home.
    :param outcome: The ``outcome`` of the only assistant message.
    """
    install_journal(cao_home, [*recorded_user_message(), discarded_answer("partial", outcome)])
    match = "no answer" if isinstance(outcome, dict) else "entry outcome is not an object"
    with pytest.raises(OutputExtractionError, match=match):
        make_provider().extract_last_message_from_script("pane text")


@pytest.mark.parametrize(
    "discarded_first", [True, False], ids=["discarded-then-answer", "answer-then-discarded"]
)
def test_a_discarded_message_next_to_the_answer_is_left_out(cao_home, discarded_first):
    """Only the answer comes back when Vibe discarded a message before or after it.

    An interrupt discards the message that Vibe was writing; an answer before it in the turn
    stays the answer.

    :param cao_home: Temporary CAO home.
    :param discarded_first: Whether the discarded message comes before the answer.
    """
    pair = [
        discarded_answer("partial", {"type": "discarded", "cause": "interrupt"}),
        later_answer("final-answer"),
    ]
    if not discarded_first:
        pair.reverse()
    install_journal(cao_home, [*recorded_user_message(), *pair])
    assert make_provider().extract_last_message_from_script("pane text") == "final-answer"


def test_turn_without_an_answer_is_an_extraction_error(cao_home):
    """A journal that ends after the user message has no answer to return.

    :param cao_home: Temporary CAO home.
    """
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    user = next(i for i, line in enumerate(lines) if '"role":"user"' in line)
    install_journal(cao_home, lines[: user + 1])
    with pytest.raises(OutputExtractionError, match="^Vibe has written no answer"):
        make_provider().extract_last_message_from_script("pane text")


def test_new_message_after_an_answer_has_no_answer_yet(cao_home):
    """An answer to an earlier message is never returned for a newer one."""
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    user = next(line for line in lines if '"role":"user"' in line)
    install_journal(cao_home, [*lines, user])
    with pytest.raises(OutputExtractionError):
        make_provider().extract_last_message_from_script("pane text")


@pytest.mark.parametrize("journal", [False, True], ids=["no-journal", "no-current"])
def test_missing_journal_is_an_extraction_error(cao_home, journal):
    """Before Vibe publishes a session store's ``CURRENT``, there is nothing to return.

    Vibe opens a store only through ``CURRENT`` (``UnifiedSessionStore.exists``), so a store
    without it is no session yet, whatever its journal holds.

    :param cao_home: Temporary CAO home.
    :param journal: Whether a store without ``CURRENT`` has a journal with an answer.
    """
    if journal:
        segment = session_dir(cao_home) / "journal" / "0000000000000026.jsonl"
        segment.parent.mkdir(parents=True)
        segment.write_text("".join(load_fixture(JOURNAL).splitlines(keepends=True)), "utf-8")
    with pytest.raises(OutputExtractionError, match="^No Vibe root session under "):
        make_provider().extract_last_message_from_script("pane text")


def test_a_newer_store_without_current_does_not_hide_the_root_session(cao_home):
    """A newer session store without ``CURRENT``, such as a subagent's, is not read.

    Without ``CURRENT`` the store has no generation that could tell its parent session.

    :param cao_home: Temporary CAO home.
    """
    unified = session_dir(cao_home).parent
    root_segment = install_generation(
        unified / "root-session",
        10,
        [message("u1", "user", "task"), message("a1", "assistant", "root-answer")],
    )
    root_segment.write_text("", encoding="utf-8")
    child_segment = unified / "child-session" / "journal" / "0000000000000001.jsonl"
    child_segment.parent.mkdir(parents=True)
    child_segment.write_text(
        journal_record({"op": "append_entry", "entry": message("u2", "user", "subtask")}, 1)
        + journal_record({"op": "append_entry", "entry": message("a2", "assistant", "child")}, 2),
        encoding="utf-8",
    )
    child_mtime = child_segment.stat().st_mtime
    os.utime(root_segment, (child_mtime - 60, child_mtime - 60))
    assert make_provider().extract_last_message_from_script("pane text") == "root-answer"


@pytest.mark.parametrize(
    ("first_sequence", "sequences", "error"),
    [
        (21, [22, 23], "sequence gap: expected 21, got 22"),
        (21, [21, 23], "sequence gap: expected 22, got 23"),
        (True, [1, 2], "first_sequence is not a record number: True"),
        (0, [0, 1], "first_sequence is not a record number: 0"),
        (1, [True, 2], "sequence gap: expected 1, got True"),
    ],
    ids=[
        "first-record-lost",
        "record-lost-inside",
        "first-sequence-true",
        "first-sequence-zero",
        "record-sequence-true",
    ],
)
def test_a_segment_whose_records_do_not_run_on_is_an_extraction_error(
    cao_home, first_sequence, sequences, error
):
    """A gap in the record numbers of the named segment fails the read.

    Vibe numbers every record from the manifest's ``first_sequence`` (at least 1) on and reads
    a segment only without a gap (``_read_journal``). A lost record can be the new user
    message, and the snapshot's answer would then pass for the answer to it.

    :param cao_home: Temporary CAO home.
    :param first_sequence: The manifest's ``first_sequence``.
    :param sequences: Numbers of the records in the segment.
    :param error: Part of the error.
    """
    session = session_dir(cao_home)
    previous = [message("u1", "user", "task"), message("a1", "assistant", "previous-answer")]
    segment = install_generation(session, 20, previous)
    manifest_path = session / "generations" / f"{20:016d}" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["recovery_journal_segment"]["first_sequence"] = first_sequence
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    notice = {"op": "append_entry", "entry": {"id": "hook-notice", "type": "notice"}}
    segment.write_text("".join(journal_record(notice, n) for n in sequences), encoding="utf-8")
    with pytest.raises(OutputExtractionError, match=re.escape(error)) as exc_info:
        make_provider().extract_last_message_from_script("pane text")
    assert isinstance(exc_info.value.__cause__, ValueError)


def test_a_newer_subagent_session_does_not_supply_the_answer(cao_home):
    """The answer comes from the root session, also when a subagent's session wrote later.

    Vibe stores a subagent's session next to the root's and records the parent in it.

    :param cao_home: Temporary CAO home.
    """
    unified = session_dir(cao_home).parent
    root_segment = install_generation(
        unified / "root-session",
        10,
        [message("u1", "user", "task"), message("a1", "assistant", "root-answer")],
    )
    child_segment = install_generation(
        unified / "child-session",
        10,
        [message("u2", "user", "subtask"), message("a2", "assistant", "child-answer")],
        parent="root-session",
    )
    root_segment.write_text("", encoding="utf-8")
    child_segment.write_text("", encoding="utf-8")
    child_mtime = child_segment.stat().st_mtime
    os.utime(root_segment, (child_mtime - 60, child_mtime - 60))
    assert make_provider().extract_last_message_from_script("pane text") == "root-answer"


@pytest.mark.parametrize("source", ["set-history-entries", "snapshot"])
def test_entries_that_share_an_id_are_all_kept(cao_home, source):
    """Entries that share an id all stay, in order: a repeated user message leaves no answer.

    Vibe repeats a user message under its id on the subagent catch-up path and then writes the
    whole history as one ``set_history_entries`` op; a snapshot keeps both copies too.

    :param cao_home: Temporary CAO home.
    :param source: Where the history with the repeated message comes from.
    """
    history = [
        message("u1", "user", "task"),
        message("a1", "assistant", "answer"),
        message("u1", "user", "task"),
    ]
    if source == "set-history-entries":
        lines = load_fixture(JOURNAL).splitlines(keepends=True)
        replace = {"op": "set_history_entries", "entries": history}
        install_journal(cao_home, [*lines, journal_record(replace)])
    else:
        install_generation(session_dir(cao_home), 10, history).write_text("", encoding="utf-8")
    with pytest.raises(OutputExtractionError, match="^Vibe has written no answer"):
        make_provider().extract_last_message_from_script("pane text")


@pytest.mark.parametrize("gone", ["named-segment", "current-manifest", "projection-state"])
def test_a_gone_generation_record_is_an_extraction_error(cao_home, gone):
    """A manifest that ``CURRENT`` names, or its segment or projection state, being gone fails.

    Vibe keeps the generation and the segment before them. Reading those instead would give
    the answer before the last one as the last one, with no error to retry on.

    :param cao_home: Temporary CAO home.
    :param gone: The record that is missing.
    """
    session = session_dir(cao_home)
    previous = [message("u1", "user", "task"), message("a1", "assistant", "previous-answer")]
    named_segment = install_generation(session, 20, previous)
    # The segment of the generation before, which Vibe keeps.
    (session / "journal" / "0000000000000011.jsonl").write_text("", encoding="utf-8")
    if gone == "current-manifest":
        named_segment.write_text("", encoding="utf-8")
        current = {"generation": "0000000000000030"}
        (session / "CURRENT").write_text(json.dumps(current), encoding="utf-8")
    if gone == "projection-state":
        named_segment.write_text("", encoding="utf-8")
        (session / "generations" / f"{20:016d}" / "projection-state.json").unlink()
    with pytest.raises(
        OutputExtractionError, match="Failed to read Vibe session journal"
    ) as exc_info:
        make_provider().extract_last_message_from_script("pane text")
    assert isinstance(exc_info.value.__cause__, FileNotFoundError)


def test_compacted_generation_projection_chunks_are_extracted(cao_home):
    """Compacted ``CURRENT`` generation chunks supply history before recovery journal segments.

    :param cao_home: Temporary CAO home.
    """
    session = session_dir(cao_home)
    (session / "generations" / "0000000000000101").mkdir(parents=True)
    (session / "chunks").mkdir()
    (session / "journal").mkdir()
    (session / "CURRENT").write_text(
        json.dumps({"generation": "0000000000000101"}), encoding="utf-8"
    )
    manifest = {
        "generation": "0000000000000101",
        "projection_state": {"path": "projection-state.json", "chunks": ["chunk-a"]},
        "runtime_state": {"path": "runtime-state.json"},
        "recovery_journal_segment": {
            "path": "/elsewhere/journal/0000000000000101.jsonl",
            "first_sequence": 101,
        },
    }
    (session / "generations" / "0000000000000101" / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    (session / "generations" / "0000000000000101" / "runtime-state.json").write_text(
        json.dumps({"session_metadata": {"parent_session_id": None}}), encoding="utf-8"
    )
    write_projection_state(session / "generations" / "0000000000000101", 100)
    chunk_entries = [
        {
            "id": "u1",
            "type": "message",
            "role": "user",
            "content": [{"type": "text", "text": "hi"}],
        },
        {
            "id": "a1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "compacted-answer"}],
        },
    ]
    (session / "chunks" / "chunk-a.json").write_text(json.dumps(chunk_entries), encoding="utf-8")
    # Pre-recovery segment must be ignored once the generation snapshot is loaded.
    (session / "journal" / "0000000000000050.jsonl").write_text(
        journal_record({"op": "remove_entry", "id": "a1"}), encoding="utf-8"
    )
    (session / "journal" / "0000000000000101.jsonl").write_text(
        journal_record(new_session_envelope(), sequence=101), encoding="utf-8"
    )
    assert make_provider().extract_last_message_from_script("pane text") == "compacted-answer"


def test_missing_compacted_chunk_is_an_extraction_error(cao_home):
    """A chunk that ``manifest.json`` names but that is gone is an extraction error.

    :param cao_home: Temporary CAO home.
    """
    session = session_dir(cao_home)
    install_generation(session, 100, []).write_text("", encoding="utf-8")
    (session / "chunks" / "0000000000000100.json").unlink()
    with pytest.raises(
        OutputExtractionError, match="Failed to read Vibe session journal"
    ) as exc_info:
        make_provider().extract_last_message_from_script("pane text")
    assert isinstance(exc_info.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize(
    ("record", "cause"),
    [
        ({"type": "projection_delta"}, KeyError),
        ({"type": "projection_delta", "payload": {"delta": []}}, KeyError),
        ({"type": "projection_delta", "payload": {"watermark": 0}}, KeyError),
        ({"type": "projection_delta", "payload": None}, TypeError),
        (
            {
                "type": "projection_delta",
                "payload": {"watermark": 0, "delta": [{"op": "append_entry", "entry": "text"}]},
            },
            AttributeError,
        ),
        (
            {
                "type": "projection_delta",
                "payload": {
                    "watermark": 0,
                    "delta": [{"op": "replace_entry", "id": "a1", "entry": {}}],
                },
            },
            ValueError,
        ),
        (
            {
                "type": "projection_delta",
                "payload": {"watermark": 0, "delta": [{"op": "remove_entry", "id": "a1"}]},
            },
            ValueError,
        ),
        ({"type": "session_relocated", "payload": {"watermark": 0}}, KeyError),
        ({"type": "projection_advanced", "payload": {"watermark": 0, "snapshot": {}}}, KeyError),
    ],
    ids=[
        "no-payload",
        "no-watermark",
        "no-delta",
        "null-payload",
        "entry-not-an-object",
        "replace-of-an-absent-entry",
        "remove-of-an-absent-entry",
        "relocation-without-delta",
        "snapshot-without-history",
    ],
)
def test_malformed_journal_record_is_an_extraction_error(cao_home, record, cause):
    """A malformed projection record is an extraction error chained to its cause.

    The record lacks its ``payload``, ``watermark``, ``delta`` or snapshot history (Vibe's
    models need each), puts a value that is not an object in place of an entry, or replaces
    or removes an entry that is not there (Vibe rejects that too).

    :param cao_home: Temporary CAO home.
    :param record: The malformed journal record.
    :param cause: Exception type that reading ``record`` raises.
    """
    install_journal(cao_home, [json.dumps(record) + "\n"])
    with pytest.raises(
        OutputExtractionError, match="Failed to read Vibe session journal"
    ) as exc_info:
        make_provider().extract_last_message_from_script("pane text")
    assert isinstance(exc_info.value.__cause__, cause)


@pytest.mark.parametrize(
    "op",
    [
        {"entry": message("user-2", "user", "next task")},
        {"op": "append_message", "entry": message("user-2", "user", "next task")},
        {"op": "set_envelope", "state": None},
    ],
    ids=["no-op", "unknown-op", "envelope-without-state"],
)
def test_a_delta_op_that_vibe_does_not_write_is_an_extraction_error(cao_home, op):
    """An op that is missing, unknown, or an envelope without its state stops the read.

    Vibe writes five ops. Skipped, a malformed op after an answer can be the next user message,
    and the answer before it would come back as the answer to that message.

    :param cao_home: Temporary CAO home.
    :param op: The malformed op, after the recorded turn's answer.
    """
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, journal_record(op)])
    with pytest.raises(
        OutputExtractionError, match="Failed to read Vibe session journal"
    ) as exc_info:
        make_provider().extract_last_message_from_script("pane text")
    assert isinstance(exc_info.value.__cause__, ValueError)


def test_an_envelope_op_keeps_the_answer(cao_home):
    """``set_envelope`` sets the session fields around the history, so the answer stays.

    The recorded journals drop these ops (``fixtures/VIBE_FIXTURES.md``), so the op is the one
    that Vibe 3.2.0 writes for a new session: ``SetEnvelopeOp`` (``vibe/_storage.py:1767``),
    serialized as ``_storage.py:4205`` does (:func:`new_session_envelope`).

    :param cao_home: Temporary CAO home.
    """
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, journal_record(new_session_envelope())])
    answer = make_provider().extract_last_message_from_script("pane text")
    assert answer == "hello-from-probe\n\nSKIPPED"


@pytest.mark.parametrize(
    "record_type", [None, "projection_rewritten"], ids=["no-type", "unknown-type"]
)
def test_a_journal_record_of_a_type_that_vibe_does_not_write_is_an_extraction_error(
    cao_home, record_type
):
    """A record without a type, or of a type that Vibe 3.2.0 does not write, stops the read.

    Skipped, such a record after an answer can carry the next user message, and the answer
    before it would come back as the answer to that message.

    :param cao_home: Temporary CAO home.
    :param record_type: The record's ``type``; None leaves it out.
    """
    user = {"op": "append_entry", "entry": message("user-2", "user", "next task")}
    record = json.loads(journal_record(user))
    if record_type is None:
        del record["type"]
    else:
        record["type"] = record_type
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, json.dumps(record) + "\n"])
    with pytest.raises(
        OutputExtractionError, match="Failed to read Vibe session journal"
    ) as exc_info:
        make_provider().extract_last_message_from_script("pane text")
    assert isinstance(exc_info.value.__cause__, ValueError)


@pytest.mark.parametrize(
    "record_type",
    [
        "command_reserved",
        "core_input",
        "action_intent",
        "action_result",
        "process_operation_dispatched",
        "process_state_changed",
        "process_notification_submitted",
        "callback_registered",
        "callback_resolved",
        "receipt_succeeded",
        "receipt_failed",
    ],
)
def test_a_record_that_leaves_the_history_keeps_the_answer(cao_home, record_type):
    """The other eleven record types that Vibe 3.2.0 writes leave the history as it is.

    Vibe writes 14 record types (``_PAYLOAD_TYPES``, ``vibe/_storage.py:2379``). Its replay
    changes the history only for the three projection records (``_storage.py:6177-6232``).

    :param cao_home: Temporary CAO home.
    :param record_type: One of the eleven types.
    """
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, json.dumps({"type": record_type, "payload": {}}) + "\n"])
    answer = make_provider().extract_last_message_from_script("pane text")
    assert answer == "hello-from-probe\n\nSKIPPED"


def test_a_projection_advanced_record_replaces_the_history(cao_home):
    """``projection_advanced`` holds the whole projection, whose history replaces the entries.

    Vibe 3.2.0 replays it so (``vibe/_storage.py:6177``) but writes none:
    ``advance_projection`` (``_storage.py:4962``) has no caller. The payload is a
    ``ProjectionAdvancedPayloadV1`` (``_storage.py:2263``), whose snapshot is a whole state.
    Its watermark is above the recorded last one.

    :param cao_home: Temporary CAO home.
    """
    snapshot = new_session_envelope()["state"]
    snapshot["history"]["entries"] = [
        message("user-2", "user", "next task"),
        message("assistant-2", "assistant", "advanced-answer"),
    ]
    payload = {"watermark": JOURNAL_WATERMARK + 1, "snapshot": snapshot}
    advanced = {"type": "projection_advanced", "payload": payload}
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, json.dumps(advanced) + "\n"])
    assert make_provider().extract_last_message_from_script("pane text") == "advanced-answer"


def test_a_session_relocated_record_applies_its_history_delta(cao_home):
    """``session_relocated`` changes the history with its delta, as ``projection_delta`` does.

    Vibe writes it when the session moves to another workspace or its metadata changes
    (``vibe/_storage.py:4995-5032``) and replays its delta (``_storage.py:6213``). Its
    watermark is above the recorded last one.

    :param cao_home: Temporary CAO home.
    """
    remove = {"op": "remove_entry", "id": final_answer_op()["entry"]["id"]}
    relocated = {
        "type": "session_relocated",
        "payload": {
            "metadata": {},
            "plugin_lock": {},
            "watermark": JOURNAL_WATERMARK + 1,
            "delta": [remove],
        },
    }
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, json.dumps(relocated) + "\n"])
    assert make_provider().extract_last_message_from_script("pane text") == "hello-from-probe"


@pytest.mark.parametrize("kind", ["projection_delta", "session_relocated", "projection_advanced"])
def test_a_projection_record_whose_watermark_goes_back_is_an_extraction_error(cao_home, kind):
    """A projection record below the watermark of the last one applied fails the read.

    Vibe rejects it too (``vibe/_storage.py:6178``, ``:6188``, ``:6214``): it holds an
    older history. Here the record at watermark 1, after the recorded 32, would give the
    answer that the hook retry discarded, or a stale one.

    :param cao_home: Temporary CAO home.
    :param kind: Type of the projection record.
    """
    remove = {"op": "remove_entry", "id": final_answer_op()["entry"]["id"]}
    payload: dict = {"watermark": 1, "delta": [remove]}
    if kind == "projection_advanced":
        snapshot = new_session_envelope()["state"]
        snapshot["history"]["entries"] = [message("assistant-1", "assistant", "stale-answer")]
        payload = {"watermark": 1, "snapshot": snapshot}
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, json.dumps({"type": kind, "payload": payload}) + "\n"])
    with pytest.raises(OutputExtractionError, match="watermark went back: 1 after 32") as exc_info:
        make_provider().extract_last_message_from_script("pane text")
    assert isinstance(exc_info.value.__cause__, ValueError)


def test_a_record_below_the_snapshot_watermark_is_an_extraction_error(cao_home):
    """The first record of the segment may not go below the watermark of the snapshot.

    Vibe starts its replay at the watermark in the generation's ``projection-state.json``
    (``vibe/_storage.py:6178-6232``). The recorded segment starts at 11; this snapshot has 12.

    :param cao_home: Temporary CAO home.
    """
    install_journal(cao_home, load_fixture(JOURNAL).splitlines(keepends=True), watermark=12)
    with pytest.raises(OutputExtractionError, match="watermark went back: 11 after 12"):
        make_provider().extract_last_message_from_script("pane text")


@pytest.mark.parametrize("kind", ["projection_delta", "session_relocated"])
def test_a_record_with_an_empty_delta_keeps_the_watermark(cao_home, kind):
    """A record with an empty delta does not raise the watermark that the next record needs.

    It changes only facts or the session's place, and Vibe then keeps the watermark
    (``vibe/_storage.py:6190``, ``:6220``): a later record may lie between the two.

    :param cao_home: Temporary CAO home.
    :param kind: Type of the record with the empty delta.
    """
    empty = {"type": kind, "payload": {"watermark": 40, "delta": []}}
    remove = {"op": "remove_entry", "id": final_answer_op()["entry"]["id"]}
    later = {"type": "projection_delta", "payload": {"watermark": 33, "delta": [remove]}}
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, json.dumps(empty) + "\n", json.dumps(later) + "\n"])
    assert make_provider().extract_last_message_from_script("pane text") == "hello-from-probe"


@pytest.mark.parametrize("delta", [None, False, 0], ids=["null", "false", "zero"])
@pytest.mark.parametrize("kind", ["projection_delta", "session_relocated"])
def test_a_delta_that_is_not_a_list_is_an_extraction_error(cao_home, kind, delta):
    """A ``delta`` that is not a list fails the read, also when it is falsy.

    Vibe's models need a tuple of ops (``ProjectionDelta``, ``vibe/_storage.py:1804``), which
    the journal holds as a list. Read as an empty delta, a null, false or zero one would keep
    the answer before it. An empty list stays valid
    (:func:`test_a_record_with_an_empty_delta_keeps_the_watermark`).

    :param cao_home: Temporary CAO home.
    :param kind: Type of the projection record.
    :param delta: The value in place of the list.
    """
    record = {"type": kind, "payload": {"watermark": JOURNAL_WATERMARK + 1, "delta": delta}}
    lines = load_fixture(JOURNAL).splitlines(keepends=True)
    install_journal(cao_home, [*lines, json.dumps(record) + "\n"])
    with pytest.raises(OutputExtractionError, match="delta is not a list") as exc_info:
        make_provider().extract_last_message_from_script("pane text")
    assert isinstance(exc_info.value.__cause__, ValueError)


# -- Capabilities and lifecycle ----------------------------------------------


def test_capabilities():
    """Model and effort are applied; one Enter submits; input waits while Vibe asks."""
    assert VibeCliProvider.honors_model(None, None, "mistral-medium") is True
    assert VibeCliProvider.honors_effort(None, None) is True
    provider = make_provider()
    assert provider.paste_enter_count == 1
    assert provider.blocks_orchestrated_input_while_waiting_user_answer is True
    assert provider.exit_cli() == "/exit"


def test_mode_last_fails_instead_of_returning_pane_rows(cao_home, monkeypatch):
    """With no answer in the session store, ``mode=last`` fails; pane rows are never the answer.

    Vibe draws in the alternate screen, so the pane holds only rows of its TUI, which the raw
    fallback of ``get_output`` would return as the agent's answer.

    :param cao_home: Temporary CAO home.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    provider = make_provider()
    backend = MagicMock(max_history_lines=50000)
    backend.get_history.return_value = "Vibe TUI rows"
    metadata = {"tmux_session": "cao-session", "tmux_window": "window-0"}
    monkeypatch.setattr(terminal_service, "get_terminal_metadata", lambda _id: metadata)
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(terminal_service.status_monitor, "get_buffer", lambda _id: "Vibe TUI rows")
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda _id: provider)
    with pytest.raises(OutputExtractionError, match="could not extract a publishable response"):
        terminal_service.get_output("term-1", terminal_service.OutputMode.LAST)
    assert provider.allow_raw_transcript_fallback is False


def test_e2e_vibe_fixture_needs_a_login_file_that_the_pane_finds(tmp_path, monkeypatch):
    """The e2e ``require_vibe`` fixture skips unless the Vibe home holds a login file.

    CAO forwards ``HOME`` to the panes it creates but not ``MISTRAL_API_KEY``
    (``TmuxClient._forwarded_server_env``), so an exported key alone does not log the e2e
    Vibe in. The fixture body is called directly, as in ``test_ephemeral_e2e_environment.py``.

    :param tmp_path: Temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from test.e2e import conftest as e2e

    source_home = tmp_path / "vibe-home"
    source_home.mkdir()
    server = SimpleNamespace(home_dir=tmp_path / "server-home")
    server.home_dir.mkdir()
    monkeypatch.setattr(e2e, "_cli_available", lambda command: True)
    monkeypatch.setenv("MISTRAL_API_KEY", "placeholder")
    monkeypatch.setenv("VIBE_HOME", str(source_home))
    with pytest.raises(pytest.skip.Exception, match="not set up"):
        e2e.require_vibe.__wrapped__(server)

    (source_home / ".env").touch()
    e2e.require_vibe.__wrapped__(server)
    assert (server.home_dir / ".vibe" / ".env").readlink() == source_home / ".env"


def test_e2e_vibe_fixture_links_a_relative_vibe_home_by_its_full_path(tmp_path, monkeypatch):
    """A relative ``VIBE_HOME`` is linked by its full path, so the link works in the test home.

    The target of a relative symlink is read from the link's own directory, not from the
    directory that the fixture ran in.

    :param tmp_path: Temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from test.e2e import conftest as e2e

    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel_vibe").mkdir()
    (tmp_path / "rel_vibe" / ".env").touch()
    server = SimpleNamespace(home_dir=tmp_path / "server-home")
    server.home_dir.mkdir()
    monkeypatch.setattr(e2e, "_cli_available", lambda command: True)
    monkeypatch.setenv("VIBE_HOME", "rel_vibe")
    e2e.require_vibe.__wrapped__(server)
    assert (server.home_dir / ".vibe" / ".env").is_file()


def test_cleanup_keeps_the_session_and_removes_the_rest(cao_home):
    """Cleanup deletes the agent file and MCP overlay; the session, the agent's chat, stays.

    :param cao_home: Temporary CAO home.
    """
    provider = make_provider(agent_profile="developer_vibe")
    launch(provider, make_profile(system_prompt="Body"))
    provider.cleanup()
    assert not (cao_home / "tmp" / "vibe" / "term-1").exists()
    assert (cao_home / "logs" / "vibe" / "term-1" / "sessions").is_dir()


def test_cleanup_reports_whether_the_launch_files_are_gone(cao_home, caplog):
    """Cleanup returns False while the directory cannot be deleted, so the caller can retry.

    :param cao_home: Temporary CAO home.
    :param caplog: Captured log records.
    """
    provider = make_provider(agent_profile="developer_vibe")
    launch(provider, make_profile(system_prompt="Body"))
    root = cao_home / "tmp" / "vibe" / "term-1"
    with (
        patch(f"{MODULE}.shutil.rmtree", side_effect=PermissionError(13, "Permission denied")),
        caplog.at_level(logging.WARNING, logger=MODULE),
    ):
        assert provider.cleanup() is False
    assert root.is_dir()
    [warning] = vibe_warnings(caplog)
    assert str(root) in warning
    assert provider.cleanup() is True
    assert not root.exists()
    assert provider.cleanup() is True


def test_initialize_waits_for_mcp_server_registration(cao_home):
    """``initialize()`` waits for declared MCP servers to publish or touch descriptors.

    Each descriptor scan, the baseline and every poll, runs off the event loop's thread.

    :param cao_home: Temporary CAO home.
    """
    profile = make_profile(mcpServers={"cao-mcp-server": {"command": "cao-mcp"}})
    cache_dir = cao_home / "logs" / "vibe" / "term-1" / "mcp-descriptors" / "unified" / "v2"
    cache_dir.mkdir(parents=True)
    # A pre-existing untouched descriptor from another fingerprint must not count.
    (cache_dir / "stale.json").write_text(
        json.dumps(
            {
                "sourceName": "cao-mcp-server",
                "lastUsedAt": "2026-12-18T00:00:00Z",
                "descriptors": [],
            }
        ),
        encoding="utf-8",
    )
    events: list[str] = []

    async def run_success(backend: MagicMock) -> None:
        """Start ``term-1``; Vibe writes its descriptor record once the launch line is typed.

        :param backend: The fake backend that the launch line is typed into.
        """
        provider = make_provider(agent_profile="developer_vibe")
        launched = asyncio.Event()
        # initialize() reads the descriptor baseline before it types the launch line.
        backend.send_keys.side_effect = lambda *args: launched.set()
        read_stamps = provider._read_mcp_descriptor_stamps
        scan_threads: list[int] = []

        def record_scan_thread() -> dict:
            """Record the thread of a descriptor scan, then scan.

            :returns: The stamps that the real scan returns.
            """
            scan_threads.append(threading.get_ident())
            return read_stamps()

        async def write_registration():
            """Write the descriptor record of ``cao-mcp-server`` after the launch line is typed."""
            await launched.wait()
            payload = {
                "sourceName": "cao-mcp-server",
                "lastUsedAt": "2026-12-18T11:27:12.432732Z",
                "descriptors": [{"remoteName": "assign"}],
            }
            # Atomic dotfile temp writes must be ignored until replaced into place.
            (cache_dir / ".12bee.json.tmp").write_text(json.dumps(payload), encoding="utf-8")
            await asyncio.sleep(0.02)
            events.append("discovered")
            (cache_dir / "12bee.json").write_text(json.dumps(payload), encoding="utf-8")

        writer = asyncio.create_task(write_registration())
        with patch.object(provider, "_read_mcp_descriptor_stamps", record_scan_thread):
            assert await provider.initialize() is True
        events.append("initialized")
        await writer
        # The baseline and at least one poll, none of them on this event-loop thread.
        assert len(scan_threads) >= 2
        assert threading.get_ident() not in scan_threads

    with fake_vibe(profile) as backend:
        asyncio.run(run_success(backend))
    assert events == ["discovered", "initialized"]

    timeout_provider = VibeCliProvider(
        "term-2", "cao-session", "window-0", agent_profile="developer_vibe"
    )
    with (
        fake_vibe(profile),
        patch.object(timeout_provider, "get_init_timeout", return_value=0.05),
        pytest.raises(TimeoutError, match="MCP"),
    ):
        asyncio.run(timeout_provider.initialize())


def test_parallel_terminal_mcp_descriptor_does_not_satisfy_wait(cao_home):
    """A descriptor that Vibe writes for another terminal does not end this terminal's MCP wait.

    Both terminals declare ``cao-mcp-server``. ``term-2`` is already waiting when Vibe in
    ``term-1`` registers it: ``term-1`` starts, ``term-2`` still times out.

    :param cao_home: Temporary CAO home.
    """
    profile = make_profile(mcpServers={"cao-mcp-server": {"command": "cao-mcp"}})
    first = make_provider(agent_profile="developer_vibe")
    second = VibeCliProvider("term-2", "cao-session", "window-1", agent_profile="developer_vibe")

    async def start_second_then_first(backend: MagicMock) -> None:
        """Start ``term-2``; once it has typed its launch line, start ``term-1``.

        :param backend: The fake backend that both terminals type into.
        """
        waiting = asyncio.create_task(second.initialize())
        # term-2 reads its descriptor baseline before it types the launch line.
        while not backend.send_keys.called and not waiting.done():
            await asyncio.sleep(0.01)
        assert await first.initialize() is True
        with pytest.raises(TimeoutError, match="cao-mcp-server"):
            await waiting

    with (
        fake_vibe(profile, registers={"window-0": ["cao-mcp-server"]}) as backend,
        patch.object(second, "get_init_timeout", return_value=0.5),
    ):
        asyncio.run(start_second_then_first(backend))


def test_mcp_timeout_lists_only_unregistered_servers(cao_home):
    """The MCP timeout names the declared servers that did not register, and only those.

    :param cao_home: Temporary CAO home.
    """
    profile = make_profile(
        mcpServers={"cao-mcp-server": {"command": "cao-mcp"}, "slow-mcp": {"command": "slow-mcp"}}
    )
    provider = make_provider(agent_profile="developer_vibe")
    with (
        fake_vibe(profile, registers={"window-0": ["cao-mcp-server"]}),
        patch.object(provider, "get_init_timeout", return_value=0.2),
        pytest.raises(TimeoutError, match="slow-mcp") as exc_info,
    ):
        asyncio.run(provider.initialize())
    assert "cao-mcp-server" not in str(exc_info.value)
    # Copilot 5116296680: a declared provider_not_ready, not a bare TimeoutError (unknown)
    assert type(exc_info.value) is TimeoutError
    assert start_failure_of(exc_info.value).as_fields() == {
        "reason": "provider_not_ready",
        "provider": "vibe",
        "init_timeout_follows_setting": True,
        "init_timeout_setting": "server",
    }


def test_mcp_timeout_names_the_profile_init_timeout_it_followed(cao_home):
    """A profile's own ``provider_init_timeout`` bounds the MCP wait: the failure names it."""
    profile = make_profile(
        mcpServers={"slow-mcp": {"command": "slow-mcp"}}, provider_init_timeout=1
    )
    provider = make_provider(agent_profile="developer_vibe")
    with (
        fake_vibe(profile, registers={"window-0": []}),
        pytest.raises(TimeoutError, match="slow-mcp") as exc_info,
    ):
        asyncio.run(provider.initialize())
    assert start_failure_of(exc_info.value).as_headers() == {
        "X-CAO-Start-Reason": "provider_not_ready",
        "X-CAO-Start-Provider": "vibe",
        "X-CAO-Start-Init-Timeout-Follows-Setting": "true",
        "X-CAO-Start-Init-Timeout-Seconds": "1",
        "X-CAO-Start-Init-Timeout-Setting": "profile",
    }


def vibe_warnings(caplog: pytest.LogCaptureFixture) -> list:
    """Return the messages that the Vibe provider logged at ``WARNING`` or above.

    :param caplog: Captured log records.
    :returns: The formatted messages, oldest first.
    """
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == MODULE and record.levelno >= logging.WARNING
    ]


def test_unregistered_plugin_mcp_server_is_a_warning_not_a_wait(cao_home, caplog):
    """A merged agent-plugin server that never registers does not hold up the start.

    The profile's own server registers and the plugin's never does: ``initialize()`` returns
    long before its 60 s deadline and logs a warning that names the terminal and the plugin server.

    :param cao_home: Temporary CAO home.
    :param caplog: Captured log records.
    """
    profile = make_profile(mcpServers={"cao-mcp-server": {"command": "cao-mcp"}})
    provider = make_provider(agent_profile="developer_vibe")
    with (
        fake_vibe(
            profile, registers={"window-0": ["cao-mcp-server"]}, plugin_servers=["plugin-tools"]
        ),
        patch.object(provider, "get_init_timeout", return_value=60),
        caplog.at_level(logging.WARNING, logger=MODULE),
    ):
        assert asyncio.run(asyncio.wait_for(provider.initialize(), timeout=10)) is True
    [warning] = vibe_warnings(caplog)
    assert "term-1" in warning
    assert "plugin-tools" in warning
    assert "cao-mcp-server" not in warning


def test_plugin_mcp_server_alone_is_not_waited_for(cao_home, caplog):
    """A profile without MCP servers of its own starts although its plugin server never registers.

    :param cao_home: Temporary CAO home.
    :param caplog: Captured log records.
    """
    provider = make_provider(agent_profile="developer_vibe")
    with (
        fake_vibe(make_profile(), plugin_servers=["plugin-tools"]),
        patch.object(provider, "get_init_timeout", return_value=60),
        caplog.at_level(logging.WARNING, logger=MODULE),
    ):
        assert asyncio.run(asyncio.wait_for(provider.initialize(), timeout=10)) is True
    [warning] = vibe_warnings(caplog)
    assert "term-1" in warning
    assert "plugin-tools" in warning


@pytest.mark.parametrize(
    "plugin_servers",
    [["plugin-tools"], ["plugin-tools", "cao-mcp-server"]],
    ids=["other-name", "same-name-as-profile-server"],
)
def test_mcp_timeout_names_only_profile_servers(cao_home, plugin_servers):
    """A profile server that never registers fails the start; the plugin server is not named.

    A plugin server with the name of a profile server is not delivered (the profile wins), so
    the wait for that name stays a hard one.

    :param cao_home: Temporary CAO home.
    :param plugin_servers: The servers that installed agent plugins deliver.
    """
    profile = make_profile(mcpServers={"cao-mcp-server": {"command": "cao-mcp"}})
    provider = make_provider(agent_profile="developer_vibe")
    with (
        fake_vibe(profile, registers={"window-0": ["plugin-tools"]}, plugin_servers=plugin_servers),
        patch.object(provider, "get_init_timeout", return_value=0.2),
        pytest.raises(TimeoutError, match="cao-mcp-server") as exc_info,
    ):
        asyncio.run(provider.initialize())
    assert "plugin-tools" not in str(exc_info.value)


def test_mcp_servers_are_waited_for_under_their_vibe_names(cao_home, caplog):
    """MCP servers are named and waited for as Vibe names them, so their records end the wait.

    Vibe renames ``awslabs.x-mcp`` to ``awslabs_x-mcp`` and keeps its descriptor records under
    that name; the agent-plugin server ``plugin.tools`` registers as ``plugin_tools``.

    :param cao_home: Temporary CAO home.
    :param caplog: Captured log records.
    """
    profile = make_profile(
        mcpServers={"awslabs.x-mcp": {"command": "x-mcp"}, "db.prod": {"command": "db-mcp"}}
    )
    provider = make_provider(agent_profile="developer_vibe")
    with (
        fake_vibe(
            profile,
            registers={"window-0": ["awslabs_x-mcp", "db_prod", "plugin_tools"]},
            plugin_servers=["plugin.tools"],
        ) as backend,
        patch.object(provider, "get_init_timeout", return_value=2),
        caplog.at_level(logging.WARNING, logger=MODULE),
    ):
        assert asyncio.run(provider.initialize()) is True
    servers = json.loads(launch_env(backend.send_keys.call_args.args[2])["VIBE_MCP_SERVERS"])
    assert [server["name"] for server in servers] == ["awslabs_x-mcp", "db_prod", "plugin_tools"]
    assert vibe_warnings(caplog) == []


def test_agent_plugin_mcp_server_without_a_vibe_name_of_its_own_is_left_out(cao_home, caplog):
    """An agent-plugin server whose Vibe name is empty or taken is left out with a warning.

    ``db.prod`` would take the profile's ``db_prod``, ``--`` has no Vibe name, and ``x_y``
    would take the name of the agent-plugin server ``x.y``, which comes first. The profile
    server keeps its name, its command and its wait.

    :param cao_home: Temporary CAO home.
    :param caplog: Captured log records.
    """
    profile = make_profile(mcpServers={"db_prod": {"command": "db-mcp"}})
    provider = make_provider(agent_profile="developer_vibe")
    with (
        fake_vibe(
            profile,
            registers={"window-0": ["db_prod", "x_y"]},
            plugin_servers=["db.prod", "--", "x.y", "x_y"],
        ) as backend,
        patch.object(provider, "get_init_timeout", return_value=2),
        caplog.at_level(logging.WARNING, logger=MODULE),
    ):
        assert asyncio.run(provider.initialize()) is True
    servers = json.loads(launch_env(backend.send_keys.call_args.args[2])["VIBE_MCP_SERVERS"])
    assert [(server["name"], server["command"]) for server in servers] == [
        ("db_prod", ["db-mcp"]),
        ("x_y", ["x.y"]),
    ]
    assert provider._expected_mcp_servers == ("db_prod",)
    assert provider._plugin_mcp_servers == ("x_y",)
    left_out = [re.search(r"MCP server '([^']*)'", w).group(1) for w in vibe_warnings(caplog)]
    assert sorted(left_out) == ["--", "db.prod", "x_y"]


@pytest.mark.parametrize(
    ("registered", "missing"),
    [(["plugin-a", "plugin-b"], []), (["plugin-a"], ["plugin-b"])],
    ids=["all-registered", "one-missing"],
)
def test_plugin_mcp_warning_names_exactly_the_unregistered_plugin_servers(
    cao_home, caplog, registered, missing
):
    """The agent-plugin warning comes only for servers that did not register, and names only them.

    :param cao_home: Temporary CAO home.
    :param caplog: Captured log records.
    :param registered: The agent-plugin servers that register, next to the profile's server.
    :param missing: The agent-plugin servers that the warning names.
    """
    profile = make_profile(mcpServers={"cao-mcp-server": {"command": "cao-mcp"}})
    provider = make_provider(agent_profile="developer_vibe")
    with (
        fake_vibe(
            profile,
            registers={"window-0": ["cao-mcp-server", *registered]},
            plugin_servers=["plugin-a", "plugin-b"],
        ),
        patch.object(provider, "get_init_timeout", return_value=2),
        caplog.at_level(logging.WARNING, logger=MODULE),
    ):
        assert asyncio.run(provider.initialize()) is True
    named = [re.findall(r"plugin-[ab]", warning) for warning in vibe_warnings(caplog)]
    assert named == ([missing] if missing else [])
