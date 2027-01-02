"""Unit tests for the Antigravity CLI (``agy``) provider."""

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.antigravity_cli import (
    IDLE_FOOTER_PATTERN,
    PROCESSING_FOOTER_PATTERN,
    PROCESSING_SPINNER_PATTERN,
    AntigravityCliProvider,
    ProviderError,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"

# Save before autouse replaces it with a MagicMock
_real_prune_stale_mcp_entries = AntigravityCliProvider._prune_stale_mcp_entries


@pytest.fixture(autouse=True)
def _skip_startup_dialog():
    # initialize() polls the pane to accept agy's workspace-trust dialog; that
    # path is exercised separately. Stub it so the init tests stay fast and
    # independent of the (mocked) get_history return type.
    # Also stub GC pruning — exercised in its own dedicated test; other tests
    # use fake terminal IDs that don't exist in the DB and would be pruned.
    with (
        patch.object(AntigravityCliProvider, "_handle_startup_dialog", return_value=None),
        patch.object(AntigravityCliProvider, "_prune_stale_mcp_entries"),
    ):
        yield


def _cao_entries(servers: dict, server_name: str) -> dict:
    """The shared entries CAO registered for ``server_name`` (``{name}-{digest}``)."""
    pattern = re.compile(rf"{re.escape(server_name)}-[0-9a-f]{{8}}")
    return {
        key: entry
        for key, entry in servers.items()
        if pattern.fullmatch(key) and isinstance(entry, dict) and "caoTerminalIds" in entry
    }


def _cao_entry(servers: dict, server_name: str) -> tuple:
    """The single shared entry CAO registered for ``server_name``, as ``(key, entry)``."""
    entries = _cao_entries(servers, server_name)
    assert len(entries) == 1, f"expected one shared {server_name} entry, got {sorted(servers)}"
    return next(iter(entries.items()))


def _pins_a_terminal(servers: dict) -> list:
    """Keys of entries whose env pins CAO_TERMINAL_ID (what caused #940)."""
    return [
        key
        for key, entry in servers.items()
        if isinstance(entry, dict) and "CAO_TERMINAL_ID" in (entry.get("env") or {})
    ]


def load_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def make_provider(
    terminal_id="test-tid",
    agent_profile=None,
    allowed_tools=None,
    model=None,
    skill_prompt=None,
) -> AntigravityCliProvider:
    return AntigravityCliProvider(
        terminal_id=terminal_id,
        session_name="test-session",
        window_name="window-0",
        agent_profile=agent_profile,
        allowed_tools=allowed_tools,
        model=model,
        skill_prompt=skill_prompt,
    )


# --------------------------------------------------------------------------- #
# Editable composer (against captured live agy panes)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("empty", ""),
        ("draft", "Reply with exactly one word: PONG"),
        ("transcript_only", ""),
        ("mode_hint", ""),
        ("transcript_and_draft", "Reply with exactly one word: PONG"),
        ("multiline", "Line one of a test message.\nLine two of a test message."),
        (
            "wrapped_with_blank",
            "First line. Repeat this test phrase. Repeat this test phrase. "
            "Repeat this test phrase. Repeat\nthis test phrase. Repeat this test phrase."
            "\n\nLast line of the draft.",
        ),
    ],
)
def test_extract_current_composer_fixture(fixture, expected):
    pane = load_fixture(f"agy_composer_{fixture}.txt")
    assert make_provider().extract_current_composer(pane) == expected


def test_extract_current_composer_reads_the_hint_of_another_mode_as_empty():
    pane = load_fixture("agy_composer_mode_hint.txt").replace(
        "Auto mode: edits", "Sample mode: edits"
    )
    assert make_provider().extract_current_composer(pane) == ""


@pytest.mark.parametrize(
    ("box", "footer"),
    [
        pytest.param("{hint}", "", id="no-shortcuts-footer"),
        pytest.param("{hint}", "Gemini 4 Neon · high".rjust(100), id="model-only-footer"),
        pytest.param("{hint}\n  What does it mean?", "? for shortcuts", id="more-rows"),
        pytest.param("{hint} is what I see", "? for shortcuts", id="text-after-the-hint"),
        pytest.param("Fix the cycle bug", "? for shortcuts", id="other-text"),
    ],
)
def test_extract_current_composer_keeps_a_draft_that_is_not_the_mode_hint(box, footer):
    hint = "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
    box = box.format(hint=hint)
    rail = "─" * 100
    pane = f"{rail}\n> {box}\n{rail}\n{footer}"
    expected = "\n".join(row.removeprefix("  ") for row in box.splitlines())
    assert make_provider().extract_current_composer(pane) == expected


def test_extract_current_composer_rejects_unavailable_box():
    provider = make_provider()
    assert provider.extract_current_composer(load_fixture("agy_processing.txt")) is None
    draft = load_fixture("agy_composer_draft.txt")
    assert provider.extract_current_composer("\n".join(draft.splitlines()[:-1])) is None
    assert provider.extract_current_composer(draft + "↑/↓ Navigate · enter Confirm\n") is None


@pytest.mark.parametrize(
    "layout",
    [
        pytest.param("> Draft text\n{rail}", id="missing-top-rail"),
        pytest.param("{rail}\n{rail}", id="adjacent-rails"),
        pytest.param("{rail}\nStatus text\n{rail}", id="missing-prompt-marker"),
        pytest.param("{rail}\n> Draft text\nUnindented row\n{rail}", id="unindented-continuation"),
    ],
)
def test_extract_current_composer_rejects_malformed_box(layout):
    pane = layout.format(rail="─" * 100)
    assert make_provider().extract_current_composer(pane) is None


@given(history=st.text(max_size=300))
def test_extract_current_composer_ignores_history_above_the_live_box(history):
    """Any extra rendered history above a captured pane leaves the draft unchanged."""
    pane = load_fixture("agy_composer_transcript_and_draft.txt")
    assert (
        make_provider().extract_current_composer(f"{history}\n{pane}")
        == "Reply with exactly one word: PONG"
    )


# --------------------------------------------------------------------------- #
# Status detection (against captured live agy TUI fixtures)
# --------------------------------------------------------------------------- #


def test_status_idle_fixture():
    assert make_provider().get_status(load_fixture("agy_idle.txt")) == TerminalStatus.IDLE


def test_status_processing_fixture():
    assert (
        make_provider().get_status(load_fixture("agy_processing.txt")) == TerminalStatus.PROCESSING
    )


def test_status_completed_after_turn():
    p = make_provider()
    p.mark_input_received()  # _turns -> 1
    assert p.get_status(load_fixture("agy_completed.txt")) == TerminalStatus.COMPLETED


def test_status_idle_vs_completed_split_on_turns():
    # Same completed-looking footer is IDLE before the first delivered turn.
    p = make_provider()
    assert p.get_status(load_fixture("agy_completed.txt")) == TerminalStatus.IDLE


def test_status_empty_is_unknown():
    # native=None always falls through (no dispatch-timing guess); on tmux the
    # live-read fallback is a pass-through, so an empty buffer hits agy's own
    # no-output default (UNKNOWN) directly.
    assert make_provider().get_status("") == TerminalStatus.UNKNOWN
    assert make_provider().get_status(None) == TerminalStatus.UNKNOWN


def test_status_processing_takes_priority_over_idle_footer():
    # If both footers appear in the buffer, the live "esc to cancel" tail wins.
    buf = (
        "? for shortcuts\n" * 5
        + ("x" * 3000)
        + "\n⣽  Working...\nesc to cancel   Gemini 3.1 Pro (High)"
    )
    assert make_provider().get_status(buf) == TerminalStatus.PROCESSING


def test_status_waiting_user_answer():
    buf = "Do you want to allow this action? [y/n]\n"
    assert make_provider().get_status(buf) == TerminalStatus.WAITING_USER_ANSWER


def test_status_error():
    assert make_provider().get_status("Error: something exploded\n") == TerminalStatus.ERROR


# --------------------------------------------------------------------------- #
# pyte rendered-screen status detection (get_status_from_screen)
# --------------------------------------------------------------------------- #


def test_provider_opts_into_screen_detection():
    assert make_provider().supports_screen_detection is True


def test_screen_status_idle_when_only_ready_footer():
    # A composited viewport resolves in-place redraws: only the live footer
    # remains. The bottom row carries "? for shortcuts" ⇒ IDLE pre-first-turn.
    screen = [
        "> ",
        "─" * 80,
        "? for shortcuts                                  Gemini 3.1 Pro (High)",
    ]
    assert make_provider().get_status_from_screen(screen) == TerminalStatus.IDLE


def test_screen_status_completed_after_turn():
    p = make_provider()
    p.mark_input_received()
    screen = ["> hi", "  done", "─" * 80, "? for shortcuts        Gemini 3.1 Pro (High)"]
    assert p.get_status_from_screen(screen) == TerminalStatus.COMPLETED


def test_screen_status_processing_footer():
    screen = ["⣽  Working...", "esc to cancel        Gemini 3.1 Pro (High)"]
    assert make_provider().get_status_from_screen(screen) == TerminalStatus.PROCESSING


def test_screen_status_waiting_user_answer():
    screen = ["Do you want to allow this action? [y/n]"]
    assert make_provider().get_status_from_screen(screen) == TerminalStatus.WAITING_USER_ANSWER


def test_screen_status_empty_is_unknown():
    assert make_provider().get_status_from_screen([]) == TerminalStatus.UNKNOWN
    assert make_provider().get_status_from_screen(["   ", ""]) == TerminalStatus.UNKNOWN


def test_screen_resolves_stale_processing_footer_regression():
    """Regression for the init-timeout bug: the append-only stream keeps both
    footers when agy overwrites "esc to cancel" with "? for shortcuts", so the
    raw get_status() latches PROCESSING. A composited pyte viewport (the screen
    path) shows only the final ready footer ⇒ IDLE, so the session reaches
    ready and POST /sessions returns instead of timing out.
    """
    p = make_provider()
    # Raw append-only stream: stale "esc to cancel" survives below the response,
    # with the live ready footer rendered last — raw path wrongly says PROCESSING.
    raw = (
        "> analyze this\n  here is the analysis\n"
        + "esc to cancel   Gemini 3.1 Pro (High)\n"
        + ("\n" * 3)
        + "? for shortcuts   Gemini 3.1 Pro (High)\n"
    )
    assert p.get_status(raw) == TerminalStatus.PROCESSING

    # Composited viewport: the in-place rewrite is resolved, leaving only the
    # ready footer ⇒ IDLE.
    screen = [
        "> analyze this",
        "  here is the analysis",
        "─" * 80,
        "> ",
        "─" * 80,
        "? for shortcuts   Gemini 3.1 Pro (High)",
    ]
    assert p.get_status_from_screen(screen) == TerminalStatus.IDLE


# --------------------------------------------------------------------------- #
# Recorded agy 1.5.0 startups replayed through the real StatusMonitor
# --------------------------------------------------------------------------- #
#
# Both fixtures are the pipe-pane bytes of one agy 1.5.0 startup (workspace-trust
# picker, banner, the -i acknowledgment, then the idle prompt with
# "? for shortcuts"), scrubbed of paths, account and host names: every word that
# is not agy UI chrome is x'd at the same length, so the cursor geometry of the
# redraw is unchanged. At 8bf6e8f0 both startups timed out in initialize():
# - agy_init_stale_processing.txt: CAO's status stayed ``processing``.
# - agy_init_stale_trust_picker.txt: it stayed ``waiting_user_answer`` after
#   the trust picker had been accepted.
# On screen agy was idle both times.


def _read_raw_fixture(name: str) -> str:
    # Not read_text(): universal-newline decoding would turn the bare "\r" that
    # agy's redraw uses for carriage return into "\n".
    return (FIXTURES_DIR / name).read_bytes().decode("utf-8")


def _replay_startup(fixture: str, chunk: int, *, arm_on_trust_picker: bool) -> TerminalStatus:
    """Feed a recorded startup through StatusMonitor's real ingestion path.

    ``initialize()`` arms the monitor before it sends the agy command, and the
    startup-dialog handler arms it again when it accepts the trust picker. With
    the second arm the run-2 shape follows (a later PROCESSING is admitted);
    without it, the run-1 shape (WAITING_USER_ANSWER is sticky, so a later
    PROCESSING is refused).
    """
    from cli_agent_orchestrator.services.status_monitor import StatusMonitor

    provider = AntigravityCliProvider("t1", "s", "w")
    data = _read_raw_fixture(fixture)
    sm = StatusMonitor()
    with (
        patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as pm,
        patch(
            "cli_agent_orchestrator.services.status_monitor.get_server_settings",
            return_value={"state_buffer_max": 32768},
        ),
        patch("cli_agent_orchestrator.services.status_monitor._queue_status_transition"),
    ):
        pm.get_provider.return_value = provider
        sm.notify_input_sent("t1")
        armed_for_trust = False
        for i in range(0, len(data), chunk):
            sm._process_chunk("t1", data[i : i + chunk])
            if (
                arm_on_trust_picker
                and not armed_for_trust
                and sm._last_status.get("t1") == TerminalStatus.WAITING_USER_ANSWER
            ):
                sm.notify_input_sent("t1")
                armed_for_trust = True
        return sm._last_status["t1"]


@pytest.mark.parametrize("chunk", [64, 512, 4096])
def test_recorded_startup_with_stale_processing_rows_reaches_idle(chunk):
    """Run 2: stale "Generating..." / "esc to cancel" rows, agy idle on screen."""
    data = _read_raw_fixture("agy_init_stale_processing.txt")
    from cli_agent_orchestrator.utils.text import strip_terminal_escapes

    tail = strip_terminal_escapes(data)[-2048:]
    # The premise: the stale processing markers are still inside the tail
    # window, and the live ready footer was drawn last.
    assert "esc to cancel" in tail and "Generating..." in tail
    assert tail.rstrip().endswith("? for shortcuts")

    status = _replay_startup("agy_init_stale_processing.txt", chunk, arm_on_trust_picker=True)
    assert status == TerminalStatus.IDLE


@pytest.mark.parametrize("chunk", [64, 512, 4096])
def test_recorded_startup_after_trust_picker_reaches_idle(chunk):
    """Run 1: the trust picker's "↑/↓ Navigate" / "enter Confirm" rows were
    accepted, then agy reached its idle prompt."""
    data = _read_raw_fixture("agy_init_stale_trust_picker.txt")
    from cli_agent_orchestrator.utils.text import strip_terminal_escapes

    clean = strip_terminal_escapes(data)
    assert "↑/↓ Navigate" in clean and "enter Confirm" in clean
    assert clean.rstrip().endswith("? for shortcuts")

    status = _replay_startup("agy_init_stale_trust_picker.txt", chunk, arm_on_trust_picker=False)
    assert status == TerminalStatus.IDLE


# --------------------------------------------------------------------------- #
# A recorded agy 1.5.8 turn end replayed through the real screen path
# --------------------------------------------------------------------------- #
#
# agy_turn_end_stale_esc_to_cancel.txt is a slice of one live session's pipe-pane
# bytes: the second turn of a worker that had already answered once, up to the
# point where agy had printed its "ready for input" notification. Every word that
# is not agy UI chrome is x'd at the same length, so the cursor geometry of the
# redraw is unchanged.
#
# agy moves the cursor to a column with HPA (``CSI n ```) after a line feed. pyte
# 0.8.2 binds HPA to the wrong final byte, so a compositor built on the stock
# stream ignored those moves: the column kept growing, the text wrapped, and the
# composite drifted four rows below the real pane. agy's relative cursor-down
# then started from the wrong row, its ready footer landed on a different row
# from the one it redrew, and an ``esc to cancel`` row from the working turn
# survived below the live ``? for shortcuts`` row, in the composite only. The
# status read processing for as long as nothing redrew the screen. StatusMonitor
# now maps HPA (see test_status_monitor.py), so after the turn no ``esc to
# cancel`` row remains.


def _replay_screen(data: str, chunk: int, *, turns: int = 1):
    """Feed raw pane bytes through StatusMonitor's pyte path.

    Returns ``(monitor, provider)``; the settled verdict is
    ``monitor._detect_screen("t1", provider)``, which is what the quiescence
    timer applies once the output stops.
    """
    from cli_agent_orchestrator.services.status_monitor import StatusMonitor

    provider = AntigravityCliProvider("t1", "s", "w")
    provider._turns = turns
    sm = StatusMonitor()
    with (
        patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as pm,
        patch(
            "cli_agent_orchestrator.services.status_monitor.get_server_settings",
            return_value={"state_buffer_max": 32768},
        ),
        patch("cli_agent_orchestrator.services.status_monitor._queue_status_transition"),
    ):
        pm.get_provider.return_value = provider
        sm.notify_input_sent("t1")
        for i in range(0, len(data), chunk):
            sm._process_chunk("t1", data[i : i + chunk])
    return sm, provider


def _bottom_rows(sm) -> list:
    lines, _ = sm._screen_lines("t1")
    return [ln.rstrip() for ln in (lines or []) if ln.strip()][-12:]


@pytest.mark.parametrize("chunk", [64, 512, 4096])
def test_recorded_turn_end_leaves_no_working_footer_row_and_reads_completed(chunk):
    data = _read_raw_fixture("agy_turn_end_stale_esc_to_cancel.txt")
    sm, provider = _replay_screen(data, chunk)

    # The premise: the live ready footer is the last row, and no "esc to cancel"
    # row (and no spinner row) is left anywhere in the bottom rows.
    bottom = _bottom_rows(sm)
    assert bottom[-1].startswith("? for shortcuts")
    assert not any(re.search(PROCESSING_FOOTER_PATTERN, row) for row in bottom)
    assert not any(re.search(PROCESSING_SPINNER_PATTERN, row) for row in bottom)

    assert sm._detect_screen("t1", provider) == TerminalStatus.COMPLETED


def test_recorded_turn_end_is_idle_before_the_first_turn():
    data = _read_raw_fixture("agy_turn_end_stale_esc_to_cancel.txt")
    sm, provider = _replay_screen(data, 4096, turns=0)
    assert sm._detect_screen("t1", provider) == TerminalStatus.IDLE


def test_recorded_turn_mid_flight_still_reads_processing():
    """The same recording, cut at agy's "ready for input" notification.

    That OSC is written after the last working frame and before the ready footer
    is painted, so the screen at that byte is the turn still working: a spinner
    row and the working footer, with no ready footer anywhere.
    """
    data = _read_raw_fixture("agy_turn_end_stale_esc_to_cancel.txt")
    cut = data.index("\x1b]9;Antigravity CLI is ready for input")
    sm, provider = _replay_screen(data[:cut], 4096)

    bottom = _bottom_rows(sm)
    assert any(re.search(PROCESSING_SPINNER_PATTERN, row) for row in bottom)
    assert any(row.startswith("esc to cancel") for row in bottom)
    assert not any(row.startswith("? for shortcuts") for row in bottom)
    assert sm._detect_screen("t1", provider) == TerminalStatus.PROCESSING


@pytest.mark.parametrize("chunk", [64, 4096])
def test_recorded_queued_message_frame_is_never_ready(chunk):
    """A message pasted into a working agy: "Sending to agent..." and the queue hint.

    The footer is replaced by "Press up to edit queued messages", so neither
    footer string is on screen. The spinner row is what keeps it PROCESSING, and
    nothing in this frame may read as ready.
    """
    data = _read_raw_fixture("agy_queued_message_working.txt")
    sm, provider = _replay_screen(data, chunk)

    bottom = _bottom_rows(sm)
    assert any("Sending to agent..." in row for row in bottom)
    assert any("Press up to edit queued messages" in row for row in bottom)
    assert not any(row.startswith("? for shortcuts") for row in bottom)
    assert sm._detect_screen("t1", provider) == TerminalStatus.PROCESSING


def test_screen_spinner_row_outvotes_ready_footer():
    screen = [
        "> analyze this",
        "⣽  Working...",
        "? for shortcuts   Gemini 3.1 Pro (High)",
        "esc to cancel   Gemini 3.1 Pro (High)",
    ]
    p = make_provider()
    assert p.get_status_from_screen(screen) == TerminalStatus.PROCESSING
    assert p.probe_processing_from_screen(screen) is True


def test_screen_working_footer_alone_is_processing():
    screen = ["  here is the analysis", "esc to cancel   Gemini 3.1 Pro (High)"]
    assert make_provider().get_status_from_screen(screen) == TerminalStatus.PROCESSING


def test_screen_quoted_ready_footer_in_response_text_stays_processing():
    """A working agent printing the footer text (a file it reads) is not idle.

    A wrapped response line can start at column 0, so a row that begins with
    the ready hint is not proof of a ready footer while ``esc to cancel`` is
    drawn.
    """
    screen = [
        "? for shortcuts, see the agy docs.",
        "  and esc to cancel while working",
        "esc to cancel   Gemini 3.1 Pro (High)",
    ]
    assert make_provider().get_status_from_screen(screen) == TerminalStatus.PROCESSING
    assert make_provider().probe_processing_from_screen(screen) is True


def test_screen_waiting_user_answer_outvotes_both_footers():
    screen = [
        "Do you want to allow this action? [y/n]",
        "? for shortcuts   Gemini 3.1 Pro (High)",
        "esc to cancel   Gemini 3.1 Pro (High)",
    ]
    assert make_provider().get_status_from_screen(screen) == TerminalStatus.WAITING_USER_ANSWER


# --------------------------------------------------------------------------- #
# Response extraction
# --------------------------------------------------------------------------- #


def test_extract_completed_response():
    assert (
        make_provider().extract_last_message_from_script(load_fixture("agy_completed.txt"))
        == "PONG"
    )


def test_extract_raises_without_query():
    with pytest.raises(ValueError):
        make_provider().extract_last_message_from_script("no query here\njust text\n")


def test_extract_filters_thought_and_tool_chrome():
    # Captured from a live agy reviewer turn that called cao-mcp-server.
    out = make_provider().extract_last_message_from_script(load_fixture("agy_review_completed.txt"))
    assert "▸" not in out  # thought-process header lines filtered
    assert "●" not in out  # tool-call lines filtered
    # The collapsed-thought title line that follows each "▸ Thought" header
    # ("Prioritizing Tool Usage" / "Prioritizing Tool Specificity") is chrome,
    # not response content, and must not leak into the extracted message.
    assert "Prioritizing" not in out
    assert "CRITICAL BUG" in out  # actual review content preserved
    assert "CHANGES_REQUESTED" in out
    # Paragraphs stay apart, without the margin of the pane.
    assert out.startswith("Code Review\n\nFunctionality:\n\n• CRITICAL BUG (Line 1):")


# --------------------------------------------------------------------------- #
# Command building
# --------------------------------------------------------------------------- #


def test_build_command_raises_when_binary_missing():
    with patch("cli_agent_orchestrator.providers.antigravity_cli.shutil.which", return_value=None):
        with pytest.raises(ProviderError, match="not found"):
            make_provider()._build_agy_command()


def test_build_command_includes_skip_permissions_and_model():
    with patch(
        "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
        return_value="/usr/local/bin/agy",
    ):
        cmd = make_provider(model="Gemini 3.1 Pro (High)")._build_agy_command()
    assert cmd.startswith("agy --dangerously-skip-permissions")
    assert "--model" in cmd and "Gemini 3.1 Pro (High)" in cmd


def test_build_command_injects_system_prompt_via_i(tmp_path, monkeypatch):
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    profile = AgentProfile(
        name="reviewer_gemini", description="Reviewer", system_prompt="You review code."
    )
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
    ):
        cmd = make_provider(agent_profile="reviewer_gemini")._build_agy_command()
    assert "-i" in cmd
    assert "You review code." in cmd
    assert "Acknowledge your role" in cmd


def test_mcp_registration_writes_config(tmp_path, monkeypatch):
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    profile = AgentProfile(
        name="reviewer_gemini",
        description="Reviewer",
        system_prompt="You review code.",
        mcpServers={"cao-mcp-server": {"command": "uvx", "args": ["cao-mcp-server"]}},
    )
    p = make_provider(agent_profile="reviewer_gemini")
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
        patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
    ):
        p._build_agy_command()
        import json

        data = json.loads(cfg.read_text())
        # One shared entry keyed "{server_name}-{config digest}", owned by us ...
        key, entry = _cao_entry(data["mcpServers"], "cao-mcp-server")
        assert entry["caoTerminalIds"] == ["test-tid"]
        assert p._mcp_server_names == [key]
        # ... that pins no terminal identity: every agy process starts every
        # server in this file, so cao-mcp-server takes CAO_TERMINAL_ID from the
        # agy process environment instead (#940).
        assert _pins_a_terminal(data["mcpServers"]) == []
        # cleanup removes our entry without clobbering the file.
        p.cleanup()
        data2 = json.loads(cfg.read_text())
        assert key not in data2.get("mcpServers", {})


def test_mcp_registration_resolves_bundled_command(tmp_path, monkeypatch):
    """The bundled bare `cao-mcp-server` command is resolved to a PATH-
    independent invocation before it is written to mcp_config.json. agy reads
    that file at a later launch (persisted=True), so the stable PATH launcher
    is preferred over the versioned interpreter-sibling path."""
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    profile = AgentProfile(
        name="reviewer_gemini",
        description="Reviewer",
        system_prompt="You review code.",
        mcpServers={"cao-mcp-server": {"command": "cao-mcp-server", "args": []}},
    )
    p = make_provider(agent_profile="reviewer_gemini")
    MOD = "cli_agent_orchestrator.utils.mcp_resolution"
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
        patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
        patch(f"{MOD}._sibling_script", return_value="/versioned/venv/bin/cao-mcp-server"),
        patch(f"{MOD}.shutil.which", return_value="/home/u/.local/bin/cao-mcp-server"),
    ):
        p._build_agy_command()
        import json

        _, entry = _cao_entry(json.loads(cfg.read_text())["mcpServers"], "cao-mcp-server")
        # persisted=True prefers the stable PATH launcher, not the bare command
        # or the versioned sibling.
        assert entry["command"] == "/home/u/.local/bin/cao-mcp-server"
        assert entry["args"] == []


# --------------------------------------------------------------------------- #
# Misc lifecycle
# --------------------------------------------------------------------------- #


def test_exit_cli_is_quit():
    assert make_provider().exit_cli() == "/quit"


def test_mark_input_received_increments_turns():
    p = make_provider()
    assert p._turns == 0
    p.mark_input_received()
    assert p._turns == 1


def test_footer_patterns_smoke():
    import re

    assert re.search(PROCESSING_FOOTER_PATTERN, "esc to cancel")
    assert re.search(IDLE_FOOTER_PATTERN, "? for shortcuts")


def test_blocks_orchestrated_input_while_waiting_user_answer():
    # agy approval/picker prompts consume pasted text, so the provider opts in.
    assert make_provider().blocks_orchestrated_input_while_waiting_user_answer is True


def test_paste_submit_delay_is_1_5():
    """agy needs longer than BaseProvider's 0.3s delay for bracketed paste."""
    assert make_provider().paste_submit_delay == 1.5


def test_paste_enter_count_is_one():
    """agy uses one Enter instead of BaseProvider's Claude-oriented default of two."""
    assert make_provider().paste_enter_count == 1


def test_get_idle_pattern_for_log():
    pat = make_provider().get_idle_pattern_for_log()
    import re

    assert re.search(pat, "? for shortcuts")


def test_mcp_config_path_default_location():
    # Exercises the real (un-patched) path resolution.
    path = make_provider()._mcp_config_path()
    assert path.name == "mcp_config.json"
    assert path.parent.name == "config"
    assert path.parent.parent.name == ".gemini"


# --------------------------------------------------------------------------- #
# Command building — skill prompt + soft tool restriction
# --------------------------------------------------------------------------- #


def test_build_command_appends_security_prompt_when_tool_restricted():
    from cli_agent_orchestrator.constants import SECURITY_PROMPT
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    profile = AgentProfile(
        name="reviewer_gemini", description="Reviewer", system_prompt="You review code."
    )
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
    ):
        # Read-only reviewer: restricted tools -> security prompt is appended.
        cmd = make_provider(
            agent_profile="reviewer_gemini", allowed_tools=["fs_read", "fs_list"]
        )._build_agy_command()
    assert SECURITY_PROMPT.split("\n", 1)[0] in cmd


def test_build_command_includes_skill_catalog():
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    profile = AgentProfile(
        name="developer_claude", description="Dev", system_prompt="You write code."
    )
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
    ):
        cmd = make_provider(
            agent_profile="developer_claude", skill_prompt="## Available Skills\n- foo: bar"
        )._build_agy_command()
    assert "Available Skills" in cmd


def test_mcp_registration_accepts_pydantic_mcpserver(tmp_path):
    import json

    from cli_agent_orchestrator.models.agent_profile import AgentProfile, McpServer

    cfg = tmp_path / "mcp_config.json"
    # Pre-existing, non-CAO server must be preserved across merge.
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "keep"}}}))
    profile = AgentProfile(
        name="reviewer_gemini",
        description="Reviewer",
        system_prompt="You review code.",
        mcpServers={"cao-mcp-server": McpServer(command="uvx", args=["cao-mcp-server"])},
    )
    p = make_provider(agent_profile="reviewer_gemini")
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
        patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
    ):
        p._build_agy_command()
    data = json.loads(cfg.read_text())
    _, entry = _cao_entry(data["mcpServers"], "cao-mcp-server")
    assert entry["caoTerminalIds"] == ["test-tid"]
    assert data["mcpServers"]["other"] == {"command": "keep"}  # untouched


def test_mcp_registration_recovers_from_corrupt_config(tmp_path):
    import json

    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    cfg.write_text("{ this is not valid json")
    profile = AgentProfile(
        name="reviewer_gemini",
        description="Reviewer",
        mcpServers={"cao-mcp-server": {"command": "uvx", "args": ["cao-mcp-server"]}},
    )
    p = make_provider(agent_profile="reviewer_gemini")
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
        patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
    ):
        p._build_agy_command()  # should not raise; starts fresh
    data = json.loads(cfg.read_text())
    _cao_entry(data["mcpServers"], "cao-mcp-server")


@pytest.mark.parametrize("payload", ["[1, 2, 3]", '"just a string"', "42"])
def test_mcp_registration_recovers_from_non_dict_config(tmp_path, payload):
    # The shared ~/.gemini/config/mcp_config.json may hold valid JSON of an
    # unexpected shape (list/string/number). Registration must normalize it
    # rather than raise AttributeError/TypeError on setdefault()/mutation.
    import json

    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    cfg.write_text(payload)
    profile = AgentProfile(
        name="reviewer_gemini",
        description="Reviewer",
        mcpServers={"cao-mcp-server": {"command": "uvx", "args": ["cao-mcp-server"]}},
    )
    p = make_provider(agent_profile="reviewer_gemini")
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
        patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
    ):
        p._build_agy_command()  # must not raise
    data = json.loads(cfg.read_text())
    assert isinstance(data, dict)
    _cao_entry(data["mcpServers"], "cao-mcp-server")


def test_mcp_registration_replaces_non_dict_mcpservers(tmp_path):
    # A dict root but a non-dict "mcpServers" value must be replaced, not mutated.
    import json

    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    cfg.write_text(json.dumps({"mcpServers": ["unexpected", "list"]}))
    profile = AgentProfile(
        name="reviewer_gemini",
        description="Reviewer",
        mcpServers={"cao-mcp-server": {"command": "uvx", "args": ["cao-mcp-server"]}},
    )
    p = make_provider(agent_profile="reviewer_gemini")
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
        patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
    ):
        p._build_agy_command()  # must not raise
    data = json.loads(cfg.read_text())
    assert isinstance(data["mcpServers"], dict)
    _cao_entry(data["mcpServers"], "cao-mcp-server")


def test_unregister_noop_when_nothing_registered():
    # No servers registered -> cleanup is a no-op, never touches the filesystem.
    p = make_provider()
    p.cleanup()  # must not raise
    assert p._mcp_server_names == []


def test_unregister_handles_missing_file(tmp_path):
    p = make_provider()
    p._mcp_server_names = ["cao-mcp-server-test-tid"]
    missing = tmp_path / "does_not_exist.json"
    with patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=missing):
        p.cleanup()  # file gone -> just resets state
    assert p._mcp_server_names == []


# --------------------------------------------------------------------------- #
# Extraction — chrome filtering + error paths
# --------------------------------------------------------------------------- #


_RULE = "─" * 30  # input-box separator (SEPARATOR_PATTERN needs >= 20)


def test_extract_filters_survey_banner_and_tip():
    script = (
        f"{_RULE}\n"
        "> what is 2+2\n"
        "  Antigravity CLI 1.0.10\n"  # banner chrome
        "  └ Tip: press something\n"  # tip chrome
        "  ⣽ Working...\n"  # spinner chrome
        "  How's the CLI experience?\n"  # survey chrome
        "  The answer is 4.\n"  # real content
        f"{_RULE}\n"
        ">\n"
    )
    out = make_provider().extract_last_message_from_script(script)
    assert out == "The answer is 4."


def test_extract_raises_on_empty_response():
    # A query followed only by chrome -> no content -> ValueError.
    script = f"{_RULE}\n> hello\n  ⣽ Working...\n{_RULE}\n>\n"
    with pytest.raises(ValueError, match="Empty"):
        make_provider().extract_last_message_from_script(script)


def test_extract_skips_the_mode_hint_in_the_empty_input_box():
    # agy can leave its mode hint in the empty box after a turn (issue #2203).
    hint = "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
    script = (
        f"{_RULE}\n> Reply with exactly the word ok and nothing else.\n  ok\n"
        f"{_RULE}\n{hint}\n{_RULE}\n? for shortcuts        auto · Gemini Helium · low\n"
    )
    assert make_provider().extract_last_message_from_script(script) == "ok"


def test_extract_keeps_indentation_and_blank_lines():
    answer = "Use this:\n\ndef f(x):\n    if x:\n        return 1\n\n\ndef g():\n    return 2"
    shown = "\n".join(f"  {line}" if line else "" for line in answer.split("\n"))
    script = f"{_RULE}\n> write f and g\n\n{shown}\n\n{_RULE}\n>\n"
    assert make_provider().extract_last_message_from_script(script) == answer


def test_extract_leaves_no_gap_where_a_tool_call_was():
    script = (
        f"{_RULE}\n> hi\n\n  First.\n\n▸ Thought for 2s, 60 tokens\n  Planning\n\n"
        f"● Read(a.py) (ctrl+o to expand)\n\n  Second.\n\n{_RULE}\n>\n"
    )
    assert make_provider().extract_last_message_from_script(script) == "First.\n\nSecond."


def test_extract_filters_stray_footer_in_body():
    script = f"{_RULE}\n> hi\n  ? for shortcuts\n  Hello there.\n{_RULE}\n>\n"
    assert make_provider().extract_last_message_from_script(script) == "Hello there."


def test_status_unknown_when_no_markers():
    # Non-empty buffer with no footer / spinner / error markers -> UNKNOWN.
    assert make_provider().get_status("just some banner text\n") == TerminalStatus.UNKNOWN


def test_build_command_raises_on_bad_profile():
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            side_effect=RuntimeError("boom"),
        ),
    ):
        with pytest.raises(ProviderError, match="Failed to load agent profile"):
            make_provider(agent_profile="missing")._build_agy_command()


def test_profile_model_overrides_constructor_model():
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    profile = AgentProfile(
        name="reviewer_gemini",
        description="Reviewer",
        system_prompt="You review code.",
        model="Gemini 3.5 Flash (High)",
    )
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
    ):
        cmd = make_provider(
            agent_profile="reviewer_gemini", model="Gemini 3.1 Pro (High)"
        )._build_agy_command()
    assert "Gemini 3.5 Flash (High)" in cmd  # profile wins
    assert "Gemini 3.1 Pro (High)" not in cmd


def test_unregister_warns_on_corrupt_config(tmp_path):
    cfg = tmp_path / "mcp_config.json"
    cfg.write_text("{ not valid json")
    p = make_provider()
    p._mcp_server_names = ["cao-mcp-server-test-tid"]
    with patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg):
        p.cleanup()  # corrupt file -> logged warning, state reset, no raise
    assert p._mcp_server_names == []


@pytest.mark.parametrize("payload", ["[1, 2, 3]", '"just a string"', "42"])
def test_unregister_handles_non_dict_config(tmp_path, payload):
    # Valid-but-unexpected JSON shape must not raise during teardown, and the
    # internal state must always be cleared (finally block).
    cfg = tmp_path / "mcp_config.json"
    cfg.write_text(payload)
    p = make_provider()
    p._mcp_server_names = ["cao-mcp-server-test-tid"]
    with patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg):
        p.cleanup()  # non-dict config -> no raise, state reset
    assert p._mcp_server_names == []


def test_unregister_releases_only_this_terminals_ownership(tmp_path):
    """_unregister_mcp_servers removes this terminal from each shared entry and
    deletes an entry only once no other terminal uses it, whatever order
    teardowns run in. An entry that no longer carries CAO's owner field (the
    user replaced it) is left alone."""
    cfg = tmp_path / "mcp_config.json"
    user_replaced = {"command": "user-replaced-this", "args": []}
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "cao-mcp-server-aaaaaaaa": {
                        "command": "cao-mcp-server",
                        "args": [],
                        "caoTerminalIds": ["test-tid", "other-tid"],
                    },
                    "cao-ops-mcp-server-bbbbbbbb": {
                        "command": "cao-ops-mcp-server",
                        "args": [],
                        "caoTerminalIds": ["test-tid"],
                    },
                    "demo-tools-cccccccc": user_replaced,
                }
            }
        )
    )
    p = make_provider()  # terminal_id="test-tid"
    p._mcp_server_names = [
        "cao-mcp-server-aaaaaaaa",
        "cao-ops-mcp-server-bbbbbbbb",
        "demo-tools-cccccccc",
    ]
    with patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg):
        p._unregister_mcp_servers()
    servers = json.loads(cfg.read_text())["mcpServers"]
    # still used by other-tid -> survives, without us
    assert servers["cao-mcp-server-aaaaaaaa"]["caoTerminalIds"] == ["other-tid"]
    # we were the last user -> removed
    assert "cao-ops-mcp-server-bbbbbbbb" not in servers
    # no owner field any more -> not ours to touch
    assert servers["demo-tools-cccccccc"] == user_replaced
    assert p._mcp_server_names == []


# --------------------------------------------------------------------------- #
# Concurrent initialization — regression test for MCP config cross-wiring
# --------------------------------------------------------------------------- #


def test_concurrent_inits_share_one_identity_free_entry(tmp_path):
    """Regression test for #940 (and for the #509 race that preceded it).

    Every agy process starts every server in the shared mcp_config.json. With
    one entry per terminal pinning CAO_TERMINAL_ID, a reviewer launched while
    its developer was alive ran the developer's entry as well, and whenever the
    model picked that copy, the reviewer's send_message reached the supervisor
    under the developer's terminal id. Two terminals with the same profile must
    now register one shared entry that names no terminal for agy, and tearing
    one down must leave the entry to the other."""
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    profile = AgentProfile(
        name="dev_gemini",
        description="Dev",
        system_prompt="You develop.",
        mcpServers={"cao-mcp-server": {"command": "uvx", "args": ["cao-mcp-server"]}},
    )
    p_a = make_provider(terminal_id="terminal-A", agent_profile="dev_gemini")
    p_b = make_provider(terminal_id="terminal-B", agent_profile="dev_gemini")
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
        patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
    ):
        p_a._build_agy_command()
        p_b._build_agy_command()

        servers = json.loads(cfg.read_text())["mcpServers"]
        # Exactly one CAO entry: each agy runs one cao-mcp-server, its own.
        assert list(servers) == list(_cao_entries(servers, "cao-mcp-server"))
        key, entry = _cao_entry(servers, "cao-mcp-server")
        assert entry["caoTerminalIds"] == ["terminal-A", "terminal-B"]
        assert _pins_a_terminal(servers) == []
        assert p_a._mcp_server_names == p_b._mcp_server_names == [key]

        # Cleanup of A leaves the entry to B ...
        p_a._unregister_mcp_servers()
        servers = json.loads(cfg.read_text())["mcpServers"]
        assert servers[key]["caoTerminalIds"] == ["terminal-B"]
        # ... and the last user's cleanup removes it.
        p_b._unregister_mcp_servers()
        assert key not in json.loads(cfg.read_text())["mcpServers"]


def _register_profiles(cfg, terminals_and_profiles):
    """Run _build_agy_command for each (terminal_id, AgentProfile) in order."""
    providers = []
    for terminal_id, profile in terminals_and_profiles:
        p = make_provider(terminal_id=terminal_id, agent_profile=profile.name)
        with (
            patch(
                "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
                return_value="/usr/local/bin/agy",
            ),
            patch(
                "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
                return_value=profile,
            ),
            patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
        ):
            p._build_agy_command()
        providers.append(p)
    return providers


def test_profile_env_cannot_pin_a_terminal_identity(tmp_path, caplog):
    """A CAO_TERMINAL_ID in a profile's server env would be started by every
    agy process, so it is dropped (with a warning); the rest of the env stays."""
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    profile = AgentProfile(
        name="dev_gemini",
        description="Dev",
        mcpServers={
            "cao-mcp-server": {
                "command": "uvx",
                "args": ["cao-mcp-server"],
                "env": {"CAO_TERMINAL_ID": "pinned", "CAO_API_URL": "http://localhost:9889"},
            }
        },
    )
    with caplog.at_level("WARNING", logger="cli_agent_orchestrator.providers.antigravity_cli"):
        _register_profiles(cfg, [("test-tid", profile)])

    servers = json.loads(cfg.read_text())["mcpServers"]
    _, entry = _cao_entry(servers, "cao-mcp-server")
    assert entry["env"] == {"CAO_API_URL": "http://localhost:9889"}
    assert _pins_a_terminal(servers) == []
    assert "Ignoring CAO_TERMINAL_ID" in caplog.text


def test_same_server_name_with_different_configs_gets_separate_entries(tmp_path):
    """Two profiles that declare the same server name with different configs
    must not overwrite each other's entry: each config gets its own key."""
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"

    def profile(name, token):
        return AgentProfile(
            name=name,
            description=name,
            mcpServers={"github": {"command": "gh-mcp", "args": [], "env": {"TOKEN": token}}},
        )

    p_dev, p_rev = _register_profiles(
        cfg, [("dev-tid", profile("dev", "dev-token")), ("rev-tid", profile("rev", "rev-token"))]
    )

    entries = _cao_entries(json.loads(cfg.read_text())["mcpServers"], "github")
    assert len(entries) == 2
    by_owner = {tuple(e["caoTerminalIds"]): e["env"]["TOKEN"] for e in entries.values()}
    assert by_owner == {("dev-tid",): "dev-token", ("rev-tid",): "rev-token"}
    assert p_dev._mcp_server_names != p_rev._mcp_server_names


def test_shared_entry_keeps_fields_the_user_added(tmp_path):
    """The shared entry outlives any one terminal, so a later registration must
    keep what the user set on it (e.g. ``agy mcp disable`` / the /mcp panel)
    while adding its own ownership."""
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    profile = AgentProfile(
        name="dev_gemini",
        description="Dev",
        mcpServers={"cao-mcp-server": {"command": "uvx", "args": ["cao-mcp-server"]}},
    )
    _register_profiles(cfg, [("terminal-A", profile)])
    data = json.loads(cfg.read_text())
    key, _ = _cao_entry(data["mcpServers"], "cao-mcp-server")
    data["mcpServers"][key]["disabledTools"] = ["assign"]
    # ... but not a hand-added terminal identity, which every agy would start.
    data["mcpServers"][key]["env"] = {"CAO_TERMINAL_ID": "terminal-A", "KEEP": "1"}
    cfg.write_text(json.dumps(data))

    _register_profiles(cfg, [("terminal-B", profile)])

    servers = json.loads(cfg.read_text())["mcpServers"]
    entry = servers[key]
    assert entry["disabledTools"] == ["assign"]
    assert entry["env"] == {"KEEP": "1"}
    assert _pins_a_terminal(servers) == []
    assert entry["caoTerminalIds"] == ["terminal-A", "terminal-B"]


def test_shared_entry_key_ignores_field_order():
    """Every terminal must compute the same key for the same server config."""
    from cli_agent_orchestrator.providers.antigravity_cli import _shared_mcp_entry_key

    a = {"command": "uvx", "args": ["cao-mcp-server"], "env": {"A": "1", "B": "2"}}
    b = {"env": {"B": "2", "A": "1"}, "args": ["cao-mcp-server"], "command": "uvx"}
    assert _shared_mcp_entry_key("cao-mcp-server", a) == _shared_mcp_entry_key("cao-mcp-server", b)
    assert re.fullmatch(r"cao-mcp-server-[0-9a-f]{8}", _shared_mcp_entry_key("cao-mcp-server", a))
    assert _shared_mcp_entry_key("cao-mcp-server", a) != _shared_mcp_entry_key(
        "cao-mcp-server", {**a, "args": ["other"]}
    )


# --------------------------------------------------------------------------- #
# launch.py PROVIDERS_REQUIRING_WORKSPACE_ACCESS
# --------------------------------------------------------------------------- #


def test_antigravity_cli_in_workspace_access_set():
    # agy launches with --dangerously-skip-permissions, so it must trigger the
    # unrestricted-launch warning like the other full-access providers.
    from cli_agent_orchestrator.cli.commands.launch import (
        PROVIDERS_REQUIRING_WORKSPACE_ACCESS,
    )

    assert "antigravity_cli" in PROVIDERS_REQUIRING_WORKSPACE_ACCESS


# --------------------------------------------------------------------------- #
# initialize() lifecycle
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_initialize_success(monkeypatch):
    p = make_provider(model="Gemini 3.1 Pro (High)")

    sent = {}

    class FakeBackend:
        def send_keys(self, session, window, command):
            sent["command"] = command

    async def fake_wait_for_shell(tid, timeout):
        return True

    async def fake_wait_until_status(tid, statuses, timeout):
        return True

    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
        lambda b: "/usr/local/bin/agy",
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.antigravity_cli.get_backend", lambda: FakeBackend()
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.antigravity_cli.wait_for_shell", fake_wait_for_shell
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.antigravity_cli.wait_until_status",
        fake_wait_until_status,
    )

    assert await p.initialize() is True
    assert p._initialized is True
    assert sent["command"].startswith("agy --dangerously-skip-permissions")


@pytest.mark.asyncio
async def test_initialize_raises_when_shell_times_out(monkeypatch):
    async def fake_wait_for_shell(tid, timeout):
        return False

    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.antigravity_cli.wait_for_shell", fake_wait_for_shell
    )
    with pytest.raises(TimeoutError, match="Shell"):
        await make_provider().initialize()


@pytest.mark.asyncio
async def test_initialize_raises_when_agy_times_out(monkeypatch):
    class FakeBackend:
        def send_keys(self, session, window, command):
            pass

    async def fake_wait_for_shell(tid, timeout):
        return True

    async def fake_wait_until_status(tid, statuses, timeout):
        return False

    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
        lambda b: "/usr/local/bin/agy",
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.antigravity_cli.get_backend", lambda: FakeBackend()
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.antigravity_cli.wait_for_shell", fake_wait_for_shell
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.antigravity_cli.wait_until_status",
        fake_wait_until_status,
    )
    with pytest.raises(TimeoutError, match="initialization timed out"):
        await make_provider().initialize()


# --------------------------------------------------------------------------- #
# GC: prune stale MCP config entries (finding 2)
# --------------------------------------------------------------------------- #


def test_prune_stale_mcp_entries_on_register(tmp_path):
    """_register_mcp_servers releases dead terminals from shared entries,
    removes shared entries no live terminal uses, drops per-terminal entries
    in the pre-#940 shape whether or not their terminal is alive, preserves
    every non-CAO entry, and adds the new terminal's entry."""
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    user_pinned = {"command": "x", "args": [], "env": {"CAO_TERMINAL_ID": "live-tid"}}
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    # Pre-#940 per-terminal entries -- pruned even for a live
                    # terminal: every agy that starts would run them under
                    # that terminal's id. (A running agy keeps its servers.)
                    "cao-mcp-server-dead-tid": {
                        "command": "cao-mcp-server",
                        "args": [],
                        "env": {"CAO_TERMINAL_ID": "dead-tid"},
                    },
                    "cao-mcp-server-live-tid": {
                        "command": "cao-mcp-server",
                        "args": [],
                        "env": {"CAO_TERMINAL_ID": "live-tid"},
                    },
                    # Shared entry with a dead and a live user -- keeps the live one
                    "cao-ops-mcp-server-aaaaaaaa": {
                        "command": "cao-ops-mcp-server",
                        "args": [],
                        "caoTerminalIds": ["dead-tid", "live-tid"],
                    },
                    # Shared entry only a dead terminal used -- removed
                    "demo-tools-bbbbbbbb": {
                        "command": "demo-server",
                        "args": [],
                        "caoTerminalIds": ["dead-tid"],
                    },
                    # CAO-managed but with a mangled owner list -- nobody live, removed
                    "demo-tools-cccccccc": {
                        "command": "demo-server",
                        "args": [],
                        "caoTerminalIds": "not-a-list",
                    },
                    # Non-CAO entries -- survive, even one setting CAO_TERMINAL_ID
                    # under a key that is not CAO's per-terminal shape
                    "user-custom-server": {
                        "command": "my-server",
                        "args": [],
                    },
                    "user-pinned": user_pinned,
                }
            }
        )
    )
    profile = AgentProfile(
        name="dev_gemini",
        description="Dev",
        system_prompt="You develop.",
        mcpServers={"cao-mcp-server": {"command": "uvx", "args": ["cao-mcp-server"]}},
    )
    p = make_provider(terminal_id="new-tid", agent_profile="dev_gemini")

    def fake_get_terminal_metadata(tid):
        # live-tid exists, dead-tid does not, new-tid is "us" (would also
        # return truthy from a real DB since we're registering it).
        return {"id": tid} if tid in ("live-tid", "new-tid") else None

    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
        patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
        # Override the autouse no-op to let the real prune logic run
        patch.object(
            AntigravityCliProvider,
            "_prune_stale_mcp_entries",
            _real_prune_stale_mcp_entries,
        ),
        patch(
            "cli_agent_orchestrator.clients.database.get_terminal_metadata",
            side_effect=fake_get_terminal_metadata,
        ),
    ):
        p._build_agy_command()

    servers = json.loads(cfg.read_text())["mcpServers"]
    # Pre-#940 per-terminal entries pruned, dead or alive
    assert "cao-mcp-server-dead-tid" not in servers
    assert "cao-mcp-server-live-tid" not in servers
    # Dead user released from a shared entry, entry kept for the live one
    assert servers["cao-ops-mcp-server-aaaaaaaa"]["caoTerminalIds"] == ["live-tid"]
    # Shared entries nobody alive uses -> removed
    assert "demo-tools-bbbbbbbb" not in servers
    assert "demo-tools-cccccccc" not in servers
    # Non-CAO entries preserved verbatim
    assert servers["user-custom-server"] == {"command": "my-server", "args": []}
    assert servers["user-pinned"] == user_pinned
    # New shared entry added, owned by the new terminal
    _, entry = _cao_entry(servers, "cao-mcp-server")
    assert entry["caoTerminalIds"] == ["new-tid"]


# --------------------------------------------------------------------------- #
# Cleanup future exception surfacing (finding 3)
# --------------------------------------------------------------------------- #


def test_cleanup_logs_unregister_exception(caplog):
    """When _unregister_mcp_servers raises on a worker thread, the exception
    is logged (not silently swallowed)."""
    import asyncio

    from cli_agent_orchestrator.providers.antigravity_cli import _log_cleanup_exception

    # Simulate a future that completed with an exception
    loop = asyncio.new_event_loop()
    fut = loop.create_future()
    fut.set_exception(OSError("disk full"))

    with caplog.at_level("ERROR", logger="cli_agent_orchestrator.providers.antigravity_cli"):
        _log_cleanup_exception(fut)

    assert "disk full" in caplog.text
    assert "_unregister_mcp_servers" in caplog.text
    loop.close()


def test_cwd_reaches_the_shared_mcp_config(tmp_path):
    """Reported by review 5222539218 on #584 (item 4).

    Antigravity documents ``cwd`` ("Working directory for `stdio` servers."), so an
    agent plugin's declared directory is carried natively into mcp_config.json
    rather than through the ``/bin/sh`` wrapper the formats without such a field
    need.
    """
    import json

    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    cfg = tmp_path / "mcp_config.json"
    profile = AgentProfile(
        name="worker",
        description="Worker",
        system_prompt="Work.",
        mcpServers={"demo-tools": {"command": "demo-server", "args": [], "cwd": "/plugins/demo"}},
    )
    p = make_provider(agent_profile="worker")
    with (
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.shutil.which",
            return_value="/usr/local/bin/agy",
        ),
        patch(
            "cli_agent_orchestrator.providers.antigravity_cli.load_agent_profile",
            return_value=profile,
        ),
        patch.object(AntigravityCliProvider, "_mcp_config_path", return_value=cfg),
    ):
        p._build_agy_command()

    _, entry = _cao_entry(json.loads(cfg.read_text())["mcpServers"], "demo-tools")
    assert entry["cwd"] == "/plugins/demo"
    assert entry["command"] == "demo-server", "must NOT be shimmed: the format has a cwd field"


# --------------------------------------------------------------------------- #
# Mid-burst PROCESSING probe
# --------------------------------------------------------------------------- #


def test_provider_opts_into_midburst_probe():
    """agy animates its spinner for the whole turn, so only the probe sees the
    turn: without it the terminal read IDLE until the turn ended, and the
    delivery check re-sent a task that the worker was already running (live,
    agy 1.3.3, 2026-10-11)."""
    assert make_provider().supports_midburst_processing_probe is True


def test_probe_sees_the_processing_footer():
    screen = ["> analyze this", "⣽  Working...", "─" * 80, "esc to cancel   Gemini 3.1 Pro"]
    assert make_provider().probe_processing_from_screen(screen) is True


def test_probe_needs_positive_evidence():
    screen = ["> analyze this", "─" * 80, "? for shortcuts   Gemini 3.1 Pro"]
    assert make_provider().probe_processing_from_screen(screen) is False


def test_probe_leaves_an_approval_prompt_to_the_detector():
    screen = ["Do you want to allow this action? [y/n]", "esc to cancel   Gemini 3.1 Pro"]
    assert make_provider().probe_processing_from_screen(screen) is False


def test_probe_changes_no_turn_state():
    provider = make_provider()
    turns = provider._turns
    provider.probe_processing_from_screen(["esc to cancel   Gemini 3.1 Pro"])
    assert provider._turns == turns
