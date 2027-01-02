"""A new worker's first task must never be pasted again on top of itself.

Claude Code, Kiro, Codex and Kimi Code collapse a long paste into a token such as
``[Pasted text #4 +299 lines]``. When the first Enter is swallowed, the box
holds that token, the message text is not on screen, and the first-task
confirm loop used to read that as "paste dropped" and paste the whole task
again. The next Enter then submitted both copies.

The fixture screens are real captures with made-up text
(``test/providers/fixtures/COMPOSER_FIXTURES.md``); the short panes below are made up.
"""

import asyncio
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import ComposerPasteToken
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.providers.codex import CodexProvider, _composer_between_rules
from cli_agent_orchestrator.providers.kimi_cli import KimiCliProvider
from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider
from cli_agent_orchestrator.providers.opencode_cli import OpenCodeCliProvider
from cli_agent_orchestrator.services import terminal_service as ts

FIXTURES = Path(__file__).resolve().parents[1] / "providers" / "fixtures"

# 300 numbered lines, under 30,000 characters: what each captured token covers.
TASK = "\n".join(f"L{n:03d} check the sample garden plan, bed {n}" for n in range(1, 301))


def screen(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def reader(cls):
    return cls.__new__(cls)


def run_first_task(
    provider,
    fixture: str,
    message: str = TASK,
    *,
    earlier=None,
    after_enter=None,
    then=None,
    sequence=None,
    dialog=False,
):
    """Run the first-task confirm loop against one screen; return what was sent.

    ``after_enter``: the screen once an Enter was sent (the paste was submitted).
    ``then``: the screen from the second box read on.
    ``sequence``: one pane per box read, the last one repeated (overrides the rest).
    ``dialog``: the dialog guard says a dialog is open.
    """
    sent: list = []
    reads: list = []
    box = screen(fixture)
    after_enter = screen(after_enter) if after_enter is not None else None
    then = screen(then) if then is not None else None

    def capture(terminal_id):
        reads.append(terminal_id)
        if sequence is not None:
            return provider.extract_current_composer(sequence[min(len(reads), len(sequence)) - 1])
        shown = box
        if then is not None and len(reads) > 1:
            shown = then
        if after_enter is not None and "Enter" in sent:
            shown = after_enter
        return provider.extract_current_composer(shown)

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
            side_effect=capture,
        ),
        patch.object(ts, "_wait_for_post_dispatch_start", side_effect=never_started),
        # Kimi is asked directly for proof of a start instead: there is none.
        patch.object(ts, "_worker_is_started_direct", return_value=False),
        patch.object(ts, "_DEFERRED_SUBMIT_CONFIRM_TIMEOUT", 0.0),
        patch.object(ts, "_observe_post_dispatch_start", side_effect=observe),
        patch.object(ts.status_monitor, "output_generation", return_value=0),
        patch.object(ts, "_dialog_blocks_orchestrated_input", return_value=dialog),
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


KIRO_TOKEN_ROW = "›  300 lines ▸   Press Tab to expand"


def kiro_box(first_row: str) -> str:
    """The real Kiro screen with text in its box, holding *first_row* instead."""
    pane = screen("kiro_cli_tui_composer_paste_token.txt")
    assert pane.count(KIRO_TOKEN_ROW) == 1
    return pane.replace(KIRO_TOKEN_ROW, "›  " + first_row)


@pytest.mark.parametrize("draft", ["why does it say Kiro is working", "Thinking... about this"])
def test_a_kiro_draft_with_kiros_own_words_is_not_an_empty_box(draft):
    assert reader(KiroCliProvider).extract_current_composer(kiro_box(draft)) == draft


@pytest.mark.parametrize(
    "fixture", ["kiro_cli_tui_2_35_1_v3_idle.txt", "kiro_cli_tui_2_35_1_v3_busy_4.txt"]
)
def test_a_real_empty_kiro_box_still_reads_empty(fixture):
    # The idle placeholder, and the working row, both start the prompt row.
    assert reader(KiroCliProvider).extract_current_composer(screen(fixture)) == ""


RULE = "─" * 40
OLD_TURN_PANE = (
    f"{RULE}\n› Please water the garden beds\n• Done, all watered.\n{RULE}\n"
    "› my unsent draft\n  gpt-5 high · ~/work\n"
)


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
        # The box is read between the LAST two rules, whatever rules are above.
        (f"{RULE}\n• an old reply\n{RULE}\n› my draft\n{RULE}\n  model · /work\n", "my draft"),
        # An old turn between two rules, with a prompt below them: not this box.
        (OLD_TURN_PANE, None),
        # A reply row at the margin between the rules is not a continuation.
        (f"{RULE}\n› a draft\n• a reply\n{RULE}\n  model · /work\n", None),
        # Nothing but status rows below the box; and at least the status row.
        (f"{RULE}\n› a draft\n{RULE}\n", None),
        (f"{RULE}\n› a draft\n{RULE}\n  plain words\n", None),
    ],
)
def test_codex_0177_box_reader_reads_only_its_own_box(pane, expected):
    assert _composer_between_rules(pane.splitlines()) == expected


def test_an_old_codex_turn_between_two_rules_is_not_taken_for_the_box():
    # The footer scan, as before this change, reads the prompt row below.
    composer = reader(CodexProvider).extract_current_composer(OLD_TURN_PANE)
    assert "my unsent draft" in composer and "garden" not in composer
    _, sent = recover(
        reader(CodexProvider), OLD_TURN_PANE, "Please water the garden beds", inbox=True
    )
    assert sent == []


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


# What the OpenCode 1.x captures hold: three pasted lines, and one long line.
OPENCODE_TASKS = {
    "opencode_v1_composer_multiline.txt": (
        "Run the migration once.\nThen report the row counts.\nDo not retry on failure."
    ),
    "opencode_v1_composer_wrapped.txt": "MSG2: write tests for module B " * 8,
}


@pytest.mark.parametrize("fixture", OPENCODE_TASKS)
def test_an_opencode_1x_token_gets_one_enter_and_no_second_paste(fixture):
    provider = OpenCodeCliProvider("t1", "s", "w")
    started, sent = run_first_task(provider, fixture, OPENCODE_TASKS[fixture])
    assert (started, sent) == (False, ["Enter"])


@pytest.mark.parametrize("fixture", OPENCODE_TASKS)
def test_a_workflow_step_never_pastes_onto_an_opencode_1x_token(fixture):
    provider = OpenCodeCliProvider("t1", "s", "w")
    _, sent = recover(provider, screen(fixture), OPENCODE_TASKS[fixture], inbox=False)
    assert sent == []


def test_an_opencode_1x_token_smaller_than_the_task_gets_nothing():
    fixture = "opencode_v1_composer_multiline.txt"
    longer = OPENCODE_TASKS[fixture] + "\nOne line more than the token holds."
    _, sent = run_first_task(OpenCodeCliProvider("t1", "s", "w"), fixture, longer)
    assert sent == []


def test_two_tokens_get_nothing():
    _, sent = run_first_task(reader(KiroCliProvider), "kiro_cli_tui_composer_two_paste_tokens.txt")
    assert sent == []


def test_a_token_smaller_than_the_task_gets_nothing():
    longer = TASK + "\nL301 one line more than the token holds"
    _, sent = run_first_task(
        reader(ClaudeCodeProvider), "claude_code_composer_paste_token.txt", longer
    )
    assert sent == []


@pytest.mark.parametrize("message", [TASK, "go"])
def test_other_text_in_the_box_is_never_pasted_over(message):
    # A task too short to probe for still has its box read.
    _, sent = run_first_task(reader(CodexProvider), "codex_composer_draft.txt", message)
    assert sent == []


@pytest.mark.parametrize("message", [TASK, "go"])
def test_an_empty_box_still_gets_the_dropped_paste_again(message):
    # A task too short to probe for still has its box read.
    _, sent = run_first_task(reader(CodexProvider), "codex_composer_empty.txt", message)
    assert sent == [("paste", True)] * ts._DEFERRED_SUBMIT_MAX_RESUBMITS


def test_a_box_that_cannot_be_read_keeps_todays_re_send():
    # A known limit: the box may hold the first paste, but stopping here would
    # lose recoveries that work today.
    _, sent = run_first_task(reader(CodexProvider), "codex_composer_unreadable.txt")
    assert sent == [("paste", True)] * ts._DEFERRED_SUBMIT_MAX_RESUBMITS


def test_a_box_that_held_the_paste_and_then_reads_empty_is_not_pasted_again():
    # The Enter may have submitted it with no start seen yet: pasting again could run it twice.
    _, sent = run_first_task(
        reader(CodexProvider),
        "codex_composer_paste_token.txt",
        after_enter="codex_composer_empty.txt",
    )
    # Whether this counts as started is #1524's question (an empty box after the
    # Enter); here it only must not be pasted again.
    assert sent == ["Enter"]


def test_a_paste_seen_on_earlier_evidence_is_not_pasted_again_once_the_box_empties():
    _, sent = run_first_task(
        reader(CodexProvider),
        "codex_composer_paste_token.txt",
        earlier=1,
        then="codex_composer_empty.txt",
    )
    assert sent == []


def test_cao_text_quoting_kiros_words_is_its_own_paste_not_an_empty_box(tmp_path):
    # A short first task, shown in full; its first row quotes Kiro's screen.
    task = 'Kiro said "Kiro is working · 3s" for an hour.\nFind out why.'
    rows = task.split("\n")
    pane = kiro_box(rows[0]).replace("›  " + rows[0], "›  " + rows[0] + "\n   " + rows[1])
    (tmp_path / "box.txt").write_text(pane, encoding="utf-8")
    with patch.object(ts, "_capture_current_composer_region") as capture:
        capture.side_effect = lambda tid: reader(KiroCliProvider).extract_current_composer(pane)
        assert ts._message_in_composer("t1", task) is True
    _, sent = run_first_task(reader(KiroCliProvider), str(tmp_path / "box.txt"), task)
    assert sent and set(sent) == {"Enter"}


def test_a_refused_re_send_is_logged_once(caplog):
    with caplog.at_level("WARNING", logger=ts.__name__):
        run_first_task(reader(KiroCliProvider), "kiro_cli_tui_composer_two_paste_tokens.txt")
    assert sum("not pasting the message again" in r.getMessage() for r in caplog.records) == 1


def test_a_token_is_not_counted_as_started_on_earlier_evidence():
    started, sent = run_first_task(
        reader(KiroCliProvider), "kiro_cli_tui_composer_paste_token.txt", earlier=1
    )
    assert started is False
    assert sent == ["Enter"]


# Kimi's captured token stands for 29 lines, so its task is the first 29.
KIMI_TOKEN = "kimi_code_composer_collapsed.txt"
KIMI_TASK = "\n".join(TASK.split("\n")[:29])


def kimi():
    return KimiCliProvider("t1", "s", "w", "developer")


@pytest.mark.parametrize(
    "message, expected",
    [(KIMI_TASK, ["Enter"]), (KIMI_TASK + "\none line more", [])],
    ids=["covered", "larger-than-the-token"],
)
def test_a_kimi_token_is_never_pasted_over(message, expected):
    started, sent = run_first_task(kimi(), KIMI_TOKEN, message)
    assert sent == expected
    assert started is False


def test_a_kimi_task_that_leaves_the_box_after_the_enter_counts_as_started():
    empty = "kimi_code_composer_transcript_only.txt"
    started, sent = run_first_task(kimi(), KIMI_TOKEN, KIMI_TASK, after_enter=empty)
    assert (started, sent) == (True, ["Enter"])


def test_a_kimi_token_with_typed_text_gets_nothing(tmp_path):
    pane = screen(KIMI_TOKEN).replace("[paste #1 +29 lines]   ", "[paste #1 +29 lines] hi")
    assert "lines] hi" in pane
    (tmp_path / "box.txt").write_text(pane, encoding="utf-8")
    _, sent = run_first_task(kimi(), str(tmp_path / "box.txt"), KIMI_TASK)
    assert sent == []


# ------------------------------------------------------------------ other paths


def recover(provider, pane, message, *, inbox, dialog=False):
    """One inbox (or step) recovery attempt against one pane; return what was sent."""
    sent: list = []
    with (
        patch.object(ts.provider_manager, "get_provider", return_value=provider),
        patch.object(ts, "_worker_is_started_direct", return_value=False),
        patch.object(
            ts,
            "_capture_current_composer_region",
            side_effect=lambda tid: provider.extract_current_composer(pane),
        ),
        patch.object(ts, "_dialog_blocks_orchestrated_input", return_value=dialog),
        patch.object(ts, "_pane_shows_dialog_native_status_missed", return_value=False),
        patch.object(ts, "dispatch_input", side_effect=lambda *a, **k: sent.append("paste")),
        patch.object(ts, "send_special_key", side_effect=lambda tid, key: sent.append(key)),
    ):
        started, _ = ts.redeliver_dropped_message_with_boundary(
            "t1",
            message,
            1,
            full_resend_requires_probe=True,
            full_resend_requires_composer_evidence=inbox,
        )
    return started, sent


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


@pytest.mark.parametrize("inbox", [True, False])
def test_inbox_and_step_recovery_send_nothing_for_a_kimi_token(inbox):
    # Kimi has a direct probe, so the step path could paste the prompt again.
    _, sent = recover(kimi(), screen(KIMI_TOKEN), KIMI_TASK, inbox=inbox)
    assert sent == []


# ------------------------------------------------------------------ the operator is told


@contextmanager
def deferred_first_task(composer, *, cao_deletes=None):
    """A worker whose first task never starts and whose input box reads *composer*.

    Yields the provider, the backend, the status monitor and the report the caller gets.
    """
    provider = MagicMock()
    provider.initialize = AsyncMock(return_value=True)
    provider.shell_baseline = "bash"
    provider.runtime_variant = None
    provider.paste_enter_count = 1
    provider.paste_submit_delay = 0.0
    provider.blocks_orchestrated_input_while_waiting_user_answer = False
    provider.requires_execution_evidence = False
    provider.supports_direct_status_probe = False
    provider.execution_evidence_ambiguous = False
    provider.extract_current_composer.return_value = composer
    metadata = {
        "tmux_session": "s",
        "tmux_window": "w",
        "provider": "kiro_cli",
        "caller_id": "supervisor1",
    }
    surface = AsyncMock()
    with (
        patch.object(ts, "MemoryService") as memory_service,
        patch.object(ts, "status_monitor") as status_monitor,
        patch.object(ts, "provider_manager") as provider_manager,
        patch("cli_agent_orchestrator.backends.registry._backend") as backend,
        patch.object(ts, "get_terminal_metadata", return_value=metadata),
        patch.object(ts, "update_terminal_shell_command"),
        patch.object(ts, "update_last_active"),
        patch.object(ts, "_clear_deferred_init_external_owner", AsyncMock()),
        patch.object(ts, "_persist_initial_delivery", MagicMock()),
        patch.object(ts, "_notify_caller_of_deferred_failure", MagicMock()),
        patch.object(ts, "_surface_deferred_init_failure", surface),
        patch.object(ts, "_wait_for_post_dispatch_start", AsyncMock(return_value=False)),
        patch.object(ts, "_deferred_failure_delete_worker", return_value=cao_deletes),
    ):
        memory_service.return_value.get_curated_memory_context.return_value = ""
        status_monitor.get_status.return_value = TerminalStatus.IDLE
        provider_manager.get_provider.return_value = provider
        backend.supports_event_inbox.return_value = False
        backend.get_history.return_value = ""
        backend.get_pane_current_command.return_value = "kiro-cli"
        yield SimpleNamespace(
            provider=provider, backend=backend, status_monitor=status_monitor, surface=surface
        )


@pytest.mark.parametrize(
    "box_held_it,delete_on_failure,cao_deletes,kept",
    [
        (True, False, None, True),
        (True, None, True, False),  # CAO owns teardown: no box is left to clear
        (True, None, False, True),  # an external owner keeps the worker
        (False, False, None, False),
    ],
    ids=["held-kept", "held-torn-down", "held-kept-by-owner", "empty-kept"],
)
@pytest.mark.asyncio
async def test_task_not_started_says_when_its_box_still_held_something(
    box_held_it, delete_on_failure, cao_deletes, kept
):
    composer = ComposerPasteToken("300 lines ▸", 300, "lines") if box_held_it else ""
    with deferred_first_task(composer, cao_deletes=cao_deletes) as worker:
        await ts._schedule_deferred_init(
            worker.provider, "t1", TASK, None, None, delete_on_failure=delete_on_failure
        )

    kwargs = worker.surface.await_args.kwargs
    assert kwargs["kind"] == "task_not_started"
    assert ("which CAO did not paste over" in kwargs["message"]) is box_held_it
    assert ("Check and clear that box" in kwargs["message"]) is kept


@pytest.mark.parametrize("gone", ["status-error", "back-at-the-shell"])
@pytest.mark.parametrize(
    "composer",
    # A token too small for the task gets no Enter, so the refused re-send is the first step.
    [ComposerPasteToken("9 lines ▸", 9, "lines"), "someone else's draft"],
    ids=["token", "text"],
)
@pytest.mark.asyncio
async def test_a_refused_re_send_still_reports_a_provider_that_exited(composer, gone):
    # The task was typed at least once, then the provider went away. "Re-assign the task"
    # (task_not_started) would be wrong advice: nobody knows what the task did.
    with deferred_first_task(composer) as worker:
        typed = worker.backend.send_keys
        if gone == "status-error":
            worker.status_monitor.get_status.side_effect = lambda *a, **k: (
                TerminalStatus.ERROR if typed.called else TerminalStatus.IDLE
            )
        else:
            worker.backend.get_pane_current_command.side_effect = lambda *a, **k: (
                "bash" if typed.called else "kiro-cli"
            )
        await ts._schedule_deferred_init(worker.provider, "t1", TASK, None, None)

    typed.assert_called_once()
    worker.backend.send_special_key.assert_not_called()
    worker.surface.assert_awaited_once()
    kwargs = worker.surface.await_args.kwargs
    assert kwargs["kind"] == "provider_exited_after_dispatch"
    assert kwargs["exception_type"] == "ProviderExitedInputBlockedError"
    assert "at least once" in kwargs["message"]
    assert "Its delivery and effect are not confirmed" in kwargs["message"]
    assert "Re-assign the task" not in kwargs["message"]


@pytest.mark.asyncio
async def test_a_refused_bare_enter_reports_a_provider_that_exited():
    # The CLI exited after the paste, but its last frame still shows the task in the box (#2166).
    with deferred_first_task(TASK) as worker:
        typed = worker.backend.send_keys
        worker.backend.get_pane_current_command.side_effect = lambda *a, **k: (
            "bash" if typed.called else "kiro-cli"
        )
        await ts._schedule_deferred_init(worker.provider, "t1", TASK, None, None)

    typed.assert_called_once()
    worker.backend.send_special_key.assert_not_called()
    worker.surface.assert_awaited_once()
    assert worker.surface.await_args.kwargs["kind"] == "provider_exited_after_dispatch"


@pytest.mark.asyncio
async def test_a_live_worker_that_reads_error_still_gets_the_bare_enter():
    # Pins existing behavior: a swallowed Enter can read ERROR. The Enter starts the
    # task, so the worker must be kept and no failure reported.
    with deferred_first_task(TASK) as worker:
        typed, enter = worker.backend.send_keys, worker.backend.send_special_key
        worker.status_monitor.get_status.side_effect = lambda *a, **k: (
            TerminalStatus.PROCESSING
            if enter.called
            else TerminalStatus.ERROR if typed.called else TerminalStatus.IDLE
        )
        ts._wait_for_post_dispatch_start.side_effect = lambda *a, **k: enter.called
        await ts._schedule_deferred_init(worker.provider, "t1", TASK, None, None)

    typed.assert_called_once()
    enter.assert_called_once_with("s", "w", "Enter")
    worker.surface.assert_not_awaited()


def test_a_step_recovery_with_a_probe_pastes_nothing_onto_other_text():
    # A provider with both a reader and a probe (Kimi has both) must not paste over text.
    provider = reader(CodexProvider)
    provider.supports_direct_status_probe = True
    box = screen("codex_composer_draft.txt")
    sent: list = []
    with (
        patch.object(ts, "_worker_is_started_direct", return_value=False),
        patch.object(
            ts,
            "_capture_current_composer_region",
            side_effect=lambda tid: provider.extract_current_composer(box),
        ),
        patch.object(ts, "dispatch_input", side_effect=lambda *a, **k: sent.append("paste")),
        patch.object(ts, "send_special_key", side_effect=lambda tid, key: sent.append(key)),
    ):
        ts.redeliver_dropped_message("t1", TASK, 1, provider, full_resend_requires_probe=True)
    assert sent == []


# -------------------------------------- new keystrokes on the inbox and step paths


def test_inbox_recovery_now_submits_a_codex_0177_message_still_in_its_box():
    # Before: the 0.177 box read as None, so nothing was sent. Now it is read.
    pane = screen("codex_composer_draft.txt")
    message = reader(CodexProvider).extract_current_composer(pane)
    assert message.startswith("L01 quiet river")
    _, sent = recover(reader(CodexProvider), pane, message, inbox=True)
    assert sent == ["Enter"]


def test_step_recovery_now_submits_a_kiro_message_that_quotes_kiros_words():
    # Before: the row read as Kiro's empty box, so nothing was sent.
    message = 'Kiro said "Kiro is working · 3s" for an hour.'
    _, sent = recover(reader(KiroCliProvider), kiro_box(message), message, inbox=False)
    assert sent == ["Enter"]


# ------------------------------------------------------------------ planted faults


def test_a_task_seen_in_its_box_is_not_pasted_again_once_the_box_empties():
    # Attempt 1: the task is in the box, the Enter goes; the box then reads as
    # nothing, then empty. The Enter may have submitted it: no second paste.
    draft = screen("codex_composer_draft.txt")
    message = reader(CodexProvider).extract_current_composer(draft)
    _, sent = run_first_task(
        reader(CodexProvider),
        "codex_composer_draft.txt",
        message,
        sequence=[
            draft,
            screen("codex_composer_unreadable.txt"),
            screen("codex_composer_empty.txt"),
        ],
    )
    assert sent == ["Enter"]


def test_the_token_enter_is_never_sent_into_an_open_dialog():
    _, sent = run_first_task(
        reader(ClaudeCodeProvider), "claude_code_composer_paste_token.txt", dialog=True
    )
    assert sent == []


def test_a_claude_token_with_text_after_it_is_not_one_paste(tmp_path):
    pane = screen("claude_code_composer_paste_token.txt")
    assert pane.count("[Pasted text #4 +299 lines]") == 1
    pane = pane.replace("[Pasted text #4 +299 lines]", "[Pasted text #4 +299 lines] hi")
    composer = reader(ClaudeCodeProvider).extract_current_composer(pane)
    assert not isinstance(composer, ComposerPasteToken)
    (tmp_path / "box.txt").write_text(pane, encoding="utf-8")
    _, sent = run_first_task(reader(ClaudeCodeProvider), str(tmp_path / "box.txt"))
    assert sent == []
