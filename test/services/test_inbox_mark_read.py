"""Marking inbox messages as read, and tracking a follow-up sent meanwhile (#1904)."""

import asyncio
import logging
import sys
import threading
from datetime import datetime, timedelta, timezone
from test.services.test_delegation_callback_service import live  # noqa: F401
from test.services.test_delegation_callback_service import (
    C,
    S,
    W,
    _armed,
    _attempt,
    _failure_notices,
    _inbox,
    _not_sent,
    _send,
)
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy import event
from sqlalchemy import text as sql
from sqlalchemy.orm import Session

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import (
    count_open_edges_by_caller,
    create_inbox_message,
    find_any_edge,
    find_open_edge,
    get_inbox_message,
    get_inbox_messages,
    get_pending_messages,
    list_open_edges_out_of,
    mark_message_edges_delivered,
    mark_reply_in_flight,
    update_message_status,
)
from cli_agent_orchestrator.constants import INBOX_MAX_DELIVERY_ATTEMPTS
from cli_agent_orchestrator.models.delegation import EdgeState
from cli_agent_orchestrator.models.event_store import validate_payload
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.models.terminal import (
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.services import delegation_callback_service as svc
from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.services import inbox_service as inbox_module
from cli_agent_orchestrator.services.inbox_service import InboxService

NOT_WORKING = [s for s in TerminalStatus if s != TerminalStatus.PROCESSING]


@pytest.fixture
def busy(live):  # noqa: F811
    """The ``live`` terminals, all in the middle of a turn."""
    _status(live, TerminalStatus.PROCESSING)
    return live


def _status(live, status):  # noqa: F811
    live.monitor.get_status.return_value = status


def _mark(terminal_id, *ids, registry=None):
    return InboxService().mark_read(terminal_id, list(ids), registry)


def _type_next(live, terminal_id, *, worked=True):  # noqa: F811
    """The receiver becomes ready and CAO types its oldest pending message.

    ``worked`` says if it has shown work on the message before that one.
    """
    _status(live, TerminalStatus.IDLE)
    live.monitor.started_on_last_input.return_value = worked
    _attempt(terminal_id)
    live.monitor.started_on_last_input.return_value = True


def _fail_next(live, terminal_id, error=None):  # noqa: F811
    """CAO tries to type the oldest pending message and fails: for good, unless ``error`` says not."""
    live.paste.dispatch_input.side_effect = error or RuntimeError("lost while typing")
    _type_next(live, terminal_id)
    live.paste.dispatch_input.side_effect = None


def _fail_reported(live, terminal_id, message_id):  # noqa: F811
    """As ``_fail_next``, but the sender hears of it from its own send_message."""
    live.paste.dispatch_input.side_effect = RuntimeError("lost while typing")
    _status(live, TerminalStatus.IDLE)
    _attempt(terminal_id, report_to_sender=message_id)
    live.paste.dispatch_input.side_effect = None


def _around_clear(monkeypatch, before=lambda: None, after=lambda: None):
    """Run something just before or after CAO unlinks a failed reply from its wait, once."""
    real = svc.clear_reply_in_flight

    def clear(message_ids):
        monkeypatch.setattr(svc, "clear_reply_in_flight", real)
        before()
        edges = real(message_ids)
        after()
        return edges

    monkeypatch.setattr(svc, "clear_reply_in_flight", clear)


def _stop(live, terminal_id):  # noqa: F811
    """The terminal's turn ends; returns how many callers are told."""
    _status(live, TerminalStatus.IDLE)
    return svc.evaluate_completion(terminal_id)


def _forwards(terminal_id):
    return [m for m in _inbox(terminal_id) if m.message.startswith("[CAO auto-forward]")]


def _ended(terminal_id):
    return [m for m in _inbox(terminal_id) if m.message.startswith("[CAO worker ended]")]


def _typed(live):  # noqa: F811
    return [call.args[1] for call in live.paste.dispatch_input.call_args_list]


def _edge_states():
    with database.SessionLocal() as db:
        return [e.state for e in db.query(database.DelegationEdgeModel).order_by("id")]


def _state(message_id):
    return get_inbox_message(message_id).status


class TestMarkRead:
    def test_a_marked_message_is_never_typed_and_an_unmarked_one_is(self, busy):
        read = _send(W, S, "already read")
        _send(W, S, "not read")

        assert _mark(S, read) == [read]

        for _ in range(3):
            _type_next(busy, S)
        assert _typed(busy) == ["not read"]

    def test_other_terminals_failed_and_unknown_ids_are_ignored(self, busy):
        mine = _send(W, S, "mine")
        other = _send(S, W, "for W")
        failed = _send(W, S, "failed")
        update_message_status(failed, MessageStatus.FAILED)

        assert _mark(S, other, failed, 999_999, mine) == [mine]

        assert _state(other) == MessageStatus.PENDING
        assert _state(failed) == MessageStatus.FAILED

    def test_marking_twice_changes_it_once(self, busy):
        read = _send(W, S, "read")
        assert _mark(S, read, read) == [read]
        assert _mark(S, read) == []

    def test_marking_a_reply_ends_the_wait_at_once(self, busy):
        _armed(S, W)
        reply = _send(W, S, "answer")

        _mark(S, reply)

        assert find_any_edge(S, W).state == EdgeState.REPLIED
        assert _stop(busy, W) == 0
        assert _forwards(S) == []

    def test_replies_of_two_workers_marked_together_end_both_waits(self, busy):
        _armed(C, S)
        _armed(C, W)
        replies = [_send(S, C, "from S"), _send(W, C, "from W")]

        assert _mark(C, *replies) == replies

        assert list_open_edges_out_of(C) == []
        assert (_stop(busy, S), _stop(busy, W)) == (0, 0)

    def test_questions_of_two_callers_marked_together_start_both_waits(self, busy):
        questions = [_send(S, W, "from S"), _send(C, W, "from C", expect_reply=True)]

        assert _mark(W, *questions) == questions

        assert _stop(busy, W) == 2
        assert (len(_forwards(S)), len(_forwards(C))) == (1, 1)

    def test_a_marked_question_left_unanswered_gives_one_notice(self, busy):
        question = _send(S, W, "question")
        _mark(W, question)
        assert svc.evaluate_completion(W) == 0, "W is still working on it"

        assert _stop(busy, W) == 1
        assert svc.evaluate_completion(W) == 0
        assert len(_forwards(S)) == 1

    @pytest.mark.parametrize("status", NOT_WORKING)
    def test_nothing_is_marked_unless_the_receiver_is_working(self, live, status):  # noqa: F811
        """Otherwise S's previous answer would go to C as if it were this turn's."""
        _armed(C, S)
        _armed(S, W)
        reply = _send(W, S, "answer")
        _status(live, status)

        assert _mark(S, reply) is None

        assert _state(reply) == MessageStatus.PENDING
        assert svc.evaluate_completion(S) == 0
        assert _forwards(C) == []

    def test_an_error_while_starting_the_wait_undoes_the_mark(self, busy):
        question = _send(S, W, "question")
        with database.SessionLocal() as db:
            db.execute(
                sql(
                    "CREATE TRIGGER no_start BEFORE UPDATE OF delivered_at ON delegation_edges "
                    "BEGIN SELECT RAISE(ABORT, 'cannot start the wait'); END"
                )
            )
            db.commit()

        with pytest.raises(Exception, match="cannot start the wait"):
            _mark(W, question)

        assert _state(question) == MessageStatus.PENDING

    def test_marked_after_a_delivery_read_it_is_not_typed(self, busy, monkeypatch):
        read = _send(W, S, "read")

        def list_then_mark(terminal_id, limit):
            messages = get_pending_messages(terminal_id, limit=limit)
            _status(busy, TerminalStatus.PROCESSING)
            assert _mark(S, read) == [read]
            _status(busy, TerminalStatus.IDLE)
            return messages

        monkeypatch.setattr(inbox_module, "get_pending_messages", list_then_mark)
        _type_next(busy, S)

        assert _typed(busy) == []

    def test_a_message_a_delivery_has_claimed_is_not_marked(self, busy):
        claimed = _send(W, S, "being typed")
        update_message_status(claimed, MessageStatus.DELIVERED)
        assert _mark(S, claimed) == []

    def test_one_event_and_one_plugin_event_per_marked_message(self, busy, monkeypatch, caplog):
        events = []
        monkeypatch.setattr(
            event_store, "emit", lambda kind, **kwargs: events.append((kind, kwargs))
        )
        registry = MagicMock(dispatch=AsyncMock())
        first = _send(W, S, "first text")
        second = _send(C, S, "second text")
        other = _send(S, W, "for W")
        events.clear()

        with caplog.at_level(logging.DEBUG):
            _mark(S, first, second, other, registry=registry)

        assert events == [
            (
                "message.read",
                {"subject_type": "message", "subject_id": str(i), "payload": {"inbox_id": i}},
            )
            for i in (first, second)
        ]
        sent = [call.args for call in registry.dispatch.await_args_list]
        assert [name for name, _ in sent] == ["post_send_message"] * 2
        assert [
            (e.session_id, e.sender, e.receiver, e.message, e.orchestration_type) for _, e in sent
        ] == [
            ("cao-s", W, S, "first text", "send_message"),
            ("cao-s", C, S, "second text", "send_message"),
        ]
        assert "first text" not in caplog.text

    def test_a_failing_plugin_step_does_not_hide_what_was_marked(self, busy, monkeypatch):
        read = _send(W, S, "read")
        monkeypatch.setattr(
            inbox_module, "get_terminal_metadata", MagicMock(side_effect=RuntimeError("locked"))
        )
        assert _mark(S, read, registry=MagicMock(dispatch=AsyncMock())) == [read]

    def test_message_read_is_a_known_kind_and_refuses_extra_fields(self):
        assert validate_payload("message.read", {"inbox_id": 1}) == {"inbox_id": 1}
        with pytest.raises(ValidationError):
            validate_payload("message.read", {"inbox_id": 1, "message": "text"})


class TestFollowUps:
    """S sends W a follow-up while an earlier message of W still waits for S."""

    @pytest.mark.parametrize("how", ["marked", "typed"])
    def test_an_unanswered_follow_up_gives_one_notice(self, busy, how):
        _armed(S, W)
        note = _send(W, S, "progress")
        _send(S, W, "follow-up")
        if how == "marked":
            _mark(S, note)
        else:
            _type_next(busy, S)

        _type_next(busy, W)

        assert _stop(busy, W) == 1
        assert len(_forwards(S)) == 1

    def test_a_real_answer_ends_the_follow_ups_wait(self, busy):
        _armed(S, W)
        note = _send(W, S, "progress")
        _send(S, W, "follow-up")
        assert len(list_open_edges_out_of(S)) == 2
        _mark(S, note)
        _type_next(busy, W)
        _status(busy, TerminalStatus.PROCESSING)

        _mark(S, _send(W, S, "answer to the follow-up"))

        assert list_open_edges_out_of(S) == []
        assert _stop(busy, W) == 0
        assert _forwards(S) == []

    def test_an_answer_sent_before_the_wait_was_started_still_counts(self, busy):
        follow_up = _send(S, W, "follow-up")
        update_message_status(follow_up, MessageStatus.DELIVERED)  # typed, not yet confirmed
        _send(W, S, "fast answer")
        mark_message_edges_delivered([follow_up])

        assert _stop(busy, W) == 0
        _type_next(busy, S)
        assert _forwards(S) == []
        assert find_any_edge(S, W).state == EdgeState.REPLIED

    @pytest.mark.parametrize("earlier_wait", [False, True])
    @pytest.mark.parametrize("tool", [True, False], ids=["read_inbox", "plain-get"])
    def test_an_answer_sent_before_the_follow_up_is_marked_or_typed_counts(
        self, busy, tool, earlier_wait
    ):
        """W read the follow-up and answers it while its row is still pending."""
        if earlier_wait:
            _armed(S, W)
            _send(W, S, "progress")
        follow_up = _send(S, W, "follow-up")
        _send(W, S, "answer to the follow-up")
        if tool:
            _mark(W, follow_up)
        else:
            _type_next(busy, W)  # typed later; W has nothing to add
        while get_pending_messages(S, limit=1):
            _type_next(busy, S)

        assert _stop(busy, W) == 0
        assert _forwards(S) == []
        assert list_open_edges_out_of(S) == []

    def test_an_early_question_opens_no_wait_the_other_way(self, busy):
        """The follow-up is the only open wait; the question counts as its answer."""
        _send(S, W, "follow-up")
        question = _send(W, S, "question", expect_reply=True)

        assert find_open_edge(W, S) is None
        assert find_open_edge(S, W).reply_message_id == question

    def test_a_second_follow_up_opens_no_third_wait_once_the_first_was_typed(self, busy):
        _armed(S, W)
        _send(W, S, "progress")
        _send(S, W, "first follow-up")
        _type_next(busy, W)
        _send(S, W, "second follow-up")
        assert len(list_open_edges_out_of(S)) == 2


FAILURES = pytest.mark.parametrize(
    "error, attempts",
    [
        (RuntimeError("lost while typing"), 1),
        (_not_sent("no pane"), INBOX_MAX_DELIVERY_ATTEMPTS),
        (
            TerminalInputBlockedError("gone", reason=TerminalInputBlockedReason.PROVIDER_ERROR),
            1,
        ),
    ],
    ids=["while-typing", "never-typed", "refused"],
)


class TestFailedFollowUp:
    """Typing S's follow-up to W fails for good, although W has written again."""

    @FAILURES
    @pytest.mark.parametrize("earlier_wait", [True, False])
    def test_its_sender_is_told_once(self, busy, earlier_wait, error, attempts):
        if earlier_wait:
            _armed(S, W)
            _send(W, S, "progress")
        follow_up = _send(S, W, "follow-up")
        reply = _send(W, S, "more progress")

        for _ in range(attempts):
            assert _failure_notices(S) == []
            _fail_next(busy, W, error)

        (notice,) = _failure_notices(S)
        assert f"message {follow_up} " in notice.message
        while _state(reply) == MessageStatus.PENDING:
            _type_next(busy, S)
        assert list_open_edges_out_of(S) == []

    def test_its_sender_is_told_once_when_the_worker_wrote_nothing(self, busy):
        _send(S, W, "follow-up")
        _fail_next(busy, W)
        assert len(_failure_notices(S)) == 1
        assert list_open_edges_out_of(S) == []

    def test_no_wait_stays_open_when_the_replies_fail_too(self, busy):
        """Else S waits for ever, and its own caller C never hears that S stopped."""
        _armed(C, S)
        _armed(S, W)
        _send(W, S, "progress")
        _send(S, W, "follow-up")
        _send(W, S, "more progress")
        _fail_next(busy, W)
        _fail_next(busy, S)
        _fail_next(busy, S)
        while get_pending_messages(W, limit=1):
            _type_next(busy, W)

        assert _stop(busy, W) == 1
        while get_pending_messages(S, limit=1):
            _type_next(busy, S)
        assert list_open_edges_out_of(S) == []
        assert _stop(busy, S) == 1
        assert len(_forwards(C)) == 1

    def test_a_newer_reply_keeps_its_wait_until_that_one_fails_too(self, busy, monkeypatch):
        """The second reply arrives just before CAO settles the failure of the first."""
        follow_up = _send(S, W, "follow-up")
        _send(W, S, "first reply")
        _fail_next(busy, W)
        _around_clear(monkeypatch, before=lambda: _send(W, S, "second reply"))
        _fail_next(busy, S)
        (edge,) = list_open_edges_out_of(S)
        assert edge.message_id == follow_up
        while get_pending_messages(S, limit=1):
            _fail_next(busy, S)
        assert list_open_edges_out_of(S) == []

    def test_no_wait_is_left_when_it_and_the_reply_fail_at_the_same_moment(self, busy):
        """The follow-up fails on another thread while CAO is about to unlink the failed reply."""
        follow_up = _send(S, W, "follow-up")
        _send(W, S, "progress")
        _status(busy, TerminalStatus.IDLE)
        busy.paste.dispatch_input.side_effect = RuntimeError("lost while typing")
        other = threading.Thread(target=_attempt, args=(W,))

        def about_to_commit(_session):
            frame = sys._getframe()
            while frame is not None and frame.f_code.co_name != "clear_reply_in_flight":
                frame = frame.f_back
            if frame is not None and other.ident is None:
                other.start()
                other.join(1)  # it may have to wait for this commit

        event.listen(Session, "before_commit", about_to_commit)
        try:
            _attempt(S)
        finally:
            event.remove(Session, "before_commit", about_to_commit)
        other.join(10)

        assert get_inbox_message(follow_up).status == MessageStatus.FAILED
        assert [f"Your message {follow_up} " in m.message for m in _failure_notices(S)] == [True]
        assert len(_failure_notices(W)) == 1
        assert list_open_edges_out_of(S) == []

    def test_a_follow_up_sent_right_after_the_reply_failed_is_tracked(self, busy, monkeypatch):
        """It must not share the wait that closes."""
        follow_up = _send(S, W, "follow-up")
        _send(W, S, "progress")
        _fail_reported(busy, W, follow_up)
        _around_clear(monkeypatch, after=lambda: _send(S, W, "another follow-up"))
        _fail_next(busy, S)
        while get_pending_messages(W, limit=1):
            _type_next(busy, W)
        assert _stop(busy, W) == 1
        assert len(_forwards(S)) == 1
        assert list_open_edges_out_of(S) == []

    @pytest.mark.parametrize("worker_removed", [False, True])
    def test_its_sender_no_longer_shows_as_waiting_when_the_reply_failed(
        self, busy, monkeypatch, worker_removed
    ):
        _send(S, W, "follow-up")
        _send(W, S, "progress")
        _fail_next(busy, W)
        refreshed = []
        monkeypatch.setattr(svc, "refresh_waiting_labels", lambda ids: refreshed.extend(ids))
        if worker_removed:
            _around_clear(monkeypatch, after=lambda: database.delete_terminal(W, end_reason="gone"))
        _fail_next(busy, S)
        assert S in refreshed
        assert count_open_edges_by_caller() == {}

    def test_nobody_is_told_the_worker_went_idle_when_the_reply_failed(self, busy, monkeypatch):
        """Both senders have the failure from their own call, and W stops right after."""
        follow_up = _send(S, W, "follow-up")
        reply = _send(W, S, "progress")
        _fail_reported(busy, W, follow_up)
        _around_clear(monkeypatch, after=lambda: _stop(busy, W))
        _fail_reported(busy, S, reply)
        assert _forwards(S) == []
        assert list_open_edges_out_of(S) == []

    def test_a_reply_lost_after_its_worker_ended_still_reaches_the_sender(self, busy):
        """The failed follow-up's wait is the only one that still carries the reply."""
        _send(S, W, "follow-up")
        _send(W, S, "the final answer")
        _fail_next(busy, W)
        svc.handle_worker_ended(W, "was deleted")
        database.delete_terminal(W, end_reason="deleted")
        _fail_next(busy, S)

        assert ["the final answer" in m.message for m in _failure_notices(S)] == [False, True]
        assert list_open_edges_out_of(S) == []

    def test_a_follow_up_sent_before_the_assigned_task_arrived_opens_no_wait(self, busy):
        """The task's wait covers it: a failed task closes that worker."""
        svc.create_delegation_edge(S, W, svc.EdgeSource.ASSIGN)
        _send(S, W, "follow-up")
        assert len(list_open_edges_out_of(S)) == 1

    def test_a_reply_failing_leaves_the_wait_of_a_delivered_follow_up(self, busy):
        _send(S, W, "follow-up")
        _type_next(busy, W)
        _send(W, S, "answer")
        _fail_next(busy, S)
        assert find_open_edge(S, W) is not None

    @pytest.mark.parametrize("earlier_wait", [True, False])
    def test_the_next_follow_up_is_still_tracked(self, busy, earlier_wait):
        """It must not depend on the wait of the one that failed."""
        if earlier_wait:
            _armed(S, W)
            _mark(S, _send(W, S, "progress"))
        _send(S, W, "first follow-up")
        _send(S, W, "second follow-up")
        _fail_next(busy, W)
        _type_next(busy, W)

        assert _stop(busy, W) == 1
        assert len(_forwards(S)) == 1

    def test_the_next_follow_up_is_tracked_after_a_wait_that_never_started(self, busy):
        """cao-server restarted after typing the first one, before its wait started."""
        first = _send(S, W, "first follow-up")
        update_message_status(first, MessageStatus.DELIVERED)
        _send(S, W, "second follow-up")
        _type_next(busy, W)

        assert _stop(busy, W) == 1
        assert len(_forwards(S)) == 1

    def test_the_label_is_published_when_the_wait_ends(self, busy, monkeypatch):
        _send(S, W, "follow-up")
        _send(W, S, "answer")
        _fail_next(busy, W)
        refreshed = []
        monkeypatch.setattr(svc, "refresh_waiting_labels", lambda ids: refreshed.extend(ids))
        _fail_next(busy, S)
        assert S in refreshed


class TestRestartAfterTyping:
    """cao-server restarts after typing a message to W, before that message's wait starts."""

    @pytest.fixture
    def type_then_restart(self, busy, monkeypatch):
        def type_it(terminal_id):
            with monkeypatch.context() as restart:
                restart.setattr(InboxService, "_arm_message_edges", lambda *_args: None)
                _type_next(busy, terminal_id, worked=False)

        return type_it

    def test_the_second_of_two_follow_ups(self, busy, type_then_restart):
        """One notice covers both, and S's own caller still hears that S stopped."""
        _armed(C, S)
        _send(S, W, "first")
        _send(S, W, "second")
        _type_next(busy, W)
        type_then_restart(W)

        assert _stop(busy, W) == 1
        assert _edge_states()[1:] == [EdgeState.AUTO_FORWARDED] * 2
        assert len(_forwards(S)) == 1
        _type_next(busy, S)
        assert _stop(busy, S) == 1
        assert len(_forwards(C)) == 1

    def test_a_reply_on_its_way_settles_the_wait_itself(self, busy, type_then_restart, monkeypatch):
        _send(S, W, "first")
        _send(S, W, "second")
        _type_next(busy, W)
        type_then_restart(W)
        _, second = list_open_edges_out_of(S)
        real_close = svc._close_and_notify

        def reply_then_close(*args):
            mark_reply_in_flight(second.id, create_inbox_message(W, S, "answer").id)
            return real_close(*args)

        monkeypatch.setattr(svc, "_close_and_notify", reply_then_close)
        assert _stop(busy, W) == 1
        assert [e.id for e in list_open_edges_out_of(S)] == [second.id]

    @pytest.mark.parametrize("then", ["waiting", "marked"])
    def test_a_follow_up_sent_during_the_check_keeps_its_wait(self, busy, monkeypatch, then):
        """W has not worked on it yet, so the notice is not about it."""
        _send(S, W, "first")
        _type_next(busy, W)
        sent = []

        def read_then_send(_terminal_id):
            sent.append(create_inbox_message(S, W, "second").id)
            svc.create_delegation_edge(S, W, svc.EdgeSource.SEND_MESSAGE, message_id=sent[0])
            if then == "marked":
                database.mark_messages_read(W, sent)
            return "the screen"

        monkeypatch.setattr(svc, "_last_response", read_then_send)
        assert _stop(busy, W) == 1
        assert [e.message_id for e in list_open_edges_out_of(S)] == sent

    def test_the_wait_of_a_task_not_yet_typed_stays(self, busy):
        svc.create_delegation_edge(S, W, svc.EdgeSource.ASSIGN)
        typed = create_inbox_message(S, W, "typed before the task").id
        svc.create_delegation_edge(S, W, svc.EdgeSource.SEND_MESSAGE, message_id=typed)
        _type_next(busy, W)
        assert _stop(busy, W) == 1
        assert [e.message_id for e in list_open_edges_out_of(S)] == [None]

    def test_another_callers_wait_is_not_closed_for_it(self, busy, type_then_restart):
        _send(S, W, "from S")
        _send(C, W, "from C", expect_reply=True)
        _type_next(busy, W)
        type_then_restart(W)
        assert _stop(busy, W) == 1
        assert find_open_edge(C, W) is not None


class TestOneNoticePerCaller:
    @pytest.fixture
    def two_waits(self, busy):
        """S waits on W twice: W's reply to the first failed for good."""
        _armed(S, W)
        _send(W, S, "reply")
        _send(S, W, "follow-up")
        busy.paste.dispatch_input.side_effect = RuntimeError("lost while typing")
        _type_next(busy, S)
        busy.paste.dispatch_input.side_effect = None
        while get_pending_messages(W, limit=1):
            _type_next(busy, W, worked=False)
        assert [e.reply_message_id for e in list_open_edges_out_of(S)] == [None, None]
        return busy

    def test_an_idle_worker(self, two_waits):
        assert _stop(two_waits, W) == 1
        assert len(_forwards(S)) == 1
        assert list_open_edges_out_of(S) == []
        assert _edge_states() == [EdgeState.AUTO_FORWARDED] * 2

    def test_an_ended_worker(self, two_waits):
        svc.handle_worker_ended(W, "was deleted")
        assert len(_ended(S)) == 1
        assert _edge_states() == [EdgeState.WORKER_ENDED] * 2

    def test_another_caller_gets_its_own(self, two_waits):
        _armed(C, W)
        assert _stop(two_waits, W) == 2
        assert (len(_forwards(S)), len(_forwards(C))) == (1, 1)

    @pytest.mark.parametrize("end", ["idle", "ended"])
    def test_no_notice_when_the_first_wait_was_answered_since_the_listing(
        self, two_waits, monkeypatch, end
    ):
        """A reply marks the waits one by one; the second must not be claimed in between."""
        first, second = list_open_edges_out_of(S)
        real_list = svc.list_open_edges_into

        def list_then_mark_the_first(terminal_id, **kwargs):
            edges = real_list(terminal_id, **kwargs)
            mark_reply_in_flight(first.id, create_inbox_message(W, S, "answer").id)
            return edges

        monkeypatch.setattr(svc, "list_open_edges_into", list_then_mark_the_first)
        if end == "idle":
            assert _stop(two_waits, W) == 0
            assert second in list_open_edges_out_of(S), "left for the reply to settle"
        else:
            svc.handle_worker_ended(W, "was deleted")

        assert _forwards(S) == _ended(S) == []

    def test_a_reply_just_before_the_notice_still_settles_the_second_wait(
        self, two_waits, monkeypatch
    ):
        _, second = list_open_edges_out_of(S)
        real_close = svc._close_and_notify

        def reply_then_close(*args):
            mark_reply_in_flight(second.id, create_inbox_message(W, S, "answer").id)
            return real_close(*args)

        monkeypatch.setattr(svc, "_close_and_notify", reply_then_close)
        assert _stop(two_waits, W) == 1

        assert [e.id for e in list_open_edges_out_of(S)] == [second.id]
        while get_pending_messages(S, limit=1):
            _type_next(two_waits, S)
        assert list_open_edges_out_of(S) == []

    def test_a_lost_reply_of_an_ended_worker(self, two_waits):
        """Both waits carry the reply; its text reaches S once."""
        _send(W, S, "the final answer")
        svc.handle_worker_ended(W, "was deleted")
        database.delete_terminal(W, end_reason="deleted")
        two_waits.paste.dispatch_input.side_effect = RuntimeError("lost while typing")
        _type_next(two_waits, S)

        (notice,) = [m for m in _failure_notices(S) if m.sender_id == W]
        assert "the final answer" in notice.message
        assert list_open_edges_out_of(S) == []

    def test_a_lost_reply_ends_no_other_wait_that_can_still_be_answered(self, two_waits):
        """Not a wait with another reply on its way, and not another caller's."""
        lost = _send(W, S, "lost")
        second = list_open_edges_out_of(S)[1]
        mark_reply_in_flight(second.id, create_inbox_message(W, S, "on its way").id)
        _armed(C, W)
        database.delete_terminal(W, end_reason="deleted")
        message = get_inbox_message(lost)
        svc.handle_messages_failed(S, [message], "lost", uncertain=True)

        assert [e.id for e in list_open_edges_out_of(S)] == [second.id]
        assert len(list_open_edges_out_of(C)) == 1

    def test_the_waiting_label_counts_the_worker_once(self, two_waits, monkeypatch):
        published = {}

        class Backend:
            def set_waiting_counts(self, counts, *, complete):
                published.update(counts)

        assert count_open_edges_by_caller() == {S: 1}
        monkeypatch.setattr(svc, "peek_backend", Backend)
        svc.refresh_waiting_labels([S])
        assert svc.flush_waiting_labels()
        assert published == {S: 1}


class TestCursor:
    def test_after_id_reaches_every_message_when_times_and_ids_disagree(self, busy):
        ids = [create_inbox_message(W, S, f"m{n}").id for n in range(4)]
        now = datetime.now(timezone.utc)
        with database.SessionLocal() as db:
            for age, message_id in zip((1, 3, 0, 2), ids):
                db.query(database.InboxModel).filter_by(id=message_id).update(
                    {"created_at": now - timedelta(minutes=age)}
                )
            db.commit()

        seen, cursor = [], 0
        while page := get_inbox_messages(S, limit=2, after_id=cursor):
            seen += [m.id for m in page]
            cursor = page[-1].id
            assert len(seen) <= len(ids), "a message came twice"

        assert seen == ids
        first, second, third, fourth = ids
        oldest_first = [m.id for m in get_inbox_messages(S)]
        assert oldest_first == [second, fourth, first, third]
        newest_first = [m.id for m in get_inbox_messages(S, newest_first=True, after_id=first)]
        assert newest_first == [third, fourth, second]


def test_mark_read_is_safe_inside_a_worker_thread(busy):
    """The route calls it with ``asyncio.to_thread``, where no event loop runs."""
    read = _send(W, S, "read")
    registry = MagicMock(dispatch=AsyncMock())
    assert asyncio.run(asyncio.to_thread(_mark, S, read, registry=registry)) == [read]
    registry.dispatch.assert_awaited_once()
