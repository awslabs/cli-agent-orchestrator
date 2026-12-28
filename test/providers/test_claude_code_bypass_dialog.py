"""When the startup handler answers Claude Code's "Bypass Permissions mode" dialog (#1781).

The phrase "Yes, I accept" alone used to be enough, and the handler read it from the
history, so the same words in scrollback, in a file preview, or on the screen of a launch
that never asked for bypass mode were answered with ``Down`` and ``Enter``. The dialog is
now answered only when the launch asked for bypass mode (the flag, or ``--permission-mode
bypassPermissions``) and the dialog is on the visible screen, in its bottom rows, with the
shape recorded from Claude Code 2.1.352.

No test here depends on wall-clock time. The handler's ``time.monotonic`` and
``asyncio.sleep`` are replaced by a fake clock that only a sleep moves forward, so a run
ends after a counted number of polls (``outer_timeout`` / 0.01 s per poll) however slow
the machine is.
"""

import asyncio
import logging
import re
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import List, Optional
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

_CC = "cli_agent_orchestrator.providers.claude_code"
_REAL_SLEEP = asyncio.sleep
_DIALOG = (Path(__file__).parent / "fixtures" / "claude_code_1781_bypass_dialog.txt").read_text()

FLAG_COMMAND = "unset X; claude --dangerously-skip-permissions"
MODE_COMMAND = "unset X; claude --permission-mode bypassPermissions --model haiku"
DEFAULT_COMMAND = "unset X; claude --permission-mode default --model haiku"
ROOT_COMMAND = "unset X; claude"

_BANNER = (
    " ▐▛███▛█   Claude Code v2.1.352\n"
    "▝▜██████▀  Opus 5.5 · API Usage Billing\n"
    " ▝▝   ▝▝   /work\n"
)
_REPL = (
    "────────────────────────────────────────────────────────────\n"
    "❯ \n"
    "────────────────────────────────────────────────────────────\n"
    "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
)
_TRUST = (
    "────────────────────────────────────────────────────────────\n"
    " Accessing workspace:\n"
    " Quick safety check: Is this a project you created or one you trust?\n"
    " ❯ No, exit\n"
    "   Yes, I trust this folder\n"
    " enter to confirm · esc to cancel\n"
)


class _Screen:
    """A backend whose viewport and history can differ, and that records keys."""

    def __init__(self, history: str, visible: Optional[str] = None, on_enter: Optional[str] = None):
        self.history = history
        self.visible = history if visible is None else visible
        self.on_enter = on_enter  # what the viewport shows once Enter is pressed
        self.keys: List[str] = []
        self.visible_reads = 0

    def get_history(self, session_name, window_name, **kwargs) -> str:
        if kwargs.get("visible_only"):
            self.visible_reads += 1
            return self.visible
        return self.history

    def send_special_key(self, session_name, window_name, key) -> None:
        self.keys.append(key)
        if key == "Enter" and self.on_enter is not None:
            self.visible = self.on_enter


class _Sequenced(_Screen):
    """A viewport that shows one frame per read (the last repeats); the history is the last frame."""

    def __init__(self, frames: List[str], on_enter: Optional[str] = None):
        super().__init__(history=frames[-1], on_enter=on_enter)
        self.frames = frames

    def get_history(self, session_name, window_name, **kwargs) -> str:
        if kwargs.get("visible_only"):
            frame = self.frames[min(self.visible_reads, len(self.frames) - 1)]
            self.visible_reads += 1
            return self.visible if self.on_enter is not None and self.keys else frame
        return self.history


class _FakeClock:
    """The handler's clock. Only a sleep moves it, by 1% of the time asked for.

    The handler sleeps 1.0 s between polls, so one poll costs 0.01 s of fake time: the
    ``outer_timeout`` of 1.0 allows about 100 polls and the ``idle_gap`` of 0.3 about 30,
    whatever the real speed of the machine.
    """

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds * 0.01
        await _REAL_SLEEP(0)  # let the other tasks and the worker threads run


def _run(screen: _Screen, command: Optional[str], *, outer_timeout: float = 1.0) -> List[str]:
    provider = ClaudeCodeProvider("t1781", "sess", "win")
    clock = _FakeClock()

    async def go() -> None:
        # Patch the module's own `time` name, not time.monotonic: asyncio's loop reads that.
        with (
            patch("cli_agent_orchestrator.backends.registry._backend", screen),
            patch(f"{_CC}.asyncio.sleep", clock.sleep),
            patch(f"{_CC}.time", SimpleNamespace(monotonic=clock.monotonic)),
        ):
            # The timeout is only a guard against a hang; the fake clock ends the handler.
            await asyncio.wait_for(
                provider._handle_startup_prompts(
                    idle_gap=0.3, outer_timeout=outer_timeout, command=command
                ),
                timeout=60,
            )

    asyncio.run(go())
    return screen.keys


# ---------------------------------------------------------------------------
# The recorded dialog is answered, once, for both ways of asking for bypass
# ---------------------------------------------------------------------------


class TestTheRecordedDialogIsAnswered:
    @pytest.mark.parametrize("command", [FLAG_COMMAND, MODE_COMMAND], ids=["flag", "mode"])
    def test_answered_once_with_down_and_enter(self, command):
        # After Enter the viewport moves on, but the history keeps the dialog's words.
        screen = _Screen(history=_DIALOG, visible=_DIALOG, on_enter=_BANNER + _REPL)

        assert _run(screen, command) == ["Down", "Enter"]

    def test_the_recorded_fixture_has_the_shape_the_check_reads(self):
        assert ClaudeCodeProvider._bypass_dialog_on_screen(_DIALOG) is True

    @pytest.mark.parametrize(
        "variant",
        [
            _DIALOG.replace("❯ No, exit", "  No, exit").replace(
                "    Yes, I accept", "  ❯ Yes, I accept"
            ),
            _DIALOG.replace("❯ No, exit", "❯ 1. No, exit").replace(
                "Yes, I accept", "2. Yes, I accept"
            ),
            "\x1b[1m" + _DIALOG.replace("WARNING", "\x1b[31mWARNING\x1b[0m") + "\x1b[0m",
            "\n" * 30 + _DIALOG + "\n" * 30,  # drawn near the top of a tall, otherwise blank pane
        ],
        ids=["cursor-on-accept", "numbered", "escapes", "blank-rows-around"],
    )
    def test_other_renderings_of_the_same_dialog_are_still_answered(self, variant):
        assert ClaudeCodeProvider._bypass_dialog_on_screen(variant) is True

    def test_the_trust_dialog_in_front_of_it_is_left_to_its_own_branch(self):
        # 2.1.352 draws trust first and bypass second. Only trust is on screen at first.
        screen = _Screen(history=_TRUST, on_enter=_DIALOG)
        screen.send_special_key = lambda s, w, k: _trust_then_bypass(screen, k)  # type: ignore

        keys = _run(screen, FLAG_COMMAND, outer_timeout=2.0)

        # trust: Enter (the cursor is on "No, exit", so Down first), then bypass: Down, Enter.
        assert keys == ["Down", "Enter", "Down", "Enter"]


def _trust_then_bypass(screen: _Screen, key: str) -> None:
    screen.keys.append(key)
    if key == "Enter":
        if "Yes, I trust this folder" in screen.visible:
            screen.history = _TRUST + _DIALOG
            screen.visible = _DIALOG
        else:
            screen.visible = _BANNER + _REPL


# ---------------------------------------------------------------------------
# Each of these must send no key
# ---------------------------------------------------------------------------


class TestNoKeyIsSent:
    def test_the_words_only_in_scrollback(self):
        # The history still holds a dialog that is long gone; the screen shows the REPL.
        screen = _Screen(history=_DIALOG + "\n" * 5 + _BANNER + _REPL, visible=_BANNER + _REPL)

        assert _run(screen, FLAG_COMMAND) == []
        assert screen.visible_reads >= 1, "the viewport was consulted, not just the history"

    def test_the_words_in_scrollback_while_another_dialog_is_on_screen(self):
        screen = _Screen(history=_DIALOG + _TRUST, visible=_TRUST)

        # Only the trust branch answers (Down, Enter). Had the bypass branch fired on the
        # phrase in the history, its own Down, Enter would come first and make four keys.
        assert _run(screen, FLAG_COMMAND) == ["Down", "Enter"]

    @pytest.mark.parametrize(
        "command", [DEFAULT_COMMAND, ROOT_COMMAND, None], ids=["mode", "root", "none"]
    )
    def test_the_dialog_on_screen_in_a_launch_that_did_not_ask_for_bypass(self, command):
        screen = _Screen(history=_DIALOG, visible=_DIALOG)

        assert _run(screen, command) == []
        assert screen.visible_reads == 0, "a launch that did not ask never needs the screen"

    def test_a_preview_of_the_dialog_with_the_session_drawn_below_it(self):
        # A Read or Bash result that printed the dialog's text, then the REPL under it.
        preview = "".join(f"  │ {line}\n" for line in _DIALOG.splitlines())
        screen = _Screen(history=_BANNER + preview + _REPL)

        assert _run(screen, FLAG_COMMAND) == []
        assert ClaudeCodeProvider._bypass_dialog_on_screen(screen.visible) is False

    def test_a_file_preview_that_quotes_only_the_option_words(self):
        page = (
            "⏺ Read(docs/terms.md)\n"
            "  ⎿  1  ## Terms\n"
            "     2  Click Yes, I accept to continue.\n"
            "     3  Bypass Permissions mode is explained below.\n" + _REPL
        )
        screen = _Screen(history=page)

        assert _run(screen, FLAG_COMMAND) == []

    def test_a_shell_banner_that_has_the_words(self):
        banner = (
            "Last login: Thu Dec 17 13:00:00 on ttys001\n"
            "Warning: Bypass Permissions mode is available here.\n"
            "  By continuing you agree: Yes, I accept\n"
            "user@host work % claude --dangerously-skip-permissions\n"
        )
        screen = _Screen(history=banner)

        assert _run(screen, FLAG_COMMAND) == []

    @pytest.mark.parametrize(
        "mangled",
        [
            _DIALOG.replace("Bypass Permissions mode", "bypass permissions mode"),
            _DIALOG.replace("Yes, I accept", "yes, i accept"),
            re.sub(r"[❯>]", " ", _DIALOG),  # no choice cursor on the list
            _DIALOG.replace("WARNING: Claude Code running in Bypass Permissions mode", "Notice"),
        ],
        ids=["title-case", "option-case", "no-cursor", "no-title"],
    )
    def test_the_words_are_matched_as_drawn_and_the_shape_is_required(self, mangled):
        assert ClaudeCodeProvider._bypass_dialog_on_screen(mangled) is False
        assert _run(_Screen(history=mangled), FLAG_COMMAND) == []


# ---------------------------------------------------------------------------
# The decision about the command
# ---------------------------------------------------------------------------


class TestWhichCommandsAskForBypassMode:
    @pytest.mark.parametrize(
        "command, expected",
        [
            (FLAG_COMMAND, True),
            (MODE_COMMAND, True),
            ("claude --permission-mode bypassPermissions", True),
            (DEFAULT_COMMAND, False),
            ("claude --permission-mode plan", False),
            ("claude --permission-mode acceptEdits --agent bypassPermissions", False),
            ("claude --agent '--permission-mode bypassPermissions'", False),
            ("claude --agent --permission-mode", False),
            (ROOT_COMMAND, False),
            ("", False),
            (None, False),
            ("claude 'unbalanced", False),
        ],
    )
    def test_the_flag_or_the_bypass_permission_mode(self, command, expected):
        assert ClaudeCodeProvider._command_asks_for_bypass_mode(command) is expected

    def test_the_settings_write_stays_on_the_flag_alone(self):
        assert ClaudeCodeProvider._command_bypasses_permissions(MODE_COMMAND) is False
        assert ClaudeCodeProvider._command_bypasses_permissions(FLAG_COMMAND) is True


# ---------------------------------------------------------------------------
# Narrow panes: the title wraps; the cursor may already be on "Yes, I accept"
# ---------------------------------------------------------------------------


def _wrapped(text: str, width: int) -> str:
    """The recorded dialog as a pane *width* columns wide draws it: words wrapped, indent kept."""
    rows = []
    for line in text.splitlines():
        if not line.strip() or set(line.strip()) == {"─"}:
            rows.append(line[:width])
            continue
        indent = line[: len(line) - len(line.lstrip())]
        rows.extend(
            textwrap.wrap(line.strip(), width, initial_indent=indent, subsequent_indent=indent)
        )
    return "\n".join(rows)


def _accept_row_cursor(text: str) -> str:
    """The same dialog with the choice cursor already on "Yes, I accept"."""
    return text.replace("❯ No, exit", "  No, exit").replace(
        "    Yes, I accept", "  ❯ Yes, I accept"
    )


class TestNarrowPanes:
    def test_at_50_columns_the_title_really_is_split(self):
        screen = _wrapped(_DIALOG, 50)

        assert not any(
            "WARNING:" in r and "Bypass Permissions mode" in r for r in screen.split("\n")
        )
        assert any("WARNING:" in r for r in screen.split("\n"))

    @pytest.mark.parametrize("width", [80, 50, 40, 30])
    def test_the_recorded_dialog_wrapped_at_each_width_is_found(self, width):
        assert ClaudeCodeProvider._bypass_dialog_on_screen(_wrapped(_DIALOG, width)) is True

    @pytest.mark.parametrize("width", [80, 50])
    @pytest.mark.parametrize("command", [FLAG_COMMAND, MODE_COMMAND], ids=["flag", "mode"])
    def test_the_handler_answers_the_wrapped_dialog(self, width, command):
        screen_text = _wrapped(_DIALOG, width)
        screen = _Screen(history=screen_text, visible=screen_text, on_enter=_BANNER + _REPL)

        assert _run(screen, command) == ["Down", "Enter"]

    def test_a_title_cut_in_the_middle_of_a_word_is_found(self):
        title = "  WARNING: Claude Code running in Bypass Permissi\nons mode\n"
        screen = _DIALOG.replace(
            "  WARNING: Claude Code running in Bypass Permissions mode\n", title
        )

        assert title in screen
        assert ClaudeCodeProvider._bypass_dialog_on_screen(screen) is True

    def test_the_title_is_searched_in_the_whole_viewport(self):
        # A tall, wrapped body between the title and the options: well over 15 rows.
        body = "".join(f"  body row {i}\n" for i in range(30))
        screen = _DIALOG.replace("  https://code.claude.com/docs/en/security\n", body)

        assert ClaudeCodeProvider._bypass_dialog_on_screen(screen) is True

    def test_the_two_halves_of_the_title_need_to_be_on_adjacent_rows(self):
        screen = _DIALOG.replace(
            "WARNING: Claude Code running in Bypass Permissions mode",
            "WARNING: Claude Code running in\n  some other row\n  Bypass Permissions mode",
        )

        assert ClaudeCodeProvider._bypass_dialog_on_screen(screen) is False

    def test_the_option_still_has_to_be_in_the_bottom_rows_on_a_narrow_pane(self):
        preview = "".join(f"  │ {r}\n" for r in _wrapped(_DIALOG, 50).splitlines())

        assert _run(_Screen(history=_BANNER + preview + _REPL), FLAG_COMMAND) == []


class TestCursorAlreadyOnAccept:
    @pytest.mark.parametrize(
        "variant",
        [
            _accept_row_cursor(_DIALOG),
            _accept_row_cursor(_DIALOG)
            .replace("No, exit", "1. No, exit")
            .replace("Yes, I accept", "2. Yes, I accept"),
        ],
        ids=["plain", "numbered"],
    )
    @pytest.mark.parametrize("command", [FLAG_COMMAND, MODE_COMMAND], ids=["flag", "mode"])
    def test_only_enter_is_sent(self, variant, command):
        screen = _Screen(history=variant, visible=variant, on_enter=_BANNER + _REPL)

        # A Down here could wrap the list round to "No, exit".
        assert _run(screen, command) == ["Enter"]

    def test_the_cursor_on_no_exit_still_gets_down_and_enter(self):
        screen = _Screen(history=_DIALOG, visible=_DIALOG, on_enter=_BANNER + _REPL)

        assert _run(screen, FLAG_COMMAND) == ["Down", "Enter"]

    def test_which_option_the_cursor_is_on_is_read_from_the_screen(self):
        read = ClaudeCodeProvider._bypass_dialog_cursor_option

        assert read(_DIALOG) == "No, exit"
        assert read(_accept_row_cursor(_DIALOG)) == "Yes, I accept"
        assert read(_BANNER + _REPL) is None


# ---------------------------------------------------------------------------
# Two edges of the shape check
# ---------------------------------------------------------------------------


class TestEdgesOfTheShapeCheck:
    def test_the_title_as_the_first_row_of_a_pane_too_short_for_the_whole_dialog(self):
        # In a pane too short for the whole dialog, its top border has scrolled off and the
        # title is the first row the pane shows, with no row above it to pair it with.
        short_pane = _DIALOG[_DIALOG.index("  WARNING:") :]
        assert short_pane.lstrip().startswith("WARNING:")

        screen = _Screen(history=short_pane, visible=short_pane, on_enter=_BANNER + _REPL)

        assert ClaudeCodeProvider._bypass_dialog_on_screen(short_pane) is True
        assert _run(screen, FLAG_COMMAND) == ["Down", "Enter"]

    def test_a_prompt_box_that_quotes_the_option_words_is_not_the_dialog(self):
        # The user typed a sentence that ends in "Yes, I accept" after a tool printed the
        # dialog's text. The prompt box carries the cursor glyph, but its text does not
        # start with an option, so no key may be sent into it: Enter would submit the sentence.
        preview = "".join(f"  │ {line}\n" for line in _DIALOG.splitlines())
        typed = _REPL.replace("❯ \n", "❯ the dialog says Yes, I accept\n")
        page = _BANNER + preview + typed
        screen = _Screen(history=page)

        assert "❯ the dialog says Yes, I accept" in page
        assert ClaudeCodeProvider._bypass_dialog_cursor_option(page) is None
        assert _run(screen, FLAG_COMMAND) == []


# ---------------------------------------------------------------------------
# A dialog the shape check does not recognise is reported, once, and not answered
# ---------------------------------------------------------------------------


def _bypass_warnings(caplog) -> List[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and r.name == _CC and "ypass" in r.getMessage()
    ]


class TestAnUnrecognisedDialogIsReported:
    # The option has four non-blank rows below it (a footer that wraps over three rows),
    # where the check allows two. The last row is a user-chosen string that must never be logged.
    _SENTINEL = "SENTINEL-user-text-do-not-log"
    _TALL_FOOTER = _DIALOG.rstrip("\n") + f"\n  more footer\n  and more\n  {_SENTINEL}\n"

    def test_one_warning_per_launch_and_nothing_is_typed(self, caplog):
        screen = _Screen(history=self._TALL_FOOTER)
        assert ClaudeCodeProvider._bypass_dialog_on_screen(self._TALL_FOOTER) is False

        with caplog.at_level(logging.WARNING, logger=_CC):
            keys = _run(screen, FLAG_COMMAND)

        assert keys == []
        assert (
            screen.visible_reads >= 3
        ), "three or more mismatched polls, so 'one' is not a single poll"
        warnings = _bypass_warnings(caplog)
        assert len(warnings) == 1
        assert "did not answer" in warnings[0]
        assert "4 non-blank rows" in warnings[0], "names what was seen"
        assert len(warnings[0]) < 400
        assert self._SENTINEL not in caplog.text

    def test_a_recognised_dialog_logs_none(self, caplog):
        screen = _Screen(history=_DIALOG, visible=_DIALOG, on_enter=_BANNER + _REPL)

        with caplog.at_level(logging.WARNING, logger=_CC):
            keys = _run(screen, FLAG_COMMAND)

        assert keys == ["Down", "Enter"]
        assert _bypass_warnings(caplog) == []

    def test_the_words_only_in_scrollback_log_none(self, caplog):
        screen = _Screen(history=_DIALOG + "\n" * 5 + _BANNER + _REPL, visible=_BANNER + _REPL)

        with caplog.at_level(logging.WARNING, logger=_CC):
            assert _run(screen, FLAG_COMMAND) == []

        assert _bypass_warnings(caplog) == []

    def test_a_launch_that_did_not_ask_for_bypass_logs_none(self, caplog):
        screen = _Screen(history=self._TALL_FOOTER)

        with caplog.at_level(logging.WARNING, logger=_CC):
            assert _run(screen, DEFAULT_COMMAND) == []

        assert _bypass_warnings(caplog) == []

    def test_a_half_drawn_dialog_that_the_next_poll_answers_logs_none(self, caplog):
        half_drawn = re.sub(r"[❯>]", " ", _DIALOG)  # the cursor is not drawn yet
        screen = _Sequenced([half_drawn, _DIALOG], on_enter=_BANNER + _REPL)

        with caplog.at_level(logging.WARNING, logger=_CC):
            keys = _run(screen, FLAG_COMMAND)

        assert keys == ["Down", "Enter"]
        assert screen.visible_reads >= 2
        assert _bypass_warnings(caplog) == []

    def test_two_polls_in_a_row_log_one_warning_and_a_later_dialog_is_still_answered(self, caplog):
        unrecognised = re.sub(r"[❯>]", " ", _DIALOG)
        screen = _Sequenced([unrecognised, unrecognised, _DIALOG], on_enter=_BANNER + _REPL)

        with caplog.at_level(logging.WARNING, logger=_CC):
            keys = _run(screen, FLAG_COMMAND)

        assert keys == ["Down", "Enter"]
        assert len(_bypass_warnings(caplog)) == 1
