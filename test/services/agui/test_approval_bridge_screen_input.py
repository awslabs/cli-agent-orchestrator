"""ApprovalBridge classifies the prompt from the rendered pyte screen.

The status monitor decides ``waiting_user_answer`` from a pyte-rendered screen.
The bridge used to classify the interrupt reason from the last 1024 characters
of the raw pipe-pane stream instead. When the two differ (a word gap drawn as a
cursor move over a cell that did not change, an absolute move on the same row,
or a footer pushed out of the tail by later redraws) the status said "waiting"
and the reason fell back to ``<provider>:unknown_prompt``.

Every case here drives the real ``ApprovalBridge._on_waiting`` with a real
``StatusMonitor`` screen fed the same bytes the raw buffer holds, so the only
thing that differs between the unfixed and fixed bridge is which text it reads.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.services.agui.approval_bridge import ApprovalBridge
from cli_agent_orchestrator.services.agui.handoff_approval import (
    AgentHandoffWithApproval,
)
from cli_agent_orchestrator.services.status_monitor import StatusMonitor

FIXTURES = Path(__file__).resolve().parents[2] / "providers" / "fixtures"
TID = "term-1"


class _Emitter:
    def __init__(self) -> None:
        self.intents: list = []

    def emit_intent(self, component, props, terminal_id=None, session_name=None) -> None:
        self.intents.append((component, dict(props)))


def _reason_through_bridge(provider: str, raw: str, *, screen: bool = True) -> str:
    """Run ``_on_waiting`` and return the reason the construct was given.

    ``raw`` is both the rolling raw buffer the bridge reads as its fallback and,
    when ``screen`` is true, the byte stream fed to the monitor's pyte screen.
    """
    monitor = StatusMonitor()
    if screen:
        monitor._feed_screen_locked(TID, raw)
    emitter = _Emitter()
    bridge = ApprovalBridge(
        AgentHandoffWithApproval(emitter),
        get_output_fn=lambda _tid: raw,
        get_provider_fn=lambda _tid: provider,
        get_session_fn=lambda _tid: "s",
    )
    with patch("cli_agent_orchestrator.services.status_monitor.status_monitor", monitor):
        asyncio.run(bridge._on_waiting(TID))
    assert len(emitter.intents) == 1, emitter.intents
    props = emitter.intents[0][1]
    return props["reason"]


DIALOG = (
    "\x1b[2J\x1b[H"
    "Do you want to create notes.txt?\r\n"
    " ❯ 1. Yes\r\n"
    "   2. Yes, allow all edits during this session (shift+tab)\r\n"
    "   3. No\r\n"
)


# ---------------------------------------------------------------------------
# The three shapes from the issue, plus the recorded 2.1.332 control
# ---------------------------------------------------------------------------


def test_skipped_cell_cursor_move_is_permission_request():
    """A cursor move skips a cell that did not change since the prior frame."""
    raw = DIALOG + "\x1b[46;1HEsc to cancel · Tab to amend"
    for row in range(10, 41):
        raw += f"\x1b[{row};60H" + "." * 50
    # The redraw writes every cell but one; that cell keeps its earlier "a".
    raw += "\x1b[46;1HEsc to c\x1b[1Cncel · Tab to amend"
    assert "Esc to cancel" not in raw[-1024:]
    assert _reason_through_bridge("claude_code", raw) == "claude-code:permission_request"


def test_absolute_move_word_gap_is_permission_request():
    """A word gap drawn as an absolute move on the same row."""
    raw = DIALOG + "\x1b[46;1HEsc to cancel · Tab\x1b[46;21Hto amend"
    assert "Tab to amend" not in raw
    assert _reason_through_bridge("claude_code", raw) == "claude-code:permission_request"


def test_footer_pushed_out_of_the_last_1024_chars_is_permission_request():
    """The footer is drawn, then over 1024 chars of other rows are redrawn."""
    raw = DIALOG + "\x1b[46;1HEsc to cancel · Tab to amend"
    for row in range(10, 41):
        raw += f"\x1b[{row};60H" + "." * 50
    assert len(raw) - raw.index("Esc to cancel") > 1024
    assert "Esc to cancel" not in raw[-1024:]
    assert _reason_through_bridge("claude_code", raw) == "claude-code:permission_request"


def test_recorded_2_1_332_write_dialog_is_permission_request():
    """Control: the raw stream of Claude Code 2.1.332 at its Write dialog."""
    raw = (FIXTURES / "claude_code_2332_write_permission_prompt_raw.txt").read_bytes().decode()
    assert "Tab\x1b[22Gto amend" in raw
    assert _reason_through_bridge("claude_code", raw) == "claude-code:permission_request"


# ---------------------------------------------------------------------------
# Fallback and non-regression
# ---------------------------------------------------------------------------


def test_without_a_screen_the_raw_tail_is_used():
    """No pyte screen (pyte status off, or a provider without screen detection)."""
    raw = "Do you want to proceed?\n  Esc to cancel · Tab to amend\n"
    assert _reason_through_bridge("claude_code", raw, screen=False) == (
        "claude-code:permission_request"
    )


def test_ordinary_screen_output_is_unknown_prompt():
    raw = "\x1b[2J\x1b[Hbuilding project\r\nall tests passed\r\n"
    assert _reason_through_bridge("claude_code", raw) == "claude-code:unknown_prompt"


def test_screen_wins_when_the_raw_tail_is_stale():
    """A dialog that was answered no longer shows on the screen."""
    stale_raw = "Esc to cancel · Tab to amend\n"
    monitor = StatusMonitor()
    monitor._feed_screen_locked(TID, "\x1b[2J\x1b[Hdone, nothing pending\r\n")
    emitter = _Emitter()
    bridge = ApprovalBridge(
        AgentHandoffWithApproval(emitter),
        get_output_fn=lambda _tid: stale_raw,
        get_provider_fn=lambda _tid: "claude_code",
        get_session_fn=lambda _tid: "s",
    )
    with patch("cli_agent_orchestrator.services.status_monitor.status_monitor", monitor):
        asyncio.run(bridge._on_waiting(TID))
    assert emitter.intents[0][1]["reason"] == "claude-code:unknown_prompt"


def _reason_with_screen_fn(raw: str, get_screen_fn) -> str:
    """Run ``_on_waiting`` on a bridge built with an injected ``get_screen_fn``."""
    emitter = _Emitter()
    bridge = ApprovalBridge(
        AgentHandoffWithApproval(emitter),
        get_output_fn=lambda _tid: raw,
        get_provider_fn=lambda _tid: "claude_code",
        get_session_fn=lambda _tid: "s",
        get_screen_fn=get_screen_fn,
    )
    asyncio.run(bridge._on_waiting(TID))
    assert len(emitter.intents) == 1, emitter.intents
    return emitter.intents[0][1]["reason"]


def test_injected_screen_fn_wins_over_the_raw_tail():
    """An injected ``get_screen_fn`` is used instead of the global StatusMonitor."""
    seen: list = []

    def screen_fn(terminal_id: str) -> str:
        seen.append(terminal_id)
        return "Do you want to create notes.txt?\n  Esc to cancel · Tab to amend\n"

    raw = "building project\r\nall tests passed\r\n"
    assert _reason_with_screen_fn(raw, screen_fn) == "claude-code:permission_request"
    assert seen == [TID]


def test_screen_fn_that_raises_falls_back_to_the_raw_tail():
    """A failing screen read is swallowed and the raw tail classifies the prompt."""

    def screen_fn(_terminal_id: str) -> str:
        raise RuntimeError("screen unavailable")

    raw = (FIXTURES / "claude_code_2332_write_permission_prompt_raw.txt").read_bytes().decode()
    assert _reason_with_screen_fn(raw, screen_fn) == "claude-code:permission_request"


def test_rendered_text_is_not_put_on_the_wire():
    raw = DIALOG + "\x1b[46;1HEsc to cancel · Tab to amend"
    monitor = StatusMonitor()
    monitor._feed_screen_locked(TID, raw)
    emitter = _Emitter()
    bridge = ApprovalBridge(
        AgentHandoffWithApproval(emitter),
        get_output_fn=lambda _tid: raw,
        get_provider_fn=lambda _tid: "claude_code",
        get_session_fn=lambda _tid: "s",
    )
    with patch("cli_agent_orchestrator.services.status_monitor.status_monitor", monitor):
        asyncio.run(bridge._on_waiting(TID))
    assert "notes.txt" not in repr(emitter.intents)
    assert "Tab to amend" not in repr(emitter.intents)


# ---------------------------------------------------------------------------
# Kiro and Codex controls: no provider regresses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("screen", [True, False], ids=["screen", "raw-fallback"])
def test_kiro_permission_prompt_is_permission_request(screen):
    raw = (FIXTURES / "kiro_cli_permission_output.txt").read_text().replace("\n", "\r\n")
    assert _reason_through_bridge("kiro_cli", raw, screen=screen) == ("kiro:permission_request")


@pytest.mark.parametrize("screen", [True, False], ids=["screen", "raw-fallback"])
def test_codex_approve_prompt_is_approval_request(screen):
    raw = "running the build\r\nApprove this command? (y/n)\r\n"
    assert _reason_through_bridge("codex", raw, screen=screen) == "codex:approval_request"


# ---------------------------------------------------------------------------
# StatusMonitor.get_screen_text
# ---------------------------------------------------------------------------


def test_get_screen_text_is_none_without_a_screen():
    assert StatusMonitor().get_screen_text("nope") is None


def test_get_screen_text_is_none_for_a_blank_screen():
    monitor = StatusMonitor()
    monitor._feed_screen_locked(TID, "\x1b[2J\x1b[H")
    assert monitor.get_screen_text(TID) is None


def test_get_screen_text_returns_the_bottom_non_blank_rows():
    monitor = StatusMonitor()
    monitor._feed_screen_locked(TID, "".join(f"row {i}\r\n\r\n" for i in range(40)))
    text = monitor.get_screen_text(TID, max_rows=3)
    assert text == "row 37\nrow 38\nrow 39"
