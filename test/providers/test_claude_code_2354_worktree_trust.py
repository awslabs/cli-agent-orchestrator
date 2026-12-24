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
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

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
