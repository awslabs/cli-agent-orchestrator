"""A queued message that is typed late says when it was sent (issue #1904).

A real database holds the messages, and the real ``deliver_pending``,
``dispatch_input`` and recovery run. Only the clock, the pane, the status
monitor and the plugin dispatch are replaced.
"""

import re
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.backends.base import InputNotSentError
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.constants import INBOX_LATE_MESSAGE_SECONDS, WORKFLOW_STEP_TIMEOUT
from cli_agent_orchestrator.models.inbox import InboxMessage, MessageStatus
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import ComposerPasteToken
from cli_agent_orchestrator.providers.manager import ProviderManager
from cli_agent_orchestrator.services import inbox_service as inbox_module
from cli_agent_orchestrator.services import terminal_service as ts
from cli_agent_orchestrator.services.inbox_service import InboxService, _age_text, _text_to_type
from cli_agent_orchestrator.services.status_monitor import StatusObservation
from cli_agent_orchestrator.utils.orchestration import (
    MESSAGE_SUFFIX_TEMPLATE,
    append_sender_suffix,
)

FIXTURES = Path(__file__).resolve().parents[1] / "providers" / "fixtures"
SENT = datetime(2026, 3, 4, 5, 6, 40, tzinfo=timezone.utc)
LATE_NOTE = "[Late message: sent 2026-03-04 05:06 UTC, 3 h 12 min ago]"
LATE = timedelta(hours=3, minutes=12, seconds=59)
TEXT = "MSG1: refactor module A so the retry policy lives in one place"


def _message(text=TEXT, created_at=SENT):
    return InboxMessage(
        id=1,
        sender_id="sender-1",
        receiver_id="term-1",
        message=text,
        status=MessageStatus.PENDING,
        created_at=created_at,
    )


class TestTheText:
    def test_the_threshold_is_one_default_step(self):
        assert INBOX_LATE_MESSAGE_SECONDS == WORKFLOW_STEP_TIMEOUT == 600

    @pytest.mark.parametrize("age", [-3600, 0, 30, 599, 599.999])
    def test_under_the_threshold_the_text_is_the_stored_one(self, age):
        assert _text_to_type(_message(), SENT + timedelta(seconds=age)) == TEXT

    @pytest.mark.parametrize("age", [600, 600.001, 659])
    def test_from_the_threshold_on_the_note_is_in_front(self, age):
        assert _text_to_type(_message(), SENT + timedelta(seconds=age)) == (
            f"[Late message: sent 2026-03-04 05:06 UTC, 10 min ago] {TEXT}"
        )

    @pytest.mark.parametrize(
        "age, expected",
        [
            (dict(minutes=59, seconds=59), "59 min"),
            (dict(hours=1), "1 h 0 min"),
            (dict(hours=23, minutes=59, seconds=59), "23 h 59 min"),
            (dict(days=1), "1 d 0 h"),
            (dict(days=12, hours=5, minutes=59), "12 d 5 h"),
        ],
    )
    def test_age_is_rounded_down_in_two_units(self, age, expected):
        assert _age_text(timedelta(**age).total_seconds()) == expected

    def test_another_time_zone_is_shown_as_utc(self):
        sent = SENT.astimezone(timezone(timedelta(hours=-7)))
        assert _text_to_type(_message(created_at=sent), SENT + LATE) == f"{LATE_NOTE} {TEXT}"

    @pytest.mark.parametrize(
        "text", ["/compact", "  /compact keep the plan", "!git status", '@agent-sop:review q="x"']
    )
    def test_a_message_that_starts_like_a_command_is_typed_as_stored(self, text):
        assert _text_to_type(_message(text), SENT + LATE) == text


class _Pane:
    """A pane that can swallow Enters and draw the draft that it still holds."""

    def __init__(self):
        self.pastes, self.submitted, self.composer = [], [], ""
        self.swallow = 0
        self.fail_before_typing = 0
        self.draw = lambda composer: ""

    def send_keys(self, session, window, text, **_kwargs):
        if self.fail_before_typing:
            self.fail_before_typing -= 1
            raise InputNotSentError("the pane was busy")
        self.pastes.append(text)
        self.composer += text
        self.press_enter()

    def press_enter(self):
        if self.swallow:
            self.swallow -= 1
            return
        self.submitted.append(self.composer)
        self.composer = ""

    def get_history(self, *_args, **_kwargs):
        return self.draw(self.composer)

    def get_pane_current_command(self, *_args):
        return "agent"

    def supports_event_inbox(self):
        return False

    def has_recent_client_input(self, *_args):
        return False


@pytest.fixture
def rig(isolated_memory_db):
    """One receiver, ``term-1``. ``rig.now`` is the clock; ``rig.provider`` can be replaced."""
    pane = _Pane()
    provider = MagicMock(
        supports_direct_status_probe=False,
        requires_whole_draft_for_inbox=False,
        execution_evidence_ambiguous=False,
        assume_processing_on_dispatch=False,
        blocks_orchestrated_input_while_waiting_user_answer=False,
        paste_enter_count=1,
        shell_baseline=None,
    )
    state = SimpleNamespace(pane=pane, provider=provider, now=SENT, events=[], memory="")
    state.memory_queries = []
    monitor = MagicMock()
    monitor.get_status.return_value = TerminalStatus.IDLE
    monitor.output_generation.return_value = 7
    monitor.probe_execution_evidence.return_value = False
    monitor.status_observation.side_effect = lambda _tid: (
        StatusObservation(TerminalStatus.PROCESSING, 100)
        if pane.submitted
        else StatusObservation(TerminalStatus.IDLE, 7)
    )

    def inject(message, *_args):
        state.memory_queries.append(message)
        return f"{state.memory}\n\n{message}" if state.memory else message

    def queue(text=TEXT, sender="sender-1", sent=SENT, **kwargs):
        message_id = database.create_inbox_message(sender, "term-1", text, **kwargs).id
        with database.SessionLocal() as db:
            db.query(database.InboxModel).filter_by(id=message_id).update({"created_at": sent})
            db.commit()
        return message_id

    def deliver(**kwargs):
        # A new service each time, as after a restart: nothing is remembered.
        return InboxService().deliver_pending("term-1", **{"registry": MagicMock(), **kwargs})

    state.queue, state.deliver = queue, deliver
    database.create_terminal("term-1", "cao-s", "sup", "claude_code")
    with (
        patch.object(inbox_module, "_utc_now", side_effect=lambda: state.now),
        patch.object(inbox_module, "INBOX_SUBMIT_CONFIRM_TIMEOUT", 0.0),
        patch.object(inbox_module, "status_monitor", monitor),
        patch.object(inbox_module, "get_backend", return_value=pane),
        patch.object(ts, "status_monitor", monitor),
        patch.object(ts, "get_backend", return_value=pane),
        patch.object(ts, "terminal_input_refusal", return_value=None),
        patch.object(ts.provider_manager, "get_provider", side_effect=lambda _t: state.provider),
        patch.object(ts, "inject_memory_context", side_effect=inject),
        patch.object(ts, "send_special_key", side_effect=lambda _t, _key: pane.press_enter()),
        patch.object(
            ts, "dispatch_plugin_event", side_effect=lambda _r, _n, e: state.events.append(e)
        ),
    ):
        yield state


def _stored():
    return [
        (m.message, m.status) for m in database.get_inbox_messages("term-1", limit=10, after_id=0)
    ]


class TestDelivery:
    @pytest.mark.parametrize("text", [TEXT, "  two\n\nlines \n", "ok", "[CAO auto-forward] done"])
    def test_on_time_is_typed_byte_for_byte_as_stored(self, rig, text):
        rig.queue(text)
        rig.now = SENT + timedelta(seconds=599)
        assert rig.deliver() == 1
        assert rig.pane.pastes == [text]

    def test_late_is_typed_with_the_note_and_nothing_else_sees_it(self, rig):
        rig.queue()
        rig.now = SENT + LATE
        assert rig.deliver() == 1
        assert rig.pane.pastes == rig.pane.submitted == [f"{LATE_NOTE} {TEXT}"]
        rig.provider.record_dispatched_message.assert_called_once_with(f"{LATE_NOTE} {TEXT}")
        assert [event.message for event in rig.events] == [TEXT]
        assert _stored() == [(TEXT, MessageStatus.DELIVERED)]

    @pytest.mark.parametrize("age, note", [(LATE, f"{LATE_NOTE} "), (timedelta(0), "")])
    def test_without_a_plugin_registry_the_text_is_the_same(self, rig, age, note):
        rig.queue()
        rig.now = SENT + age
        assert rig.deliver(registry=None) == 1
        assert rig.pane.pastes == [note + TEXT]
        assert rig.events == []

    def test_a_failure_to_make_the_note_costs_only_the_note(self, rig):
        rig.queue()
        rig.now = SENT + LATE

        stored_when_made = []

        def fail(*_args):
            stored_when_made.extend(_stored())
            raise ValueError("no date")

        with patch.object(inbox_module, "_text_to_type", side_effect=fail) as made:
            assert rig.deliver() == 1
        made.assert_called_once()
        assert stored_when_made == [(TEXT, MessageStatus.PENDING)], "made before the claim"
        assert rig.pane.pastes == [TEXT]
        assert _stored() == [(TEXT, MessageStatus.DELIVERED)]

    def test_the_note_adds_no_line_break(self):
        assert _text_to_type(_message("a\n\nb"), SENT + LATE).count("\n") == 2

    def test_a_retry_after_a_restart_has_one_note_with_the_new_age(self, rig):
        rig.queue()
        rig.pane.fail_before_typing = 1
        rig.now = SENT + timedelta(minutes=11)
        rig.deliver()
        assert rig.pane.pastes == [] and _stored() == [(TEXT, MessageStatus.PENDING)]
        rig.now = SENT + LATE
        assert rig.deliver() == 1
        assert rig.pane.pastes == [f"{LATE_NOTE} {TEXT}"]

    def test_a_late_notice_keeps_its_own_first_words_after_the_note(self, rig):
        rig.queue("[CAO delivery failed] Your message 7 ...", is_system_notice=True)
        rig.now = SENT + LATE
        rig.deliver()
        assert rig.pane.pastes == [f"{LATE_NOTE} [CAO delivery failed] Your message 7 ..."]

    def test_the_note_does_not_look_like_a_notice(self):
        assert not LATE_NOTE.startswith("[CAO")

    def test_one_after_another_each_late_message_has_its_own_note(self, rig):
        rig.queue("first")
        rig.queue("second", sent=SENT + timedelta(hours=3, minutes=10))
        rig.queue("third", sent=SENT + timedelta(minutes=2), sender="sender-2")
        rig.now = SENT + LATE
        assert [rig.deliver() for _ in range(3)] == [1, 1, 1]
        third = "[Late message: sent 2026-03-04 05:08 UTC, 3 h 10 min ago] third"
        assert sorted(rig.pane.pastes) == sorted([f"{LATE_NOTE} first", third, "second"])
        assert sorted(event.message for event in rig.events) == ["first", "second", "third"]

    def test_the_note_is_below_a_memory_block_and_not_in_its_query(self, rig):
        rig.memory = "<cao-memory>\nnote\n</cao-memory>"
        rig.queue()
        rig.now = SENT + LATE
        rig.deliver()
        assert rig.pane.pastes == [f"{rig.memory}\n\n{LATE_NOTE} {TEXT}"]
        assert rig.memory_queries == [TEXT]


def _draft_screen(screen, shown, typed):
    """``screen``, a real capture with the one-row draft ``shown``, holding ``typed`` instead.

    Derived: each of these TUIs wraps a long row between words and indents every
    row after the first (see the ``*_wrapped`` and ``*_multi*line`` captures).
    """
    rows = screen.splitlines()
    index = max(i for i, row in enumerate(rows) if shown in row)
    before, after = rows[index].split(shown)
    indent = re.sub("[^ │]", " ", before)
    boxed = "│" in after
    width = len(shown + after) - 2 if boxed else max(map(len, rows)) - len(before)
    draft = [row for line in typed.split("\n") for row in textwrap.wrap(line, width) or [""]]
    rows[index : index + 1] = [
        (indent if i else before) + (row.ljust(width) + " │" if boxed else row)
        for i, row in enumerate(draft)
    ]
    return "\n".join(rows) + "\n"


def _claude_code_shows(typed):
    """What Claude Code draws for a paste: past two line breaks or 800 characters, a token."""
    breaks = typed.count("\n")
    return f"[Pasted text #1 +{breaks} lines]" if breaks > 2 or len(typed) > 800 else typed


class TestSubmitConfirmation:
    @pytest.mark.parametrize("age", [timedelta(seconds=30), LATE], ids=["on_time", "late"])
    @pytest.mark.parametrize("suffix", [True, False], ids=["suffix", "bare"])
    @pytest.mark.parametrize(
        "provider_type, draft, shown",
        [
            ("claude_code", "claude_code_composer_single_line.txt", TEXT),
            ("kiro_cli", "kiro_cli_tui_composer_single_line.txt", TEXT),
            ("kimi_cli", "kimi_code_composer_transcript_and_draft.txt", TEXT),
            ("omp", "omp_composer_band_draft.txt", TEXT),
            (
                "antigravity_cli",
                "agy_composer_transcript_and_draft.txt",
                "Reply with exactly one word: PONG",
            ),
            (
                "qwen_cli",
                "qwen_cli_composer_transcript_and_draft.txt",
                "CAO record this retained draft only once",
            ),
            ("codex", None, TEXT),
        ],
    )
    def test_a_swallowed_enter_is_sent_again_without_a_second_paste(
        self, rig, provider_type, draft, shown, suffix, age
    ):
        """One Enter is lost. ``suffix`` is the text that ``send_message`` really queues."""
        screen = (
            (FIXTURES / draft).read_text()
            if draft
            else f"› Earlier request\nanswer\n\n› {shown}\n\n  ? for shortcuts\n"
        )
        text = TEXT
        if suffix:
            text = append_sender_suffix(
                TEXT, MESSAGE_SUFFIX_TEMPLATE, "abcd1234", provider=provider_type
            )
        typed = f"{LATE_NOTE} {text}" if age == LATE else text
        drawn = _claude_code_shows(typed) if provider_type == "claude_code" else typed
        rig.provider = _make_provider(provider_type)
        rig.pane.draw = lambda composer: _draft_screen(screen, shown, drawn if composer else "")
        rig.pane.swallow = 1
        rig.queue(text)
        rig.now = SENT + age
        module = sys.modules[type(rig.provider).__module__]
        with patch.object(module, "get_backend", return_value=rig.pane, create=True):
            assert rig.deliver() == 1
        assert rig.pane.pastes == [typed]
        assert rig.pane.submitted == [typed]

    @pytest.mark.parametrize("provider_type", [p.value for p in ProviderType])
    def test_every_provider_gets_the_text_once(self, rig, provider_type):
        rig.provider = _make_provider(provider_type)
        rig.pane.swallow = 1
        rig.queue()
        rig.now = SENT + LATE
        module = sys.modules[type(rig.provider).__module__]
        with patch.object(module, "get_backend", return_value=rig.pane, create=True):
            assert rig.deliver() == 1
        assert rig.pane.pastes == [f"{LATE_NOTE} {TEXT}"]

    def test_a_full_resend_types_the_same_text_and_reports_the_stored_one(self, rig):
        # No provider takes this branch from the inbox today; the shared helper has it.
        rig.provider.supports_direct_status_probe = True
        rig.provider.direct_status_probe_has_turn_identity = False
        rig.provider.get_status.return_value = TerminalStatus.IDLE
        rig.provider.extract_current_composer.return_value = ""
        typed = f"{LATE_NOTE} {TEXT}"
        with patch.object(ts, "_worker_is_started_direct", return_value=False):
            ts.redeliver_dropped_message_with_boundary(
                "term-1",
                TEXT,
                1,
                full_resend_requires_composer_evidence=True,
                registry=MagicMock(),
                sender_id="sender-1",
                orchestration_type=inbox_module.OrchestrationType.SEND_MESSAGE,
                typed_text=typed,
            )
        assert rig.pane.pastes == [typed]
        assert [event.message for event in rig.events] == [TEXT]

    def test_a_late_message_that_collapsed_into_a_token_is_not_pasted_again(self, rig):
        # The note adds no line break, so three of them fold this text with or without it.
        text = f"{TEXT}\n1\n2\n3"
        screen = (FIXTURES / "claude_code_composer_single_line.txt").read_text()
        rig.provider = _make_provider("claude_code")
        rig.pane.draw = lambda composer: _draft_screen(
            screen, TEXT, _claude_code_shows(composer) if composer else ""
        )
        rig.pane.swallow = 1
        rig.queue(text)
        rig.now = SENT + LATE
        module = sys.modules[type(rig.provider).__module__]
        with patch.object(module, "get_backend", return_value=rig.pane, create=True):
            assert rig.deliver() == 1
        assert rig.pane.pastes == [f"{LATE_NOTE} {text}"]
        assert rig.pane.submitted == []

    @pytest.mark.parametrize(
        "size, presses",
        [(len(TEXT), 0), (len(f"{LATE_NOTE} {TEXT}") - 1, 0), (len(f"{LATE_NOTE} {TEXT}"), 1)],
    )
    def test_a_token_must_be_as_large_as_the_text_with_the_note(self, rig, size, presses):
        """Smaller than what was typed, it is not CAO's own paste (#1967)."""
        rig.provider.extract_current_composer.return_value = ComposerPasteToken(
            f"[Pasted Content {size} chars]", size, "chars"
        )
        with patch.object(ts, "send_special_key") as key:
            ts.redeliver_dropped_message_with_boundary(
                "term-1",
                TEXT,
                1,
                enter_on_paste_token=True,
                typed_text=f"{LATE_NOTE} {TEXT}",
            )
        assert key.call_count == presses
        assert rig.pane.pastes == []

    def test_codex_finds_the_echo_of_a_late_message(self):
        from cli_agent_orchestrator.providers.codex import _dispatched_echoes

        rows = [f"› {LATE_NOTE}", f"  {TEXT}", "", "• Working"]  # one line, wrapped
        assert _dispatched_echoes(rows, f"{LATE_NOTE} {TEXT}") == [(0, 2)]
        assert _dispatched_echoes(rows, TEXT) == []


def _make_provider(provider_type):
    from test.services.test_inbox_service import TestInboxRecoveryNeverDuplicates

    return TestInboxRecoveryNeverDuplicates._make_provider(
        ProviderManager.provider_class(provider_type)
    )
