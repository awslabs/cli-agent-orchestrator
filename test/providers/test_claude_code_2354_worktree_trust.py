"""Claude Code 2.1.354 workspace trust dialog in a git worktree.

When Claude Code starts inside a git worktree, the trust dialog names the repository:
``Trust this repository?``, ``Opened from <worktree>`` and ``Yes, I trust this repository``.
In a plain folder it still says ``Yes, I trust this folder``.

``TRUST_PROMPT_PATTERN`` matched only the folder text. In a worktree, CAO did not answer
the dialog, the status was ``waiting_user_answer``, and the terminal never became ready.

The fixture is a real ``tmux capture-pane -e -p`` capture from 2.1.354, started in a git
worktree with an empty HOME. The paths are replaced with ``/work`` and ``/work-wt``.
"""

from __future__ import annotations

from pathlib import Path
from test.providers.claude_ready_screen import READY_SCREEN
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.claude_code import (
    ClaudeCodeProvider,
    trust_cursor_on_trust_row,
    trust_dialog_on_screen,
)
from cli_agent_orchestrator.services.agui.handoff_approval import classify_reason
from cli_agent_orchestrator.utils.text import plain_screen_text, strip_terminal_escapes

FIXTURE = Path(__file__).parent / "fixtures" / "claude_code_2354_worktree_trust_dialog.txt"


def _screen() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def _provider(mock_backend) -> ClaudeCodeProvider:
    mock_backend.get_native_status.return_value = None
    mock_backend.supports_event_inbox.return_value = False
    mock_backend.get_history.return_value = ""
    return ClaudeCodeProvider("test123", "test-session", "window-0")


def test_the_fixture_is_the_repository_variant():
    text = strip_terminal_escapes(_screen())
    assert "Trust this repository?" in text
    assert "Yes, I trust this repository" in text
    assert "Yes, I trust this folder" not in text


@pytest.mark.asyncio
@patch("cli_agent_orchestrator.backends.registry._backend")
async def test_startup_moves_from_no_to_the_repository_row_and_accepts(mock_backend):
    """2.1.354 puts the cursor on ``No, exit``, so CAO sends Down, then Enter."""
    mock_backend.get_history.side_effect = [_screen(), READY_SCREEN]

    provider = ClaudeCodeProvider("test123", "test-session", "window-0")
    await provider._handle_startup_prompts(idle_gap=5.0)

    keys = [call.args[2] for call in mock_backend.send_special_key.call_args_list]
    assert keys == ["Down", "Enter"]


@pytest.mark.asyncio
@patch("cli_agent_orchestrator.backends.registry._backend")
async def test_startup_sends_only_enter_when_the_cursor_is_on_the_repository_row(mock_backend):
    screen = _screen().replace("❯", " ")
    screen = screen.replace("   Yes, I trust this repository", " ❯ Yes, I trust this repository")
    mock_backend.get_history.side_effect = [screen, READY_SCREEN]

    provider = ClaudeCodeProvider("test123", "test-session", "window-0")
    await provider._handle_startup_prompts(idle_gap=5.0)

    keys = [call.args[2] for call in mock_backend.send_special_key.call_args_list]
    assert keys == ["Enter"]


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_repository_dialog_is_a_trust_prompt_and_not_waiting(mock_backend):
    """CAO answers this dialog itself, so it is not a question for a person."""
    screen = _screen()
    provider = _provider(mock_backend)
    frame = strip_terminal_escapes(screen).split("\n")
    assert provider.get_status_from_screen(frame) != TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status(screen) != TerminalStatus.WAITING_USER_ANSWER
    assert classify_reason("claude_code", screen) == "claude-code:trust_prompt"


def test_trust_cursor_row_check_reads_the_repository_row():
    text = strip_terminal_escapes(_screen())
    assert trust_cursor_on_trust_row(text) is False
    moved = text.replace("❯ No, exit", "  No, exit").replace(
        "  Yes, I trust this repository", "❯ Yes, I trust this repository"
    )
    assert trust_cursor_on_trust_row(moved) is True


def test_the_docs_name_the_repository_variant():
    """The provider and AG-UI docs give both trust rows, so a reader knows CAO answers both."""
    root = Path(__file__).resolve().parents[2]
    claude_doc = (root / "docs" / "claude-code.md").read_text(encoding="utf-8")
    agui_doc = (root / "docs" / "agui.md").read_text(encoding="utf-8")
    assert claude_doc.count("Yes, I trust this repository") >= 3
    assert "Yes, I trust this repository" in agui_doc
    providers_map = (root / "docs" / "feature-map" / "providers.md").read_text(encoding="utf-8")
    assert "repository row in a git worktree" in providers_map
    for copy in (
        "skills/agui-author/references/l2-constructs.md",
        "agent-plugin/cao-ag-ui-builder/skills/agui-author/references/l2-constructs.md",
        "src/cli_agent_orchestrator/skills/agui-author/references/l2-constructs.md",
    ):
        assert (root / copy).read_text(encoding="utf-8").count("Yes, I trust this repository") == 2


def test_the_trust_refusal_names_both_rows():
    """The AG-UI refusal tells the person which rows CAO accepts, in a worktree too."""
    import inspect

    from cli_agent_orchestrator.services.agui import handoff_approval

    source = inspect.getsource(handoff_approval)
    assert "folder' or 'Yes, I trust this repository', so Enter was not sent" in source


# --- The dialog's shape, not its words (Copilot review on #1958) ---------------------------

WRITE_FIXTURE = Path(__file__).parent / "fixtures" / "claude_code_2351_write_permission_prompt.txt"


def _write_preview_with_trust_words() -> str:
    """A Write permission dialog whose file preview holds the exact trust words."""
    screen = strip_terminal_escapes(WRITE_FIXTURE.read_text(encoding="utf-8"))
    assert "  1 hi" in screen
    return screen.replace("  1 hi", "Yes, I trust this repository")


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_write_preview_with_the_trust_words_is_still_waiting(mock_backend):
    """The preview row has the words, but a permission dialog is drawn under it.

    With the words alone, the status was not WAITING_USER_ANSWER, so queued input could
    answer the permission dialog. It must stay a question for a person.
    """
    screen = _write_preview_with_trust_words()
    original = strip_terminal_escapes(WRITE_FIXTURE.read_text(encoding="utf-8"))
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(screen.split("\n")) == TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status(screen) == TerminalStatus.WAITING_USER_ANSWER
    assert classify_reason("claude_code", screen) == classify_reason("claude_code", original)
    assert classify_reason("claude_code", screen) != "claude-code:trust_prompt"
    assert trust_dialog_on_screen(screen) is False


def _wrapped(screen: str) -> str:
    """The repository row as a narrow pane wraps it: the last word on the next row."""
    assert "   Yes, I trust this repository" in screen
    return screen.replace("   Yes, I trust this repository", "   Yes, I trust this\n   repository")


@pytest.mark.asyncio
@patch("cli_agent_orchestrator.backends.registry._backend")
async def test_startup_answers_a_wrapped_repository_row(mock_backend):
    mock_backend.get_history.side_effect = [_wrapped(_screen()), READY_SCREEN]

    provider = ClaudeCodeProvider("test123", "test-session", "window-0")
    await provider._handle_startup_prompts(idle_gap=5.0)

    keys = [call.args[2] for call in mock_backend.send_special_key.call_args_list]
    assert keys == ["Down", "Enter"]


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_wrapped_repository_row_is_read_as_one_row(mock_backend):
    text = _wrapped(strip_terminal_escapes(_screen()))
    assert trust_dialog_on_screen(text) is True
    assert trust_cursor_on_trust_row(text) is False
    moved = text.replace("❯ No, exit", "  No, exit").replace(
        "   Yes, I trust this\n", " ❯ Yes, I trust this\n"
    )
    assert trust_cursor_on_trust_row(moved) is True
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(text.split("\n")) != TerminalStatus.WAITING_USER_ANSWER
    assert classify_reason("claude_code", text) == "claude-code:trust_prompt"


BANNER = "$ cat motd\nYes, I trust this repository\n$ claude\n"


@pytest.mark.asyncio
@patch("cli_agent_orchestrator.backends.registry._backend")
async def test_the_trust_words_in_a_banner_do_not_answer_the_dialog_early(mock_backend):
    """The words in a shell banner drawn before the dialog are not the dialog.

    With the words alone, CAO sent Enter on the banner and set ``trust_accepted``, so the
    real dialog that came next was never answered.
    """
    assert trust_dialog_on_screen(BANNER) is False
    mock_backend.get_history.side_effect = [BANNER, BANNER + _screen(), READY_SCREEN]

    provider = ClaudeCodeProvider("test123", "test-session", "window-0")
    await provider._handle_startup_prompts(idle_gap=5.0)

    keys = [call.args[2] for call in mock_backend.send_special_key.call_args_list]
    assert keys == ["Down", "Enter"]


# --- Second Copilot review on #1958 -------------------------------------------------------


def test_a_stale_trust_row_above_another_dialog_has_no_trust_cursor():
    """An old trust row with the cursor, in scrollback above a newer dialog, is not the live
    trust dialog. The AG-UI trust approve must not send Enter to that newer dialog."""
    stale = (
        " Trust this repository?\n ❯ Yes, I trust this repository\n   No, exit\n"
        " enter to confirm · esc to cancel\n"
    )
    plan = (
        " Would you like to proceed?\n ❯ 1. Yes, and use auto mode\n"
        "   2. Yes, manually approve edits\n   3. No, keep planning\n"
        " ctrl-g to edit in Notepad\n"
    )
    assert trust_cursor_on_trust_row(stale) is True
    assert trust_cursor_on_trust_row(stale + plan) is False
    assert trust_dialog_on_screen(stale + plan) is False


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_menu_with_a_look_alike_row_is_not_the_trust_dialog(mock_backend):
    """A choice menu whose row only starts with the trust words is a question for a person."""
    menu = (
        " Pick one:\n ❯ 1. Yes, I trust this repository and run it\n   2. No\n"
        " enter to confirm · esc to cancel\n"
    )
    assert trust_dialog_on_screen(menu) is False
    assert classify_reason("claude_code", menu) != "claude-code:trust_prompt"
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(menu.split("\n")) == TerminalStatus.WAITING_USER_ANSWER


def test_the_exact_rows_without_the_title_are_not_the_trust_dialog():
    rows = " ❯ 1. Yes, I trust this repository\n   2. No\n enter to confirm · esc to cancel\n"
    assert trust_dialog_on_screen(rows) is False


def test_a_row_wrapped_inside_a_word_is_read_as_one_row():
    text = strip_terminal_escapes(_screen())
    split = text.replace("   Yes, I trust this repository", "   Yes, I trust this reposi\n   tory")
    assert trust_dialog_on_screen(split) is True
    moved = split.replace("❯ No, exit", "  No, exit").replace(
        "   Yes, I trust this reposi\n", " ❯ Yes, I trust this reposi\n"
    )
    assert trust_cursor_on_trust_row(moved) is True


def test_a_banner_that_ends_with_the_trust_row_is_not_the_dialog():
    assert trust_dialog_on_screen("Welcome!\nYes, I trust this repository\n") is False
    assert trust_dialog_on_screen("Yes, I trust this repository") is False


def _narrow(text: str, width: int) -> str:
    """``text`` as a pane ``width`` columns wide draws it: each long row split in pieces."""
    rows = []
    for row in text.split("\n"):
        while len(row) > width:
            rows.append(row[:width])
            row = row[width:]
        rows.append(row)
    return "\n".join(rows)


@pytest.mark.asyncio
@patch("cli_agent_orchestrator.backends.registry._backend")
async def test_startup_answers_the_dialog_in_a_30_column_pane(mock_backend):
    """The whole dialog at 30 columns: the repository row and the footer both wrap."""
    narrow = _narrow(strip_terminal_escapes(_screen()), 30)
    assert "reposi" in narrow and "Yes, I trust this repository" not in narrow
    assert not narrow.rstrip().endswith("esc to cancel")  # the footer wrapped too
    assert trust_dialog_on_screen(narrow) is True
    mock_backend.get_history.side_effect = [narrow, READY_SCREEN]

    provider = ClaudeCodeProvider("test123", "test-session", "window-0")
    await provider._handle_startup_prompts(idle_gap=5.0)

    keys = [call.args[2] for call in mock_backend.send_special_key.call_args_list]
    assert keys == ["Down", "Enter"]


def test_the_legacy_navigate_footer_is_a_trust_dialog_footer():
    text = (
        " Do you trust the files in this folder?\n ❯ 1. Yes, I trust this folder\n"
        "   2. No, exit\n ↑/↓ to navigate · enter to select\n"
    )
    assert trust_dialog_on_screen(text) is True
    assert classify_reason("claude_code", text) == "claude-code:trust_prompt"


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_write_preview_with_the_trust_words_still_warns_on_an_unknown_footer(
    mock_backend, caplog
):
    """The trust words in a preview do not silence the unknown-footer warning."""
    import logging

    frame = [
        " Create file",
        " notes.md",
        "Yes, I trust this repository",
        " Do you want to create notes.md?",
        " ❯ 1. Yes",
        "   2. No",
        " some new footer · unknown",
    ]
    provider = _provider(mock_backend)
    with caplog.at_level(logging.WARNING):
        provider.get_status_from_screen(frame)
    assert provider._warned_footers, "the unknown footer was not reported"


# --- Third Copilot review on #1958 ---------------------------------------------------------


def test_rows_after_the_footer_that_are_not_the_dialog_are_rejected():
    """Only one wrapped footer word and one rule can follow the footer. A prompt box drawn
    after a dismissed trust dialog is not the dialog, so no trust Enter goes to it."""
    text = strip_terminal_escapes(_screen()).rstrip("\n")
    moved = text.replace("❯ No, exit", "  No, exit").replace(
        "   Yes, I trust this repository", " ❯ Yes, I trust this repository"
    )
    assert trust_cursor_on_trust_row(moved) is True
    after = moved + "\n────────\n❯ /exit\n────────\n"
    assert trust_dialog_on_screen(after) is False
    assert trust_cursor_on_trust_row(after) is False


@pytest.mark.asyncio
@patch("cli_agent_orchestrator.backends.registry._backend")
async def test_startup_answers_the_2351_folder_dialog_in_a_30_column_pane(mock_backend):
    """The 2.1.351 dialog has a long body. At 30 columns its title wraps far above the rows."""
    fixture = Path(__file__).parent / "fixtures" / "claude_code_2351_workspace_trust_dialog.txt"
    narrow = _narrow(strip_terminal_escapes(fixture.read_text(encoding="utf-8")), 30)
    assert "Accessing workspace:" in narrow
    assert trust_dialog_on_screen(narrow) is True
    mock_backend.get_history.side_effect = [narrow, READY_SCREEN]

    provider = ClaudeCodeProvider("test123", "test-session", "window-0")
    await provider._handle_startup_prompts(idle_gap=5.0)

    keys = [call.args[2] for call in mock_backend.send_special_key.call_args_list]
    assert keys == ["Down", "Enter"]


def test_a_cut_title_wrapped_inside_a_word_is_still_found():
    text = (
        " Do you trust the fi\nles in this folder?\n ❯ 1. Yes, I trust this folder\n   2. No\n"
        " enter to confirm · esc to cancel\n"
    )
    assert trust_dialog_on_screen(text) is True


@pytest.mark.asyncio
@patch("cli_agent_orchestrator.backends.registry._backend")
async def test_startup_answers_the_dialog_in_a_24_column_pane(mock_backend):
    """At 24 columns the footer wraps into "enter to confirm · esc" and "to cancel"."""
    narrow = _narrow(strip_terminal_escapes(_screen()), 24)
    assert "to cancel" in narrow.split("\n")[-1] or "to cancel" in narrow
    assert trust_dialog_on_screen(narrow) is True
    mock_backend.get_history.side_effect = [narrow, READY_SCREEN]

    provider = ClaudeCodeProvider("test123", "test-session", "window-0")
    await provider._handle_startup_prompts(idle_gap=5.0)

    keys = [call.args[2] for call in mock_backend.send_special_key.call_args_list]
    assert keys == ["Down", "Enter"]


def test_the_legacy_footer_wrapped_at_30_columns_is_read():
    """ "Enter to select · ↑/↓ to navigate · Esc to cancel" splits into two rows at 30 columns."""
    text = (
        "Do you trust the files in this folder?\n"
        "❯ 1. Yes, I trust this folder\n"
        "  2. No, don't trust this folder\n"
        "Enter to select · ↑/↓ to navigate · Esc to cancel"
    )
    narrow = _narrow(text, 30)
    assert "ate · Esc to cancel" in narrow
    assert trust_dialog_on_screen(narrow) is True
    assert trust_cursor_on_trust_row(narrow) is True


# --- Fourth Copilot review on #1958 --------------------------------------------------------


def _selected_dialog() -> str:
    text = strip_terminal_escapes(_screen()).rstrip("\n")
    return text.replace("❯ No, exit", "  No, exit").replace(
        "   Yes, I trust this repository", " ❯ Yes, I trust this repository"
    )


def test_a_new_prompt_after_the_footer_is_not_a_wrapped_footer():
    """The footer rows are joined and must make a whole footer. Text of a new prompt after
    the footer is not part of it, so no trust Enter goes to that prompt."""
    after = _selected_dialog() + "\nAllow network access\nYes\n"
    assert trust_dialog_on_screen(after) is False
    assert trust_cursor_on_trust_row(after) is False


def test_the_footer_split_inside_words_at_16_columns_is_read():
    text = (
        "Trust this repository?\n"
        "❯ 1. Yes, I trust this repository\n"
        "  2. No, exit\n"
        "enter to confir\nm · esc to cance\nl\n"
    )
    assert trust_dialog_on_screen(text) is True
    assert trust_cursor_on_trust_row(text) is True


_TITLELESS_MENU = (
    "Pick one:\n"
    "❯ 1. Yes, I trust this repository\n"
    "  2. No, exit\n"
    " enter to confirm · esc to cancel\n"
)


def test_a_menu_with_the_trust_rows_and_no_trust_title_is_not_the_trust_dialog():
    """ "No, exit" alone does not make the trust dialog. Without a trust title the menu is a
    question for the user: the status stays waiting, and startup sends no Enter to it."""
    assert trust_dialog_on_screen(_TITLELESS_MENU) is False
    assert trust_cursor_on_trust_row(_TITLELESS_MENU) is False


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_titleless_menu_reads_as_waiting_on_the_screen_path(mock_backend):
    provider = _provider(mock_backend)
    status = provider.get_status_from_screen(_TITLELESS_MENU.split("\n"))
    assert status == TerminalStatus.WAITING_USER_ANSWER


def test_a_titleless_capture_is_a_trust_card_but_not_a_live_trust_dialog():
    """The raw tail can miss the title, so the card is a trust card. Its approve needs the
    cursor check, which needs the title, so it is deny-only (see the AG-UI tests)."""
    assert classify_reason("claude_code", _TITLELESS_MENU) == "claude-code:trust_prompt"


# --- Fifth Copilot review on #1958 ---------------------------------------------------------


def test_a_titleless_menu_cannot_use_the_title_of_an_older_trust_dialog():
    """The title search stops at the older dialog's rows, so the newer menu has no title."""
    stale = (
        " Trust this repository?\n ❯ Yes, I trust this repository\n   No, exit\n"
        " enter to confirm · esc to cancel\n"
    )
    assert trust_dialog_on_screen(stale) is True
    assert trust_dialog_on_screen(stale + _TITLELESS_MENU) is False
    assert trust_cursor_on_trust_row(stale + _TITLELESS_MENU) is False


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_2351_dialog_at_30_columns_is_not_waiting_on_either_caller(mock_backend):
    """The title wraps far above the bottom window, so all rows are read for the trust dialog."""
    fixture = Path(__file__).parent / "fixtures" / "claude_code_2351_workspace_trust_dialog.txt"
    narrow = _narrow(strip_terminal_escapes(fixture.read_text(encoding="utf-8")), 30)
    assert trust_dialog_on_screen(narrow) is True
    provider = _provider(mock_backend)
    assert provider.get_status(narrow) != TerminalStatus.WAITING_USER_ANSWER
    assert provider.shows_user_answer_dialog(narrow) is False


# --- Sixth Copilot review on #1958: every pane width ---------------------------------------

_FIXTURES = Path(__file__).parent / "fixtures"
_DIALOG_FIXTURES = (
    "claude_code_2354_worktree_trust_dialog.txt",
    "claude_code_2351_workspace_trust_dialog.txt",
    "claude_code_1277_resume_trust_dialog.txt",
)


def _on_trust_row(text: str) -> str:
    """``text`` with the cursor moved from "No, exit" to the trust row."""
    out = []
    for row in text.split("\n"):
        if "❯ No, exit" in row:
            row = row.replace("❯ No, exit", "  No, exit")
        elif row.strip().startswith("Yes, I trust this"):
            row = row.replace("  Yes, I trust", "❯ Yes, I trust", 1)
        out.append(row)
    return "\n".join(out)


@pytest.mark.parametrize("name", _DIALOG_FIXTURES)
@pytest.mark.parametrize("width", range(16, 121))
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_every_trust_fixture_is_the_trust_dialog_at_every_width(mock_backend, name, width):
    """The real dialogs at every pane width from 16 to 120 columns: each is the trust dialog,
    the cursor check reads it, and the status does not ask the user to answer it. This covers
    wrapped titles, wrapped body words ("e" of "guide") and wrapped footers."""
    text = strip_terminal_escapes((_FIXTURES / name).read_text(encoding="utf-8")).rstrip("\n")
    narrow = _narrow(text, width)
    assert trust_dialog_on_screen(narrow) is True
    assert trust_cursor_on_trust_row(narrow) is False  # the cursor starts on "No, exit"
    assert trust_cursor_on_trust_row(_narrow(_on_trust_row(text), width)) is True
    provider = _provider(mock_backend)
    assert provider.get_status(narrow) != TerminalStatus.WAITING_USER_ANSWER
    assert provider.shows_user_answer_dialog(narrow) is False


def test_a_body_row_that_looks_like_an_option_does_not_hide_the_title():
    """A path that wraps its last "No" onto a row of its own is body text, not an option."""
    text = (
        " Trust this folder?\n /" + "a" * 28 + "\nNo\n"
        " ❯ No, exit\n   Yes, I trust this folder\n enter to confirm · esc to cancel\n"
    )
    assert trust_dialog_on_screen(text) is True


@pytest.mark.parametrize("width", [30, 60, 80, 120])
def test_a_title_inside_another_question_is_not_a_trust_title(width):
    text = (
        " Deploy the project described as Trust this repository?\n"
        " ❯ 1. Yes, I trust this repository\n   2. No, exit\n"
        " enter to confirm · esc to cancel\n"
    )
    assert trust_dialog_on_screen(_narrow(text, width)) is False
    assert trust_cursor_on_trust_row(_narrow(text, width)) is False


@pytest.mark.parametrize("width", [24, 30, 60, 80, 120])
def test_an_older_dialog_title_is_not_borrowed_at_any_width(width):
    stale = (
        " Trust this repository?\n ❯ Yes, I trust this repository\n   No, exit\n"
        " enter to confirm · esc to cancel\n"
    )
    assert trust_dialog_on_screen(_narrow(stale + _TITLELESS_MENU, width)) is False


# --- Found by a review of real 2.1.354 recordings ------------------------------------------

# The raw stream after Down on the dialog: Claude Code repaints only the two option rows, after
# the footer it drew before. The "\x1b(B" leaves "(B" on a row of its own.
_AFTER_DOWN = (
    " Trust this folder?\n\n /tmp/x\n\n Files here can run code without asking.\n\n"
    " \x1b[97m❯\x1b[4GNo, exit\n\n\x1b[4GYes, I trust this folder\n\n"
    "\x1b[2Genter to confirm · esc to cancel\n\x1b(B\n\x1b[1C\x1b[4A \x1b[4GNo, exit\n"
    "\x1b[1C\x1b[1B❯\x1b[4GYes, I trust this folder\n\n\x1b[1C\x1b[3A"
)
_AFTER_UP = _AFTER_DOWN + "\x1b[4A❯\x1b[4GNo, exit\n\x1b[1B \x1b[4GYes, I trust this folder\n"


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_dialog_after_an_arrow_key_repaint_is_still_the_trust_dialog(mock_backend):
    plain = plain_screen_text(_AFTER_DOWN)
    assert trust_dialog_on_screen(plain) is True
    assert trust_cursor_on_trust_row(plain) is True
    assert _provider(mock_backend).get_status(_AFTER_DOWN) != TerminalStatus.WAITING_USER_ANSWER
    back = plain_screen_text(_AFTER_UP)
    assert trust_dialog_on_screen(back) is True
    assert trust_cursor_on_trust_row(back) is False  # back on "No, exit"


def test_a_repaint_does_not_let_a_newer_menu_reach_an_older_title():
    """Only the dialog's own option rows and footers right above the live rows are stepped
    past. "Pick one:" between them ends that, so the older title is not reached."""
    stale = (
        " Trust this repository?\n ❯ Yes, I trust this repository\n   No, exit\n"
        " enter to confirm · esc to cancel\n"
    )
    assert trust_dialog_on_screen(stale + _TITLELESS_MENU) is False


def test_the_trust_row_split_over_three_rows_at_16_columns_is_read():
    text = (
        " Trust this\n repository?\n /tmp/r\n Learn more\n ❯ No, exit\n   Yes, I trust\n"
        "   this\n   repository\n enter to\n confirm · esc\n to cancel\n"
    )
    assert trust_dialog_on_screen(text) is True
    assert trust_cursor_on_trust_row(text.replace("❯ No", "  No").replace("  Yes", "❯ Yes")) is True


@pytest.mark.parametrize(
    "text",
    [
        # a permission dialog between the older title and the trust rows
        " Trust this folder?\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n esc to cancel\n"
        " ❯ No, exit\n   Yes, I trust this folder\n esc to cancel\n",
        # an older trust dialog, then a menu with another No label
        " Trust this folder?\n ❯ No, exit\n   Yes, I trust this folder\n"
        " enter to confirm · esc to cancel\n ❯ 1. No, cancel\n   2. Yes, I trust this folder\n"
        " enter to confirm · esc to cancel\n",
        # a bypass dialog between the older title and the trust rows
        " Trust this folder?\n ❯ No, exit\n   Yes, I accept\n enter to confirm · esc to cancel\n"
        " ❯ No, exit\n   Yes, I trust this folder\n enter to confirm · esc to cancel\n",
    ],
)
def test_the_repaint_skip_steps_past_only_this_dialogs_own_rows(text):
    assert trust_dialog_on_screen(text) is False
