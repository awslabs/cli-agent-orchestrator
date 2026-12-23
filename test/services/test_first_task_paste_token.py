"""A new worker's first task must never be pasted again on top of itself.

Claude Code, Kiro and Codex collapse a long paste into a token such as
``[Pasted text #4 +299 lines]``. When the first Enter is swallowed, the box
holds that token, the message text is not on screen, and the first-task
confirm loop used to read that as "paste dropped" and paste the whole task
again. The next Enter then submitted both copies.

The fixture screens are real captures with made-up text
(``test/providers/fixtures/COMPOSER_FIXTURES.md``); the short panes below are made up.
"""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.providers.base import ComposerPasteToken
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.providers.codex import CodexProvider, _composer_between_rules
from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider
from cli_agent_orchestrator.services import terminal_service as ts

FIXTURES = Path(__file__).resolve().parents[1] / "providers" / "fixtures"

# 300 numbered lines, under 30,000 characters: what each captured token covers.
TASK = "\n".join(f"L{n:03d} check the sample garden plan, bed {n}" for n in range(1, 301))


def screen(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def reader(cls):
    return cls.__new__(cls)


def run_first_task(provider, fixture: str, message: str = TASK, *, earlier=None):
    """Run the first-task confirm loop against one fixed screen; return what was sent."""
    sent: list = []
    box = screen(fixture)

    async def never_started(*args, **kwargs):
        return False

    async def observe(*args, **kwargs):
        # (not started, refused evidence earned while the send was prepared)
        return False, earlier is not None

    def fake_dispatch(terminal_id, text, **kwargs):
        sent.append(("paste", kwargs.get("redelivery")))
        return 1

    with (
        patch.object(
            ts,
            "_capture_current_composer_region",
            side_effect=lambda tid: provider.extract_current_composer(box),
        ),
        patch.object(ts, "_wait_for_post_dispatch_start", side_effect=never_started),
        patch.object(ts, "_observe_post_dispatch_start", side_effect=observe),
        patch.object(ts.status_monitor, "output_generation", return_value=0),
        patch.object(ts, "_dialog_blocks_orchestrated_input", return_value=False),
        patch.object(ts, "_pane_shows_dialog_native_status_missed", return_value=False),
        patch.object(ts, "dispatch_input", side_effect=fake_dispatch),
        patch.object(ts, "send_special_key", side_effect=lambda tid, key: sent.append(key)),
    ):
        started = asyncio.run(
            ts._confirm_worker_started_or_resubmit(
                "t1",
                message,
                None,
                "caller",
                OrchestrationType.ASSIGN,
                provider=provider,
                dispatch_generation=5 if earlier is not None else 0,
                earlier_dispatch_generation=earlier,
            )
        )
    return started, sent


# ------------------------------------------------------------------ readers


@pytest.mark.parametrize(
    "cls, fixture, size",
    [
        (ClaudeCodeProvider, "claude_code_composer_paste_token.txt", 299),
        (KiroCliProvider, "kiro_cli_tui_composer_paste_token.txt", 300),
        (CodexProvider, "codex_composer_paste_token.txt", 30000),
    ],
)
def test_a_readers_own_paste_token_reads_as_a_paste_not_as_text(cls, fixture, size):
    composer = reader(cls).extract_current_composer(screen(fixture))
    assert isinstance(composer, ComposerPasteToken)
    assert composer.size == size


def test_two_kiro_tokens_are_not_one_paste():
    composer = reader(KiroCliProvider).extract_current_composer(
        screen("kiro_cli_tui_composer_two_paste_tokens.txt")
    )
    assert composer and not isinstance(composer, ComposerPasteToken)


def test_codex_0177_shows_its_draft_and_its_empty_box():
    codex = reader(CodexProvider)
    draft = codex.extract_current_composer(screen("codex_composer_draft.txt"))
    assert draft.startswith("L01 quiet river") and draft.endswith("last word: marblefinch")
    assert codex.extract_current_composer(screen("codex_composer_empty.txt")) == ""


@pytest.mark.parametrize(
    "cls, fixture, token",
    [
        (ClaudeCodeProvider, "claude_code_composer_paste_token.txt", "[Pasted text #4 +299 lines]"),
        (KiroCliProvider, "kiro_cli_tui_composer_paste_token.txt", "300 lines ▸"),
    ],
)
def test_a_token_with_typed_text_below_it_is_not_one_paste(cls, fixture, token):
    rows = screen(fixture).splitlines()
    at = next(index for index, row in enumerate(rows) if token in row)
    pane = "\n".join(rows[: at + 1] + ["  and a typed line"] + rows[at + 1 :])
    composer = reader(cls).extract_current_composer(pane)
    assert composer.endswith("and a typed line")
    assert not isinstance(composer, ComposerPasteToken)


def test_codex_0177_token_reads_as_a_token_on_a_full_pane_too():
    # A full pane puts the box in the rows the older footer scan reads, and a
    # real status row shows a path, which that scan takes for its footer.
    pane = screen("codex_composer_paste_token.txt").rstrip()
    pane = pane.replace("<test-folder>", "~/garden-plan ")
    assert isinstance(reader(CodexProvider).extract_current_composer(pane), ComposerPasteToken)


RULE = "─" * 40


@pytest.mark.parametrize(
    "pane, expected",
    [
        # Only the lower rule: not the 0.177 box.
        (f"› a draft\n{RULE}\n  model · /work\n", None),
        # More than the status and hint rows below the lower rule.
        (f"{RULE}\n› a draft\n{RULE}\n  model · /work\n  one\n  two\n", None),
        # No prompt row between the rules.
        (f"{RULE}\nplain text\n{RULE}\n  model · /work\n", None),
        (f"{RULE}\n{RULE}\n  model · /work\n", None),
        # The placeholder without the shortcuts hint is still an empty box.
        (f"{RULE}\n› Ask Codex to do anything\n{RULE}\n  model · /work\n", ""),
    ],
)
def test_codex_0177_box_reader_reads_only_its_own_box(pane, expected):
    assert _composer_between_rules(pane.splitlines()) == expected


@pytest.mark.parametrize(
    "unit, size, covered, not_covered",
    [("newlines", 299, 300, 301), ("lines", 300, 300, 301), ("chars", 30, 30, 31)],
)
def test_a_token_covers_a_task_no_longer_than_it(unit, size, covered, not_covered):
    def task(n):
        return "\n".join(["x"] * n) if unit != "chars" else "x" * n

    token = ComposerPasteToken("token", size, unit)
    assert token.covers(task(covered))
    assert not token.covers(task(not_covered))


# ------------------------------------------------------------------ first task


@pytest.mark.parametrize(
    "cls, fixture",
    [
        (KiroCliProvider, "kiro_cli_tui_composer_paste_token.txt"),
        (ClaudeCodeProvider, "claude_code_composer_paste_token.txt"),
        (CodexProvider, "codex_composer_paste_token.txt"),
    ],
)
def test_a_token_after_a_swallowed_enter_gets_one_enter_and_no_second_paste(cls, fixture):
    started, sent = run_first_task(reader(cls), fixture)
    assert sent == ["Enter"]
    # Still not started: the caller is told (task_not_started), never silent.
    assert started is False


def test_two_tokens_get_nothing():
    _, sent = run_first_task(reader(KiroCliProvider), "kiro_cli_tui_composer_two_paste_tokens.txt")
    assert sent == []


def test_a_token_smaller_than_the_task_gets_nothing():
    longer = TASK + "\nL301 one line more than the token holds"
    _, sent = run_first_task(
        reader(ClaudeCodeProvider), "claude_code_composer_paste_token.txt", longer
    )
    assert sent == []


def test_other_text_in_the_box_is_never_pasted_over():
    _, sent = run_first_task(reader(CodexProvider), "codex_composer_draft.txt")
    assert sent == []


def test_an_empty_box_still_gets_the_dropped_paste_again():
    _, sent = run_first_task(reader(CodexProvider), "codex_composer_empty.txt")
    assert sent and all(item == ("paste", True) for item in sent)


def test_a_token_is_not_counted_as_started_on_earlier_evidence():
    started, sent = run_first_task(
        reader(KiroCliProvider), "kiro_cli_tui_composer_paste_token.txt", earlier=1
    )
    assert started is False
    assert sent == ["Enter"]


# ------------------------------------------------------------------ other paths


@pytest.mark.parametrize("inbox", [True, False])
def test_inbox_and_step_recovery_send_nothing_for_a_token(inbox):
    provider = reader(KiroCliProvider)
    box = screen("kiro_cli_tui_composer_paste_token.txt")
    sent: list = []
    with (
        patch.object(ts.provider_manager, "get_provider", return_value=provider),
        patch.object(
            ts,
            "_capture_current_composer_region",
            side_effect=lambda tid: provider.extract_current_composer(box),
        ),
        patch.object(ts, "_dialog_blocks_orchestrated_input", return_value=False),
        patch.object(ts, "_pane_shows_dialog_native_status_missed", return_value=False),
        patch.object(ts, "dispatch_input", side_effect=lambda *a, **k: sent.append("paste")),
        patch.object(ts, "send_special_key", side_effect=lambda tid, key: sent.append(key)),
    ):
        ts.redeliver_dropped_message_with_boundary(
            "t1",
            TASK,
            1,
            full_resend_requires_probe=True,
            full_resend_requires_composer_evidence=inbox,
        )
    assert sent == []
