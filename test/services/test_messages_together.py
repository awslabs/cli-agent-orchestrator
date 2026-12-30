"""Messages that waited for a busy terminal are typed together, in one turn (issue #1904).

The real ``deliver_pending``, ``dispatch_input``, recovery, database and wait
rules run on the pane, clock and status monitor of ``test_late_message_time``.
"""

import random
import re
from datetime import timedelta
from pathlib import Path
from test.services.test_late_message_time import LATE, SENT, _make_provider, rig  # noqa: F401
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text as sql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Query

from cli_agent_orchestrator.backends.base import InputNotSentError, TerminalNotFoundError
from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend
from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.tmux import TmuxClient
from cli_agent_orchestrator.constants import (
    INBOX_BATCH_MAX_CHARS,
    INBOX_BATCH_MIN_AGE_SECONDS,
    INBOX_MAX_DELIVERY_ATTEMPTS,
)
from cli_agent_orchestrator.models.delegation import EdgeState
from cli_agent_orchestrator.models.inbox import DeliveryOutcome, MessageStatus
from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import (
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider
from cli_agent_orchestrator.providers.manager import ProviderManager
from cli_agent_orchestrator.services import delegation_callback_service as waits
from cli_agent_orchestrator.services import inbox_service as inbox_module
from cli_agent_orchestrator.services import needs_you
from cli_agent_orchestrator.services import terminal_service as ts
from cli_agent_orchestrator.services.inbox_service import DeliveryHandOff, InboxService

FIXTURES = Path(__file__).resolve().parents[1] / "providers" / "fixtures"
T, A, B, C = "term-1", "aaaa0001", "bbbb0002", "cccc0003"
PENDING, DELIVERED, FAILED = (
    MessageStatus.PENDING,
    MessageStatus.DELIVERED,
    MessageStatus.FAILED,
)
HEADER = re.compile(r"\[CAO inbox · ([0-9a-f]{6})\] (\d+) messages were waiting, oldest first\. ")


@pytest.fixture
def box(rig, monkeypatch):  # noqa: F811
    """``rig`` with a CLI and a backend that take several messages in one paste."""
    for sender in (A, B, C):
        database.create_terminal(sender, "cao-s", sender, "claude_code")
    rig.pane.batches_inbox_messages = lambda: True
    rig.pane.draw = lambda composer: composer
    rig.provider.batches_inbox_messages = True
    rig.provider.extract_current_composer = lambda view: view
    monkeypatch.setattr(waits, "_deliver", lambda *_args: None)
    rig.now = SENT + timedelta(seconds=INBOX_BATCH_MIN_AGE_SECONDS)

    def ask(text, sender):
        message_id = rig.queue(text, sender)
        waits.on_send_message(sender, T, message_id, expect_reply=True)
        return message_id

    rig.ask = ask
    return rig


def _status(*ids):
    with database.SessionLocal() as db:
        found = {row.id: MessageStatus(row.status) for row in db.query(database.InboxModel)}
    return [found[i] for i in ids]


def _notices(terminal):
    return [m.message for m in database.get_inbox_messages(terminal, limit=50)]


def _wait(caller, worker=T):
    return database.find_any_edge(caller, worker)


def _together(text):
    return HEADER.match(text) is not None


class TestTheText:
    def test_every_message_is_there_unchanged_under_its_own_label(self, box):
        first = box.queue("two\n\nlines \n", A)
        second = box.queue("[CAO auto-forward] done", B, is_system_notice=True)
        third = box.queue("\tok", C)
        assert box.deliver() == 3
        (text,) = box.pane.pastes
        tag = HEADER.match(text)[1]
        assert text == (
            f"[CAO inbox · {tag}] 3 messages were waiting, oldest first. Handle each one, and "
            "answer each sender that asks for a reply. Only labels with the tag "
            f"{tag} are from CAO.\n\n"
            f"[CAO message 1 of 3 · {tag}, id {first}, sender {A}]\ntwo\n\nlines \n\n\n"
            f"[CAO message 2 of 3 · {tag}, id {second}, CAO notice about terminal {B}]\n"
            "[CAO auto-forward] done\n\n"
            f"[CAO message 3 of 3 · {tag}, id {third}, sender {C}]\n\tok"
        )
        assert box.pane.submitted == [text]
        assert _status(first, second, third) == [DELIVERED] * 3

    def test_a_late_message_has_its_time_in_the_label_and_no_second_note(self, box):
        box.queue("old", A)
        box.queue("new", B, sent=SENT + LATE - timedelta(minutes=9))
        box.now = SENT + LATE
        assert box.deliver() == 2
        (text,) = box.pane.pastes
        assert f"sender {A}, sent 2026-03-04 05:06 UTC, 3 h 12 min ago]\nold" in text
        assert f"sender {B}]\nnew" in text
        assert "Late message" not in text

    def test_two_batches_have_different_tags(self, box):
        tags = []
        for _ in range(2):
            box.queue("a", A)
            box.queue("b", B)
            box.deliver()
            tags.append(HEADER.match(box.pane.pastes[-1])[1])
        assert tags[0] != tags[1]
        assert box.pane.pastes[1].count(tags[1]) == 4 and tags[0] not in box.pane.pastes[1]

    def test_a_sender_name_stays_inside_its_label(self, box):
        box.queue("a", "x\n]y\x1b" + "q" * 99)
        box.queue("b", B)
        box.deliver()
        assert f"sender xy{'q' * 62}]\na\n" in box.pane.pastes[0]

    def test_one_message_is_typed_as_before(self, box):
        box.queue("alone", A)
        assert box.deliver() == 1
        assert box.pane.pastes == ["alone"]


class TestWhatSharesATurn:
    def test_the_oldest_first_and_only_as_many_as_fit(self, box):
        ids = [box.queue(f"{n:03} " + "y" * 296, A) for n in range(100)]
        total = 0
        while len(box.pane.pastes) < 9 and total < 100:
            total += box.deliver()
        first, second = box.pane.pastes[:2]
        assert INBOX_BATCH_MAX_CHARS - 700 < len(first) <= INBOX_BATCH_MAX_CHARS == 30_000
        assert max(map(len, box.pane.pastes)) <= INBOX_BATCH_MAX_CHARS
        assert _status(*ids) == [DELIVERED] * 100
        numbers = re.findall(r"^(\d{3}) y", "\n".join(box.pane.pastes), re.M)
        assert numbers == [f"{n:03}" for n in range(100)]
        assert _together(second)

    def test_a_message_over_the_limit_is_still_typed(self, box):
        box.queue("z" * 40_000, A)
        box.queue("small", B)
        assert (box.deliver(), box.deliver()) == (1, 1)
        assert box.pane.pastes == ["z" * 40_000, "small"]

    def test_a_small_message_does_not_pass_one_that_does_not_fit(self, box):
        ids = [box.queue("one", A), box.queue("z" * 40_000, A), box.queue("three", A)]
        assert box.deliver() == 1
        assert _status(*ids) == [DELIVERED, PENDING, PENDING]

    def test_a_question_never_shares_a_turn(self, box):
        """Not behind others, not with others behind it, and also when nobody waits yet."""
        ids = [box.queue("n1", B), box.queue("n2", B), box.ask("question A", A)]
        ids += [box.queue("n3", B), box.queue("n4", B), box.ask("question C", C)]
        assert [box.deliver() for _ in range(4)] == [2, 1, 2, 1]
        assert box.pane.pastes[1::2] == ["question A", "question C"]
        assert _status(*ids) == [DELIVERED] * 6

    @pytest.mark.parametrize("asked, typed", [(0, 1), (1, 1), (2, 2)])
    def test_a_wait_that_opens_during_the_choice_ends_the_batch_there(self, box, asked, typed):
        """The check is made again under the claim's own write lock."""
        ids = [box.queue(f"m{n}", A) for n in range(3)]

        def and_a_wait_opens(_terminal_id):
            waits.on_send_message(A, T, ids[asked], expect_reply=True)
            return True

        with patch.object(ts, "input_box_is_empty", and_a_wait_opens):
            assert box.deliver() == typed
        assert _status(*ids) == [DELIVERED] * typed + [PENDING] * (3 - typed)
        assert sum(f"m{asked}" in paste for paste in box.pane.pastes) == (asked == 0)
        while box.deliver():
            pass
        (alone,) = [paste for paste in box.pane.pastes if f"m{asked}" in paste]
        assert alone == f"m{asked}"

    def test_a_message_whose_wait_has_ended_is_no_question(self, box):
        ids = [box.queue("n1", B), box.ask("question A", A)]
        database.close_delegation_edge(_wait(A).id, EdgeState.REPLIED)
        assert box.deliver() == 2
        assert _status(*ids) == [DELIVERED] * 2

    def test_a_question_read_by_the_agent_meanwhile_mixes_no_answers(self, box):
        """C's question is marked as read while the notes before it are chosen."""
        notes = [box.queue("n1", B), box.queue("n2", B)]
        first, second = box.ask("question A", A), box.ask("question C", C)

        def and_the_agent_marks_c(_terminal_id):
            return bool(database.mark_messages_read(T, [second]))

        with patch.object(ts, "input_box_is_empty", and_the_agent_marks_c):
            assert box.deliver() == 2
        assert _status(*notes, first, second) == [DELIVERED, DELIVERED, PENDING, DELIVERED]
        assert _wait(A).delivered_at is None and _wait(C).delivered_at is not None

    def test_a_message_joins_only_when_its_wait_had_time_to_open(self, box):
        """The wait of a message is opened just after the message is stored."""
        ids = [box.queue(f"m{n}", A) for n in range(2)]
        young = box.queue("young", A, sent=SENT + timedelta(seconds=1))
        assert box.deliver() == 2
        assert _status(*ids, young) == [DELIVERED, DELIVERED, PENDING]

    def test_a_young_oldest_message_is_typed_alone_at_once(self, box):
        box.queue("a", A, sent=box.now)
        box.queue("b", A, sent=box.now)
        real = inbox_module.get_pending_messages
        with patch.object(inbox_module, "get_pending_messages", side_effect=real) as read:
            assert box.deliver() == 1
        assert read.call_count == 1  # the usual case costs no second look at the queue

    @pytest.mark.parametrize(
        "text",
        [
            "/compact",
            "  !git status",
            "\n@file read it",
            "a\rb",
            "a\r\nb",
            "a\x1b[1mb",
            "\x9b",
            "\x7f",
        ],
    )
    def test_a_command_or_a_control_character_is_typed_alone_and_unchanged(self, box, text):
        for before in ("one", "two"):
            box.queue(before, A)
        box.queue(text, B)
        for after in ("three", "four"):
            box.queue(after, C)
        assert [box.deliver() for _ in range(3)] == [2, 1, 2]
        first, alone, last = box.pane.pastes
        assert alone == text
        assert "two" in first and "three" in last and text not in first + last

    def test_a_command_that_is_the_oldest_is_typed_alone(self, box):
        box.queue("/compact", A)
        box.queue("one", A)
        assert box.deliver() == 1
        assert box.pane.pastes == ["/compact"]


class TestWhenOnlyOneIsTyped:
    @pytest.fixture
    def waiting(self, box):
        box.queue("one", A)
        box.queue("two", B)
        yield box
        assert box.deliver() == 1
        assert box.pane.pastes == ["one"]

    def test_the_box_holds_a_draft(self, waiting):
        waiting.pane.draw = lambda _composer: "a draft"

    def test_the_box_cannot_be_read(self, waiting):
        waiting.provider.extract_current_composer = lambda _view: None

    def test_the_cli_is_not_known_to_take_it(self, waiting):
        waiting.provider.batches_inbox_messages = False

    def test_there_is_no_provider(self, waiting):
        waiting.provider = None

    def test_the_backend_is_not_known_to_take_it(self, waiting):
        waiting.pane.batches_inbox_messages = lambda: False

    def test_nothing_confirms_the_submit(self, waiting, monkeypatch):
        monkeypatch.setattr(inbox_module, "INBOX_SUBMIT_CONFIRMATION", False)

    def test_the_terminal_is_in_the_middle_of_a_turn(self, waiting, monkeypatch):
        monkeypatch.setattr(inbox_module, "EAGER_INBOX_DELIVERY", True)
        waiting.provider.accepts_input_while_processing = True
        inbox_module.status_monitor.get_status.return_value = TerminalStatus.PROCESSING

    def test_the_choice_itself_fails(self, waiting, monkeypatch):
        monkeypatch.setattr(ts, "input_box_is_empty", MagicMock(side_effect=RuntimeError("gone")))


class TestWhoTakesSeveral:
    @pytest.mark.parametrize("sanitizes", [True, False])
    def test_tmux_only_below_3_7(self, sanitizes):
        with patch.object(TmuxClient, "_tmux_sanitizes_paste_buffers", return_value=sanitizes):
            assert TmuxBackend.__new__(TmuxBackend).batches_inbox_messages() is not sanitizes

    @pytest.mark.parametrize("backend", [HerdrBackend, HerdrAppBackend])
    def test_the_herdr_backends_do_not(self, backend):
        assert backend.__new__(backend).batches_inbox_messages() is False

    def test_only_two_clis_do(self):
        def takes(provider_type):
            provider = object.__new__(ProviderManager.provider_class(provider_type.value))
            provider._engine = KiroEngine.V2
            return provider.batches_inbox_messages

        assert {p for p in ProviderType if takes(p)} == {
            ProviderType.CLAUDE_CODE,
            ProviderType.KIRO_CLI,
        }

    def test_kiro_only_on_its_v2_engine(self):
        kiro = object.__new__(KiroCliProvider)
        kiro._engine = KiroEngine.V3
        assert kiro.batches_inbox_messages is False


class TestClaimAndPutBack:
    def test_a_claim_that_fails_half_way_leaves_every_message_waiting(self, box, monkeypatch):
        ids = [box.queue(f"m{n}", A) for n in range(4)]
        real, calls = Query.update, []

        def third_fails(self, *args, **kwargs):
            calls.append(1)
            if len(calls) == 3:
                raise RuntimeError("database is locked")
            return real(self, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(Query, "update", third_fails)
            with pytest.raises(RuntimeError):
                box.deliver()
        assert _status(*ids) == [PENDING] * 4 and box.pane.pastes == []
        assert box.deliver() == 4

    def test_a_message_that_was_marked_as_read_meanwhile_is_not_typed(self, box):
        ids = [box.queue(f"m{n}", A) for n in range(3)]
        real = ts.input_box_is_empty

        def and_the_agent_marks_one(terminal_id):
            database.mark_messages_read(T, [ids[1]])
            return real(terminal_id)

        with patch.object(ts, "input_box_is_empty", and_the_agent_marks_one):
            assert box.deliver() == 2
        (text,) = box.pane.pastes
        assert "m1" not in text and "message 1 of 2 " in text and "message 2 of 2 " in text

    def test_the_only_one_left_is_typed_as_a_single_message(self, box):
        ids = [box.queue(f"m{n}", A) for n in range(3)]

        def and_the_agent_marks_two(_terminal_id):
            return bool(database.mark_messages_read(T, ids[1:]))

        with patch.object(ts, "input_box_is_empty", and_the_agent_marks_two):
            assert box.deliver() == 1
        assert box.pane.pastes == ["m0"]

    @pytest.mark.parametrize("notice", [True, False])
    def test_an_older_message_that_shows_up_late_starts_the_choice_over(self, box, notice):
        """Its time can be earlier although it is stored later, after a clock correction."""
        ids = [
            box.queue("[CAO auto-forward] the answer", A, is_system_notice=notice),
            box.queue("a note", B),
        ]

        def and_an_older_one_shows_up(_terminal_id):
            ids.append(box.queue("older", C, sent=SENT - timedelta(seconds=1)))
            return box.provider

        with patch.object(ts.provider_manager, "get_provider", and_an_older_one_shows_up):
            assert box.deliver() == 0
        assert box.pane.pastes == [] and _status(*ids) == [PENDING] * 3
        assert box.deliver() == 3
        (text,) = box.pane.pastes
        assert [text.count(t) for t in ("older", "the answer", "a note")] == [1, 1, 1]
        assert text.index("older") < text.index("the answer") < text.index("a note")
        assert [event.sender for event in box.events] == [C, A, B]

    def test_messages_of_the_same_moment_keep_one_order(self, box):
        """Both reads of the queue have to agree on the first one, or nothing is ever typed."""
        ids = [box.queue(f"m{n}", A) for n in range(9)]
        for limit in (1, 2, 100):
            assert [m.id for m in database.get_pending_messages(T, limit)] == ids[:limit]

    def test_without_its_first_message_nothing_is_claimed(self, box):
        ids = [box.queue(f"m{n}", A) for n in range(3)]
        database.mark_messages_read(T, ids[:1])
        assert database.move_messages(ids, PENDING, DELIVERED) == []
        assert _status(*ids) == [DELIVERED, PENDING, PENDING]

    @pytest.mark.parametrize(
        "refusal",
        [
            TerminalNotFoundError("s:w"),
            TerminalInputBlockedError(
                "a dialog", reason=TerminalInputBlockedReason.WAITING_USER_ANSWER
            ),
            InputNotSentError("the pane was busy"),
        ],
    )
    def test_a_batch_that_goes_back_goes_in_one_commit(self, box, refusal, monkeypatch):
        """A wait that opened while its message was claimed has not started then (#1977)."""
        ids = [box.queue("a note", B), box.queue("late question", A)]
        commits = []

        def refuse(*_args, **_kwargs):
            waits.on_send_message(A, T, ids[1], expect_reply=True)
            assert _wait(A).delivered_at is not None
            raise refusal

        real = database.move_messages
        monkeypatch.setattr(inbox_module, "move_messages", lambda *a: commits.append(a) or real(*a))
        with monkeypatch.context() as patched:
            patched.setattr(ts, "dispatch_input", refuse)
            assert box.deliver() == inbox_module.DELIVERY_DEFERRED
        assert commits == [(ids, PENDING, DELIVERED), (ids, DELIVERED, PENDING)]
        assert _status(*ids) == [PENDING] * 2
        assert _wait(A).delivered_at is None and _wait(A).state == EdgeState.OPEN
        assert [box.deliver(), box.deliver()] == [1, 1]
        assert _wait(A).delivered_at is not None

    def test_the_way_back_resets_only_an_open_wait(self, box):
        ids = [box.ask("question A", A), box.ask("question C", C)]
        assert [box.deliver(), box.deliver()] == [1, 1]
        database.close_delegation_edge(_wait(C).id, EdgeState.REPLIED)
        assert database.move_messages(ids, DELIVERED, PENDING) == ids
        assert _wait(A).delivered_at is None and _wait(C).delivered_at is not None

    def test_only_a_claimed_message_goes_back(self, box):
        ids = [box.queue(f"m{n}", A) for n in range(2)]
        database.update_message_status(ids[0], MessageStatus.FAILED)
        assert database.move_messages(ids, DELIVERED, PENDING) == []
        assert _status(*ids) == [FAILED, PENDING]

    @pytest.mark.parametrize("count", [1, 2])
    @pytest.mark.parametrize("refusal", [TerminalNotFoundError("s:w"), InputNotSentError("busy")])
    def test_a_put_back_that_fails_once_is_tried_again(self, box, count, refusal, monkeypatch):
        ids = [box.queue(f"m{n}", A) for n in range(count)]
        _fail_put_back(monkeypatch, 1)
        with patch.object(ts, "dispatch_input", side_effect=refusal):
            assert box.deliver() == inbox_module.DELIVERY_DEFERRED
        assert _status(*ids) == [PENDING] * count
        assert box.deliver() == count

    def test_a_row_that_cannot_be_read_holds_back_only_itself(self, box):
        first = box.queue("one", A)
        broken = box.queue("two", A)
        with database.SessionLocal() as db:
            db.execute(
                sql("UPDATE inbox SET created_at = '9999-no' WHERE id = :id"), {"id": broken}
            )
            db.commit()
        assert box.deliver() == 1
        assert box.pane.pastes == ["one"] and _status_of(first) == DELIVERED.value


def _fail_put_back(monkeypatch, times):
    """The next ``times`` ways back to PENDING fail, for one message or several."""
    left = [times]

    def failing(real, goes_back):
        def step(*args, **kwargs):
            if left[0] and goes_back(args):
                left[0] -= 1
                raise OperationalError("UPDATE", {}, Exception("database is locked"))
            return real(*args, **kwargs)

        return step

    for name, goes_back in (
        ("move_messages", lambda args: args[2] == PENDING),
        ("update_message_status", lambda args: args[1] == PENDING),
    ):
        monkeypatch.setattr(inbox_module, name, failing(getattr(inbox_module, name), goes_back))


def _status_of(message_id):
    with database.SessionLocal() as db:
        return db.execute(
            sql("SELECT status FROM inbox WHERE id = :id"), {"id": message_id}
        ).scalar()


class TestFailures:
    def test_the_last_attempt_is_typed_alone(self, box):
        """Two failed attempts are still batches; then only the oldest is failed for good."""
        ids = [box.queue(t, A) for t in ("a", "b", "c")]
        tried = []
        real = box.pane.send_keys

        def busy(_session, _window, text, **_kwargs):
            tried.append(text)
            raise InputNotSentError("the pane was busy")

        box.pane.send_keys = busy
        for _ in range(INBOX_MAX_DELIVERY_ATTEMPTS):
            box.deliver()
        assert [_together(text) for text in tried] == [True, True, False]
        assert tried[2] == "a" and _status(*ids) == [FAILED, PENDING, PENDING]
        box.pane.send_keys = real
        assert [box.deliver(), box.deliver()] == [1, 1]

    def test_after_an_unclear_failure_nothing_is_typed_again(self, box):
        """Also not a notice: it can carry another agent's answer."""
        peer = box.queue("from a peer", A)
        notice = box.queue("[CAO auto-forward] the answer", B, is_system_notice=True)
        outcomes = []

        def lost_after_the_paste(*_args, **_kwargs):
            raise RuntimeError("the buffer could not be deleted")

        with patch.object(box.pane, "send_keys", lost_after_the_paste):
            box.deliver(on_outcome=lambda *o: outcomes.append(o[:2]))
        assert _status(peer, notice) == [FAILED] * 2
        (told,) = _notices(A)
        assert told.startswith("[CAO delivery failed]")
        assert _notices(B) == []
        assert outcomes == [(i, DeliveryOutcome.UNCERTAIN) for i in (peer, notice)]
        assert box.deliver() == 0

    @pytest.mark.parametrize(
        "error, old_outcome, new_outcome, old_status",
        [
            (InputNotSentError("busy"), DeliveryOutcome.RETRYING, DeliveryOutcome.FAILED, PENDING),
            (RuntimeError("broke"), DeliveryOutcome.UNCERTAIN, DeliveryOutcome.UNCERTAIN, FAILED),
        ],
    )
    def test_a_call_that_still_waits_hears_of_the_failure_itself(
        self, box, error, old_outcome, new_outcome, old_status
    ):
        """As for a message on its own: that sender decides, the others are tried again."""
        old, new = box.queue("old", A), box.queue("new", B)
        hand_off, outcomes = DeliveryHandOff(), {}

        def on_outcome(message_id, what, reason):
            outcomes[message_id] = what

        with patch.object(box.pane, "send_keys", side_effect=error):
            box.deliver(on_outcome=on_outcome, report_to_sender=new, hand_off=hand_off)
        assert outcomes == {old: old_outcome, new: new_outcome}
        assert hand_off.abandon()[0] == new_outcome
        assert _status(old, new) == [old_status, FAILED]
        assert _notices(B) == []

    @pytest.mark.parametrize("position", [0, 1])
    def test_an_error_while_one_is_marked_as_failed_strands_no_other(
        self, box, position, monkeypatch, caplog
    ):
        """The others are back in the queue before that message's state is written."""
        ids = [box.queue("one", A), box.queue("two", B)]
        waiting, other = ids[position], ids[1 - position]
        real, others_then, outcomes = inbox_module.update_message_status, [], {}

        def cannot_mark_as_failed(message_id, status, **kwargs):
            if status == FAILED:
                others_then.append(_status(other))
                raise OperationalError("UPDATE", {}, Exception("database is locked"))
            return real(message_id, status, **kwargs)

        monkeypatch.setattr(inbox_module, "update_message_status", cannot_mark_as_failed)
        service = InboxService()
        with patch.object(box.pane, "send_keys", side_effect=InputNotSentError("busy")):
            service.deliver_pending(
                T,
                on_outcome=lambda message_id, what, _reason: outcomes.update({message_id: what}),
                report_to_sender=waiting,
                hand_off=DeliveryHandOff(),
            )
        assert others_then == [[PENDING]]
        assert _status(waiting, other) == [DELIVERED, PENDING]
        assert outcomes == {waiting: DeliveryOutcome.FAILED, other: DeliveryOutcome.RETRYING}
        assert f"Messages [{waiting}] to {T}" in caplog.text
        assert list(service.unconfirmed_since()) == [T]
        assert box.deliver() == 1 and box.pane.pastes == [["two", "one"][position]]

    def test_a_refusal_for_good_fails_every_message_and_tells_each_sender(self, box):
        ids = [box.queue("a", A), box.queue("b", B)]
        refusal = TerminalInputBlockedError(
            "gone", reason=TerminalInputBlockedReason.PROVIDER_ERROR
        )
        with patch.object(ts, "dispatch_input", side_effect=refusal):
            assert box.deliver() == 0
        assert _status(*ids) == [FAILED] * 2
        assert (len(_notices(A)), len(_notices(B))) == (1, 1)


class TestEventsAndMemory:
    def test_each_message_has_its_own_event_and_the_memory_sees_the_stored_text(self, box):
        box.memory = "<cao-memory>note</cao-memory>"
        for text, sender in (("one", A), ("two", B), ("three", C)):
            box.queue(text, sender)
        box.deliver()
        assert [(e.sender, e.message) for e in box.events] == [(A, "one"), (B, "two"), (C, "three")]
        assert {e.receiver for e in box.events} == {T}
        assert box.memory_queries == ["one\ntwo\nthree"]
        assert box.pane.pastes[0].startswith(box.memory + "\n\n[CAO inbox · ")

    def test_without_plugins_there_is_no_event(self, box):
        box.queue("one", A)
        box.queue("two", B)
        assert box.deliver(registry=None) == 2
        assert box.events == []

    def test_a_reply_ends_its_wait_from_any_place_in_the_batch(self, box):
        asked = database.create_inbox_message(T, A, "please check")
        waits.on_send_message(T, A, asked.id, expect_reply=True)
        database.mark_message_edges_delivered([asked.id])
        box.queue("a note", B)
        reply = box.queue("the result", A, sent=SENT + timedelta(microseconds=1))
        waits.on_send_message(A, T, reply, expect_reply=False)
        box.now += timedelta(seconds=1)
        assert box.deliver() == 2
        assert database.find_any_edge(T, A).state == EdgeState.REPLIED


TOKEN = {
    # The size that each CLI's own capture shows, as the line breaks of the text behind it.
    "claude_code": ("claude_code_composer_paste_token.txt", 0),
    "kiro_cli": ("kiro_cli_tui_composer_paste_token.txt", 1),
}


class TestALostEnter:
    @pytest.mark.parametrize("cli", list(TOKEN))
    @pytest.mark.parametrize("more, enters", [(-1, 0), (0, 1), (1, 0)])
    def test_one_enter_only_for_a_token_of_exactly_the_size_of_the_batch(
        self, box, cli, more, enters
    ):
        """A person can have put another draft there: a larger token is not ours for sure."""
        name, first_line = TOKEN[cli]
        screen = (FIXTURES / name).read_text()
        provider = _make_provider(cli)
        size = provider.extract_current_composer(screen).size
        # A batch of two one-line messages has 6 line breaks.
        box.queue("a" + "\n" * (size - first_line - 6 + more), A)
        box.queue("b", B)
        box.provider.extract_current_composer = lambda view: (
            provider.extract_current_composer(screen) if view else ""
        )
        box.pane.swallow = 1
        box.deliver()
        assert len(box.pane.pastes) == 1 and _together(box.pane.pastes[0])
        assert len(box.pane.submitted) == enters

    def test_a_memory_block_in_front_makes_the_size_unknown_and_nothing_is_pressed(self, box):
        name, first_line = TOKEN["claude_code"]
        provider, screen = _make_provider("claude_code"), (FIXTURES / name).read_text()
        box.memory = "<cao-memory>\nnote\n</cao-memory>"
        size = provider.extract_current_composer(screen).size - box.memory.count("\n") - 2
        box.queue("a" + "\n" * (size - 6), A)
        box.queue("b", B)
        box.provider.extract_current_composer = lambda view: (
            provider.extract_current_composer(screen) if view else ""
        )
        box.pane.swallow = 1
        box.deliver()
        assert box.pane.submitted == []

    def test_the_token_of_a_message_typed_alone_gets_no_enter(self, box):
        screen = (FIXTURES / TOKEN["claude_code"][0]).read_text()
        provider = _make_provider("claude_code")
        size = provider.extract_current_composer(screen).size
        box.queue("a" + "\n" * size, A)
        box.provider.extract_current_composer = lambda view: (
            provider.extract_current_composer(screen) if view else ""
        )
        box.pane.swallow = 1
        box.deliver()
        assert box.pane.submitted == []

    def test_a_batch_typed_again_sends_its_events_once(self, box):
        box.provider.supports_direct_status_probe = True
        box.provider.direct_status_probe_has_turn_identity = True
        box.queue("one", A)
        box.queue("two", B)
        box.pane.draw = lambda _composer: ""  # the paste itself was lost
        box.pane.swallow = 1
        with patch.object(ts, "_worker_is_started_direct", return_value=False):
            box.deliver()
        assert len(box.pane.pastes) == 2 and box.pane.pastes[0] == box.pane.pastes[1]
        assert [e.message for e in box.events] == ["one", "two"]


class TestTheOperatorsList:
    @pytest.fixture
    def service(self, box, monkeypatch):
        service = InboxService()
        monkeypatch.setattr(needs_you, "inbox_service", service)
        monkeypatch.setattr(needs_you, "_terminal_items", lambda: [])
        monkeypatch.setattr(needs_you, "_plan_items", lambda: [])
        inbox_module.status_monitor.started_on_last_input.return_value = False
        box.stick = lambda: setattr(box.pane, "swallow", 99)
        box.send = lambda: service.deliver_pending(T, registry=None)
        return service

    def test_a_batch_that_never_started_is_listed_without_its_content(self, box, service, caplog):
        ids = [box.queue("one", A), box.queue("two", B)]
        box.stick()
        assert box.send() == 2
        (item,) = needs_you.collect()
        assert item == {
            "kind": "unconfirmed_messages",
            "id": T,
            "waiting_since": box.now.isoformat(),
        }
        assert str(ids) in caplog.text

    def test_a_message_typed_alone_is_not_listed(self, box, service):
        box.queue("one", A)
        box.stick()
        box.send()
        assert needs_you.collect() == []

    def test_a_batch_that_started_is_not_listed(self, box, service):
        box.queue("one", A)
        box.queue("two", B)
        box.send()
        assert needs_you.collect() == []

    @pytest.fixture
    def listed(self, box, service):
        box.queue("one", A)
        box.queue("two", B)
        box.stick()
        box.send()
        assert len(needs_you.collect()) == 1
        return box

    def test_it_goes_when_the_terminal_starts_work(self, listed):
        started = inbox_module.status_monitor.started_on_last_input
        started.return_value = True
        assert needs_you.collect() == []
        started.return_value = False
        assert needs_you.collect() == []

    def test_it_goes_when_work_was_seen_only_by_the_next_delivery(self, listed):
        """The person pressed Enter; the message after that is stuck on its own."""
        started = inbox_module.status_monitor.started_on_last_input
        started.return_value = True
        listed.queue("three", A)
        with patch.object(
            ts,
            "dispatch_input",
            side_effect=lambda *a, **k: setattr(started, "return_value", False) or 7,
        ):
            listed.send()
        assert needs_you.collect() == []

    def test_it_goes_when_a_later_message_is_confirmed(self, listed):
        listed.pane.swallow = 0
        listed.queue("three", A)
        listed.send()
        inbox_module.status_monitor.started_on_last_input.return_value = True
        assert "three" in listed.pane.submitted[-1]
        assert needs_you.collect() == []

    def test_it_blocks_nothing_and_the_next_message_is_typed_alone(self, listed):
        listed.queue("three", A)
        listed.queue("four", A)
        assert listed.send() == 1
        assert listed.pane.pastes[-1] == "three"
        assert len(needs_you.collect()) == 1

    def test_a_batch_that_may_have_been_typed_is_listed(self, box, service):
        ids = [box.queue("one", A), box.queue("two", B)]
        with patch.object(box.pane, "send_keys", side_effect=RuntimeError("broke")):
            box.send()
        assert _status(*ids) == [FAILED] * 2
        assert [item["id"] for item in needs_you.collect()] == [T]

    @pytest.mark.parametrize(
        "messages, error", [(1, RuntimeError("broke")), (2, InputNotSentError("busy"))]
    )
    def test_one_message_or_a_batch_that_was_not_typed_is_not(self, box, service, messages, error):
        for n in range(messages):
            box.queue(f"m{n}", A)
        with patch.object(box.pane, "send_keys", side_effect=error):
            box.send()
        assert needs_you.collect() == []

    def test_a_batch_whose_check_broke_off_is_listed(self, box, service):
        ids = [box.queue("one", A), box.queue("two", B)]
        with patch.object(service, "_confirm_submitted", side_effect=RuntimeError("gone")):
            assert box.send() == 2
        assert _status(*ids) == [DELIVERED] * 2
        assert len(needs_you.collect()) == 1

    @pytest.mark.parametrize("count", [1, 2])
    @pytest.mark.parametrize("refusal", [TerminalNotFoundError("s:w"), InputNotSentError("busy")])
    def test_a_put_back_that_fails_twice_is_logged_told_and_listed(
        self, box, service, count, refusal, monkeypatch, caplog
    ):
        """The messages stay DELIVERED though nothing was typed: no later input repairs that."""
        ids = [box.queue(f"m{n}", A) for n in range(count)]
        _fail_put_back(monkeypatch, 2)
        outcomes = []
        with patch.object(ts, "dispatch_input", side_effect=refusal):
            sent = service.deliver_pending(T, on_outcome=lambda *o: outcomes.append(o[:2]))
        assert sent == 0
        assert outcomes == [(i, DeliveryOutcome.FAILED) for i in ids]
        assert str(ids) in caplog.text
        assert [item["id"] for item in needs_you.collect()] == [T]
        inbox_module.status_monitor.started_on_last_input.return_value = True
        box.queue("later 1", A)
        box.queue("later 2", A)
        box.stick()
        assert box.send() == 2
        assert [item["id"] for item in needs_you.collect()] == [T]

    def test_a_deleted_terminal_is_not_listed(self, listed):
        database.delete_terminal(T, end_reason="deleted")
        assert needs_you.collect() == []


def test_after_a_restart_the_waits_of_a_claimed_batch_are_put_right(box):
    """The server stopped between the claims and the pastes of a question, a reply and a notice."""
    asked = database.create_inbox_message(T, B, "please check")
    waits.on_send_message(T, B, asked.id, expect_reply=True)
    database.mark_message_edges_delivered([asked.id])
    question = box.ask("question A", A)
    reply = database.create_inbox_message(B, T, "the result").id
    waits.on_send_message(B, T, reply, expect_reply=False)
    notice = box.queue("[CAO] n", C, is_system_notice=True)
    ids = [question, reply, notice]
    for message_id in ids:
        database.update_message_status(message_id, DELIVERED)
    waits.recover_waits_after_restart()
    waits.sweep()
    assert _wait(A).delivered_at is not None and _wait(A).state == EdgeState.OPEN
    assert database.find_any_edge(T, B).state == EdgeState.REPLIED


def _play(box, seed, steps):
    """Do 40 random steps, then deliver the rest. Return the messages, the pastes and the ids read."""
    with database.SessionLocal() as db:
        db.query(database.InboxModel).delete()
        db.query(database.DelegationEdgeModel).delete()
        db.commit()
    rng, names, tried, read = random.Random(seed), {}, [], set()
    fail = {"next": None}

    def send_keys(_session, _window, text, **_kwargs):
        failure, fail["next"] = fail["next"], None
        if failure == "before":
            raise InputNotSentError("busy")
        tried.append(text)
        if failure == "during":
            raise RuntimeError("broke")
        box.pane.submitted.append(text)

    def add():
        text, sender = f"<{len(names)}>", rng.choice([A, B, C])
        kind = rng.choice(["peer", "peer", "question", "notice", "notice", "command"])
        if kind == "question":
            names[box.ask(text, sender)] = (text, sender, kind)
        else:
            stored = "/" + text if kind == "command" else text
            message_id = box.queue(stored, sender, is_system_notice=kind == "notice")
            names[message_id] = (text, sender, kind)

    with patch.object(box.pane, "send_keys", send_keys):
        for _ in range(40):
            step = rng.choice(steps)
            if step == "add":
                add()
            elif step == "read" and names:
                read |= {m.id for m in database.mark_messages_read(T, [rng.choice(list(names))])}
            else:
                fail["next"] = rng.choice(["before", "during"]) if step == "fail" else None
                box.deliver()
                fail["next"] = None
        while database.get_pending_messages(T, 1):
            box.deliver()
    return names, tried, read


@pytest.mark.parametrize("seed", range(25))
def test_random_queues_lose_and_repeat_nothing(box, seed):
    names, tried, read = _play(box, seed, ["add", "add", "add", "deliver", "fail", "read"])
    typed = "\n".join(tried)
    told = {name: "\n".join(_notices(name)) for name in (A, B, C)}
    with database.SessionLocal() as db:
        opened = {edge.message_id for edge in db.query(database.DelegationEdgeModel)}
    for message_id, (text, sender, kind) in names.items():
        count, failed = typed.count(text), _status(message_id) == [FAILED]
        if message_id in read:
            assert count == 0
        else:
            assert count <= 1 and (count or failed)
            assert not failed or kind == "notice" or str(message_id) in told[sender]
    questions = {names[message_id][0] for message_id in opened}
    for paste in tried:
        assert paste in questions or not any(text in paste for text in questions)
    assert box.deliver() == 0


@pytest.mark.parametrize("seed", range(10))
def test_random_queues_never_take_more_turns_than_one_message_at_a_time(box, seed):
    steps = ["add", "add", "add", "deliver"]
    names, together, _ = _play(box, seed, steps)
    box.pane.batches_inbox_messages = lambda: False
    names_again, apart, _ = _play(box, seed, steps)
    assert [n[0] for n in names.values()] == [n[0] for n in names_again.values()]
    assert len(apart) == len(names)
    assert len(together) < len(apart)
