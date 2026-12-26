"""cao-server stops right after one commit and starts again: nobody waits for good, nobody is told twice (#1904)."""

import asyncio
import json
import sqlite3
import sys
from contextlib import contextmanager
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
from test.services.test_inbox_mark_read import busy  # noqa: F401
from test.services.test_inbox_mark_read import (
    _edge_states,
    _ended,
    _fail_next,
    _forwards,
    _status,
    _stop,
    _type_next,
    _typed,
)
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event
from sqlalchemy import text as sql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import (
    create_inbox_message,
    get_pending_messages,
    list_open_edges_into,
    list_open_edges_out_of,
    update_message_status,
)
from cli_agent_orchestrator.models.delegation import EdgeSource, EdgeState
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import delegation_callback_service as svc
from cli_agent_orchestrator.services import terminal_service


class ServerStopped(BaseException):
    """Not an Exception, so no handler in the server can carry on after it."""


@contextmanager
def _stops_after(function_name, nth=1):
    """The server stops once ``function_name`` has made its ``nth`` commit; nothing is written after it."""
    commits = 0

    def committed(_session):
        nonlocal commits
        frame = sys._getframe()
        while frame is not None and frame.f_code.co_name != function_name:
            frame = frame.f_back
        commits += frame is not None
        if commits == nth:
            raise ServerStopped

    def committing(_session):
        if commits >= nth:
            raise ServerStopped

    event.listen(Session, "after_commit", committed)
    event.listen(Session, "before_commit", committing)
    try:
        with pytest.raises(ServerStopped):
            yield
    finally:
        event.remove(Session, "after_commit", committed)
        event.remove(Session, "before_commit", committing)


def _restart(live):  # noqa: F811
    _status(live, TerminalStatus.PROCESSING)
    live.paste.dispatch_input.side_effect = None
    svc.recover_waits_after_restart()


def _run_dry(live):  # noqa: F811
    """Everything pending is typed, every turn ends and the sweep runs, until nothing is left."""
    for _ in range(6):
        for terminal_id in (W, S, C):
            while get_pending_messages(terminal_id, limit=1):
                _type_next(live, terminal_id)
            _status(live, TerminalStatus.IDLE)
        svc.sweep()


def _raw_waits():
    """Every wait as stored, damaged ones included."""
    with database.SessionLocal() as db:
        return db.execute(
            sql(
                "SELECT caller_id, worker_id, state, delivered_at IS NOT NULL AS started"
                " FROM delegation_edges ORDER BY id"
            )
        ).fetchall()


def _notices(terminal_id):
    """The texts of CAO's notices to it, also when it has a message that cannot be read."""
    query = "SELECT message FROM inbox WHERE receiver_id = :t AND is_system_notice = 1 ORDER BY id"
    with database.SessionLocal() as db:
        return [text for (text,) in db.execute(sql(query), {"t": terminal_id})]


def _all_waits_closed():
    return EdgeState.OPEN.value not in _edge_states()


class TestTheWaitOfAFollowUp:
    @pytest.mark.parametrize(
        "after",
        ["create_inbox_message", "create_delegation_edge", "update_message_status"],
        ids=["stored", "wait opened", "claimed or typed"],
    )
    def test_its_sender_and_the_senders_caller_still_hear(self, busy, after):  # noqa: F811
        _armed(C, S)
        with _stops_after(after):
            _send(S, W, "follow-up")
            _type_next(busy, W)

        _restart(busy)
        _run_dry(busy)

        assert len(_forwards(S)) == 1
        assert len(_forwards(C)) == 1
        assert _all_waits_closed()

    def test_a_worker_still_working_on_it_is_not_reported_early(self, busy):  # noqa: F811
        with _stops_after("update_message_status"):
            _send(S, W, "follow-up")
            _type_next(busy, W)
        _restart(busy)
        svc.sweep()
        assert _inbox(S) == []
        _send(W, S, "answer")
        _run_dry(busy)
        assert [m.message for m in _inbox(S)] == ["answer"]
        assert _all_waits_closed()

    def test_one_that_is_still_waiting_starts_no_wait_yet(self, busy):  # noqa: F811
        _send(S, W, "still waiting")
        _restart(busy)
        (wait,) = list_open_edges_out_of(S)
        assert wait.delivered_at is None

    def test_a_wait_whose_message_was_cleaned_up_starts(self, busy):  # noqa: F811
        message = _send(S, W, "very old")
        with database.SessionLocal() as db:
            db.query(database.InboxModel).filter_by(id=message).delete()
            db.commit()
        _restart(busy)
        _run_dry(busy)
        assert len(_forwards(S)) == 1
        assert _all_waits_closed()

    def test_a_missing_wait_is_opened_only_for_an_untracked_message_to_its_own_worker(
        self, busy, monkeypatch  # noqa: F811
    ):
        tracked = _send(S, W, "tracked")
        create_inbox_message(C, W, "not its worker")
        create_inbox_message(W, S, "to its caller")
        create_inbox_message(S, W, "a notice", is_system_notice=True)
        typed = create_inbox_message(S, W, "typed before").id
        update_message_status(typed, MessageStatus.DELIVERED)
        _restart(busy)
        assert [(e.caller_id, e.message_id) for e in list_open_edges_into(W)] == [(S, tracked)]
        assert list_open_edges_into(S) == []

    def test_a_follow_up_covered_by_a_started_wait_gets_none_of_its_own(self, busy):  # noqa: F811
        _armed(S, W)
        _send(S, W, "covered")
        _restart(busy)
        assert [e.message_id for e in list_open_edges_out_of(S)] == [None]

    @pytest.mark.parametrize("earlier", ["answered", "still waiting"])
    def test_a_wait_that_can_close_without_it_does_not_cover_it(self, busy, earlier):  # noqa: F811
        if earlier == "answered":
            _armed(S, W)
            create_inbox_message(W, S, "an answer, stored but not linked")
        else:
            _send(S, W, "still waiting")
        lost = create_inbox_message(S, W, "follow-up").id
        _restart(busy)
        assert [e.message_id for e in list_open_edges_out_of(S)][1:] == [lost]

    def test_an_answer_to_the_workers_own_question_opens_no_wait(self, busy):  # noqa: F811
        _send(W, S, "a question", expect_reply=True)
        create_inbox_message(S, W, "the answer")
        _restart(busy)
        assert list_open_edges_out_of(S) == []

    def test_an_answer_ends_the_wait_that_a_waiting_follow_up_shares(self, busy):  # noqa: F811
        """Any restart while the follow-up is queued: W has answered, so nobody "went idle"."""
        _armed(C, S)
        _send(S, W, "question")
        _type_next(busy, W)
        _send(S, W, "one more detail")
        _send(W, S, "answer to both")

        _restart(busy)
        _run_dry(busy)

        assert [m.message for m in _inbox(S)] == ["answer to both"]
        assert len(_forwards(C)) == 1
        assert _all_waits_closed()

    @pytest.mark.parametrize(
        "sender, receiver, status, by_cao, opened",
        [
            (W, S, MessageStatus.PENDING, False, False),
            (W, S, MessageStatus.DELIVERED, False, False),
            (W, S, MessageStatus.FAILED, False, True),
            (W, S, MessageStatus.PENDING, True, True),
            (W, C, MessageStatus.PENDING, False, True),
            (C, S, MessageStatus.PENDING, False, True),
        ],
        ids=["waiting", "read", "failed", "a notice", "to another", "from another"],
    )
    def test_only_a_later_message_of_its_worker_answers_it(
        self, busy, sender, receiver, status, by_cao, opened  # noqa: F811
    ):
        """As in the running server, where any later message from W ends S's wait."""
        lost = create_inbox_message(S, W, "follow-up").id
        later = create_inbox_message(sender, receiver, "text", is_system_notice=by_cao).id
        update_message_status(later, status)
        _restart(busy)
        assert [e.message_id for e in list_open_edges_out_of(S)] == ([lost] if opened else [])

    def test_a_later_question_that_failed_does_not_hide_it(self, busy):  # noqa: F811
        lost = create_inbox_message(S, W, "follow-up").id
        question = _send(W, S, "a question", expect_reply=True)
        update_message_status(question, MessageStatus.FAILED)
        _restart(busy)
        assert [e.message_id for e in list_open_edges_out_of(S)] == [lost]
        assert len(_failure_notices(W)) == 1

    def test_an_earlier_message_of_its_worker_does_not_answer_it(self, busy):  # noqa: F811
        create_inbox_message(W, S, "earlier")
        lost = create_inbox_message(S, W, "follow-up").id
        _restart(busy)
        assert [e.message_id for e in list_open_edges_out_of(S)] == [lost]


class TestAPlainRestart:
    """Nothing was cut off, so the restart may change nothing."""

    def test_a_second_answer_is_not_taken_for_a_follow_up(self, busy):  # noqa: F811
        """W asks S twice. S answers the first question in two messages and the second not at all."""
        _send(W, S, "a question", expect_reply=True)
        _type_next(busy, S)
        for text in ("answer", "more of it"):
            _send(S, W, text)
        _type_next(busy, W)
        _restart(busy)
        assert list_open_edges_out_of(S) == []

        _type_next(busy, W)
        _send(W, S, "another question", expect_reply=True)
        _run_dry(busy)
        assert len(_forwards(W)) == 1

    def test_a_follow_up_whose_shared_wait_ended_gets_no_new_one(self, busy):  # noqa: F811
        _armed(S, W)
        _send(S, W, "waiting")
        svc.handle_worker_ended(W, "reached ERROR", may_be_running=True)
        _restart(busy)
        assert list_open_edges_out_of(S) == []
        svc.handle_worker_ended(W, "was deleted")
        assert len(_ended(S)) == 1

    @pytest.mark.parametrize(
        "caller, worker, after",
        [(S, W, False), (W, S, False), (S, C, True), (C, W, True)],
        ids=["ended before", "answered before", "sender and another", "receiver and another"],
    )
    def test_other_waits_that_ended_do_not_hide_a_lost_one(
        self, busy, caller, worker, after  # noqa: F811
    ):
        other = svc.create_delegation_edge(caller, worker, EdgeSource.SEND_MESSAGE)
        if not after:
            database.close_delegation_edge(other.id, EdgeState.REPLIED)
        lost = create_inbox_message(S, W, "follow-up").id
        if after:
            database.close_delegation_edge(other.id, EdgeState.REPLIED)
        _restart(busy)
        assert [e.message_id for e in list_open_edges_out_of(S)] == [lost]

    def test_the_wait_of_a_failed_message_with_a_reply_on_its_way(self, busy):  # noqa: F811
        _send(S, W, "follow-up")
        _send(W, S, "written before it arrived")
        _fail_next(busy, W)
        before = [vars(e) for e in list_open_edges_out_of(S)]
        assert len(before) == len(_failure_notices(S)) == 1
        _restart(busy)
        assert [vars(e) for e in list_open_edges_out_of(S)] == before

    def test_a_failure_the_senders_own_call_returned_is_not_repeated(self, busy):  # noqa: F811
        """W wrote while the message was being typed, so its reply keeps the wait."""
        message = _send(S, W, "follow-up")
        _send(W, S, "written before it arrived")
        busy.paste.dispatch_input.side_effect = RuntimeError("lost while typing")
        _status(busy, TerminalStatus.IDLE)
        _attempt(W, report_to_sender=message)
        busy.paste.dispatch_input.side_effect = None
        assert len(list_open_edges_out_of(S)) == 1

        _restart(busy)
        assert _failure_notices(S) == []
        _fail_next(busy, S)
        assert _all_waits_closed()
        assert _forwards(S) == []


class TestAReply:
    @pytest.mark.parametrize(
        "after, nth",
        [("create_inbox_message", 1), ("mark_reply_in_flight", 1), ("mark_reply_in_flight", 2)],
        ids=["stored", "one of two waits linked", "both linked"],
    )
    def test_it_is_not_reported_as_silence(self, busy, after, nth):  # noqa: F811
        for text in ("first", "second"):
            _send(S, W, text)
        for _ in range(2):
            _type_next(busy, W, worked=False)
        with _stops_after(after, nth):
            _send(W, S, "answer")

        _restart(busy)
        assert _stop(busy, W) == 0
        _run_dry(busy)

        assert [m.message for m in _inbox(S)] == ["answer"]
        assert _all_waits_closed()

    def test_one_delivered_before_it_was_linked_ends_the_wait(self, busy):  # noqa: F811
        _armed(S, W)
        create_inbox_message(W, S, "answer")
        _type_next(busy, S)
        _restart(busy)
        _run_dry(busy)
        assert [m.message for m in _inbox(S)] == ["answer"]
        assert _all_waits_closed()

    @pytest.mark.parametrize("what", ["older", "failed", "a notice", "from another worker"])
    def test_only_a_later_reply_of_this_worker_is_linked(self, busy, what):  # noqa: F811
        sender = C if what == "from another worker" else W
        send = lambda: create_inbox_message(  # noqa: E731
            sender, S, "text", is_system_notice=what == "a notice"
        ).id
        if what == "older":
            send()
        _armed(S, W)
        if what != "older":
            message = send()
            if what == "failed":
                update_message_status(message, MessageStatus.FAILED)
        _restart(busy)
        assert [e.reply_message_id for e in list_open_edges_out_of(S)] == [None]
        assert _inbox(W) == [], "it may know of the failure from its own call"

    def test_a_newer_reply_replaces_an_older_one_on_every_wait(self, busy):  # noqa: F811
        """The server stops between the two waits, and then the older reply fails."""
        for text in ("first", "second"):
            _send(S, W, text)
        _send(W, S, "older")
        with _stops_after("mark_reply_in_flight"):
            _send(W, S, "newer")
        _restart(busy)
        _fail_next(busy, S)
        _run_dry(busy)
        assert _forwards(S) == []
        assert _all_waits_closed()

    def test_the_newest_reply_is_linked(self, busy):  # noqa: F811
        """As in the running server, where the latest reply decides."""
        _armed(S, W)
        create_inbox_message(W, S, "one")
        newest = create_inbox_message(W, S, "two").id
        _restart(busy)
        assert [e.reply_message_id for e in list_open_edges_out_of(S)] == [newest]
        latest = create_inbox_message(W, S, "three").id
        _restart(busy)
        assert [e.reply_message_id for e in list_open_edges_out_of(S)] == [latest]


class TestAFailure:
    @pytest.mark.parametrize("error", [None, "not sent"], ids=["while typing", "third try"])
    def test_a_failed_follow_up_is_reported_once(self, busy, error):  # noqa: F811
        _armed(C, S)
        message = _send(S, W, "follow-up")
        for _ in range(2 if error else 0):
            _fail_next(busy, W, _not_sent(error))
        with _stops_after("update_message_status", 2):
            _fail_next(busy, W, _not_sent(error) if error else None)

        for _ in range(2):
            _restart(busy)
        _run_dry(busy)

        (notice,) = _inbox(S)
        assert f"Your message {message} to worker {W}" in notice.message
        assert "may not have been delivered" in notice.message
        assert (error or "lost while typing") in notice.message
        assert len(_forwards(C)) == 1
        assert _all_waits_closed()

    @pytest.mark.parametrize(
        "after, nth", [("update_message_status", 2), ("create_inbox_message", 1)]
    )
    def test_one_that_fails_after_the_worker_wrote_again(self, busy, after, nth):  # noqa: F811
        """The reply on its way keeps the wait; the failure is still reported, once."""
        message = _send(S, W, "follow-up")
        _send(W, S, "written before it arrived")
        with _stops_after(after, nth):
            _fail_next(busy, W)

        for _ in range(2):
            _restart(busy)
        _run_dry(busy)

        assert [f"Your message {message} " in m.message for m in _failure_notices(S)] == [True]
        assert _forwards(S) == []
        assert _all_waits_closed()

    def test_one_whose_notice_was_not_stored_yet(self, busy, monkeypatch):  # noqa: F811
        """As above, but the server stops just before it stores the notice, not just after a commit."""
        message = _send(S, W, "follow-up")
        _send(W, S, "written before it arrived")
        with monkeypatch.context() as patch, pytest.raises(ServerStopped):
            patch.setattr(svc, "create_inbox_message", MagicMock(side_effect=ServerStopped))
            _fail_next(busy, W)
        busy.paste.dispatch_input.side_effect = None

        _restart(busy)

        assert [f"Your message {message} " in m.message for m in _failure_notices(S)] == [True]

    @pytest.mark.parametrize(
        "after, nth",
        [("update_message_status", 2), ("create_inbox_message", 1), ("clear_reply_in_flight", 1)],
        ids=["failed", "worker told", "unlinked"],
    )
    def test_a_failed_reply_is_reported_once_to_the_worker(self, busy, after, nth):  # noqa: F811
        _armed(S, W)
        message = _send(W, S, "answer")
        with _stops_after(after, nth):
            _fail_next(busy, S)

        for _ in range(2):
            _restart(busy)
        _run_dry(busy)

        assert [f"Your message {message} " in m.message for m in _failure_notices(W)] == [True]
        assert len(_forwards(S)) == 1, "W read that and stopped"
        assert _all_waits_closed()

    @pytest.mark.parametrize(
        "after, nth",
        [("update_message_status", 2), ("create_inbox_message", 1), ("clear_reply_in_flight", 1)],
        ids=["failed", "worker told", "unlinked"],
    )
    def test_a_follow_up_and_then_the_reply_fail(self, busy, after, nth):  # noqa: F811
        """S was told about its follow-up, and only W's message still kept the wait open."""
        _armed(C, S)
        message = _send(S, W, "follow-up")
        _send(W, S, "written before it arrived")
        _fail_next(busy, W)
        with _stops_after(after, nth):
            _fail_next(busy, S)

        for _ in range(2):
            _restart(busy)
        _run_dry(busy)

        assert [f"Your message {message} " in m.message for m in _failure_notices(S)] == [True]
        assert len(_failure_notices(W)) == 1
        assert _forwards(S) == []
        assert len(_forwards(C)) == 1
        assert _all_waits_closed()

    def test_a_failed_reply_is_not_replaced_by_an_older_one(self, busy):  # noqa: F811
        """It stops while typing the older one, and before W hears that the newer one failed."""
        _armed(S, W)
        _send(W, S, "older")
        message = _send(W, S, "newer")
        with _stops_after("update_message_status"):
            _type_next(busy, S)
        _restart(busy)
        with _stops_after("update_message_status", 2):
            _fail_next(busy, S)
        _restart(busy)
        assert [f"Your message {message} " in m.message for m in _failure_notices(W)] == [True]
        _run_dry(busy)
        assert _all_waits_closed()

    def test_a_failure_whose_wait_has_closed_is_not_reported(self, busy):  # noqa: F811
        """The sender had it from its own send_message."""
        message = _send(S, W, "follow-up")
        update_message_status(message, MessageStatus.FAILED)
        (wait,) = list_open_edges_out_of(S)
        database.close_delegation_edge(wait.id, EdgeState.WORKER_ENDED)
        _restart(busy)
        assert _inbox(S) == []

    def test_a_failed_reply_does_not_split_the_notice_of_two_waits(self, busy):  # noqa: F811
        """W stops before the first sweep: the wait R answered closes with the other one."""
        _armed(S, W)
        _send(W, S, "answer")
        _send(S, W, "follow-up")
        _type_next(busy, W)
        with _stops_after("create_inbox_message"):
            _fail_next(busy, S)

        _restart(busy)
        _type_next(busy, W)
        assert _stop(busy, W) == 1
        svc.sweep()  # S has not read the notice yet
        _run_dry(busy)

        assert len(_forwards(S)) == 1
        assert _all_waits_closed()

    @pytest.mark.parametrize("after", ["update_message_status", "clear_reply_in_flight"])
    def test_the_text_of_an_ended_workers_reply_still_arrives(self, busy, after):  # noqa: F811
        _armed(S, W)
        _send(W, S, "the final answer")
        svc.handle_worker_ended(W, "was deleted")
        database.delete_terminal(W, end_reason="deleted")
        with _stops_after(after, 2 if after == "update_message_status" else 1):
            _fail_next(busy, S)

        for _ in range(2):
            _restart(busy)
            assert len(_failure_notices(S)) == 1
        _run_dry(busy)

        (notice,) = _failure_notices(S)
        assert "the final answer" in notice.message
        assert _ended(S) == []
        assert _all_waits_closed()

    @pytest.mark.parametrize("by_cao", [True, False], ids=["about another", "written by a peer"])
    def test_only_caos_own_notice_about_it_counts_as_told(self, busy, by_cao):  # noqa: F811
        message = _send(S, W, "follow-up")
        named = f"{message}0" if by_cao else message
        text = f"[CAO delivery failed] Your message {named} to worker {W} was not delivered"
        create_inbox_message(W, S, text, is_system_notice=by_cao)
        update_message_status(message, MessageStatus.FAILED)

        _restart(busy)

        notices = [m.message for m in _inbox(S) if m.is_system_notice]
        assert sum(f"Your message {message} " in text for text in notices) == 1

    def test_an_old_failure_without_a_wait_is_not_reported(self, busy):  # noqa: F811
        old = create_inbox_message(C, W, "old").id
        update_message_status(old, MessageStatus.FAILED)
        _restart(busy)
        assert _inbox(C) == []


class TestClosing:
    @pytest.mark.parametrize("end", ["idle", "ended"])
    def test_both_waits_close_with_the_one_notice(self, busy, end):  # noqa: F811
        _armed(C, W)
        for text in ("first", "second"):
            _send(S, W, text)
        for _ in range(2):
            _type_next(busy, W, worked=False)
        with _stops_after("close_delegation_edge_with_message", 2):
            if end == "idle":
                _stop(busy, W)
            else:
                svc.handle_worker_ended(W, "reached ERROR", may_be_running=True)

        _restart(busy)
        _run_dry(busy)

        assert len(_forwards(S) + _ended(S)) == 1
        assert len(_forwards(C) + _ended(C)) == 1
        assert _all_waits_closed()

    def test_a_worker_removed_before_its_waits_closed(self, busy):  # noqa: F811
        """Session teardown deletes the row first."""
        _armed(S, W)
        _armed(C, S)
        _armed(W, C)
        database.delete_terminal(W, end_reason="deleted")

        for _ in range(2):
            _restart(busy)

        assert len(_ended(S)) == 1
        assert [e.worker_id for e in list_open_edges_out_of(S)] == []
        assert [e.worker_id for e in list_open_edges_out_of(C)] == [S], "S is still there"
        assert list_open_edges_out_of(W) == []


class TestAnEndedWorker:
    def test_a_message_that_failed_before_is_the_one_notice(self, busy):  # noqa: F811
        """S must learn that its message never arrived, not only that W is gone."""
        message = _send(S, W, "follow-up")
        update_message_status(message, MessageStatus.FAILED)
        with _stops_after("delete_terminal"):
            database.delete_terminal(W, end_reason="deleted")
        _restart(busy)
        (notice,) = _inbox(S)
        assert f"Your message {message} to worker {W}" in notice.message
        assert _all_waits_closed()

    def test_a_wait_that_closed_earlier_does_not_hide_the_open_one(self, busy):  # noqa: F811
        _armed(S, W)
        _stop(busy, W)
        _armed(S, W)
        with _stops_after("delete_terminal"):
            database.delete_terminal(W, end_reason="deleted")
        _restart(busy)
        assert len(_ended(S)) == 1
        assert _all_waits_closed()

    def test_a_reply_on_its_way_does_not_keep_the_next_wait(self, busy):  # noqa: F811
        """W answered, S asked again, and W is gone: S gets the answer and one notice."""
        _armed(S, W)
        _send(W, S, "answer")
        _send(S, W, "one more")
        with _stops_after("delete_terminal"):
            database.delete_terminal(W, end_reason="deleted")
        _restart(busy)
        assert [(e.worker_id, e.state) for e in _raw_waits()] == [(W, "open"), (W, "worker_ended")]
        _run_dry(busy)
        assert len([m for m in _inbox(S) if m.is_system_notice]) == 1
        assert _all_waits_closed()

    @pytest.mark.parametrize("worker_gone", [False, True])
    def test_the_wait_of_a_caller_on_another_node_is_kept(self, busy, worker_gone):  # noqa: F811
        """A remote caller has no row here either, but it is not known to be gone."""
        _armed("feed0001", W)
        _armed(W if worker_gone else S, C)
        if worker_gone:
            database.delete_terminal(W, end_reason="deleted")
        _restart(busy)
        closed = "worker_ended" if worker_gone else "open"
        assert [e.state for e in _raw_waits()] == [closed, closed]


_FAILED = json.dumps({"state": "failed"})


class TestTheFirstTask:
    @pytest.fixture
    def task(self, busy):  # noqa: F811
        def in_state(state, **extra):
            svc.create_delegation_edge(S, W, EdgeSource.ASSIGN)
            with database.SessionLocal() as db:
                row = db.query(database.TerminalModel).filter_by(id=W).one()
                row.initial_delivery_json = json.dumps({"state": state, **extra})
                db.commit()

        return in_state

    def test_delivered(self, busy, task):  # noqa: F811
        _armed(C, S)
        task("delivered")
        _restart(busy)
        _run_dry(busy)
        assert len(_forwards(S)) == len(_forwards(C)) == 1
        assert _all_waits_closed()

    def test_failed(self, busy, task):  # noqa: F811
        task("failed")
        for _ in range(2):
            _restart(busy)
        (notice,) = _failure_notices(S)
        assert "before the task for worker" in notice.message
        assert _all_waits_closed()

    def test_failed_after_the_task_was_typed(self, busy, task):  # noqa: F811
        """The server stopped after storing a post-dispatch failure and before telling S.

        The task went into the worker once (a refused re-send, for example), so
        the notice must not suggest it may never have arrived: S would send it
        a second time (#882).
        """
        task("failed", kind="waiting_user_answer", typed=True)
        for _ in range(2):
            _restart(busy)
        (notice,) = _failure_notices(S)
        assert f"the task for worker {W}" in notice.message
        assert "into the worker's pane at least once" in notice.message
        assert "its delivery and effect are not confirmed" in notice.message
        assert "typed into the worker once" not in notice.message
        assert "Check the worker's terminal before you send the task again" in notice.message
        assert "may never have received" not in notice.message
        assert "before the task for worker" not in notice.message
        assert _all_waits_closed()

    def test_failed_before_the_task_was_typed(self, busy, task):  # noqa: F811
        """A first send that was refused keeps today's notice."""
        task("failed", kind="waiting_user_answer")
        _restart(busy)
        (notice,) = _failure_notices(S)
        assert notice.message == (
            f"[CAO delivery failed] cao-server restarted before the task for worker {W} "
            "(profile forge) was delivered. Check the worker's terminal; "
            "it may never have received the task."
        )
        assert "typed into the worker" not in notice.message
        assert _all_waits_closed()

    @staticmethod
    def _first_task_fails(failure):
        """Run the real deferred init and ``dispatch_input`` for W's first task.

        Only the pane, the status monitor, the provider and the memory service
        are replaced. ``failure`` makes one step fail; the server then stops
        before S is told (the notice is the last thing the failure path writes).
        """
        from unittest.mock import AsyncMock, patch

        from cli_agent_orchestrator.backends.base import InputNotSentError

        provider = MagicMock()
        provider.initialize = AsyncMock(return_value=True)
        provider.shell_baseline = "bash"
        provider.runtime_variant = None
        provider.paste_enter_count = 1
        provider.paste_submit_delay = 0.0
        provider.blocks_orchestrated_input_while_waiting_user_answer = True
        provider.requires_execution_evidence = False
        provider.assume_processing_on_dispatch = False
        monitor = MagicMock()
        monitor.get_status.return_value = TerminalStatus.IDLE
        monitor.output_generation.return_value = 0
        backend = MagicMock()
        backend.supports_event_inbox.return_value = False
        backend.get_pane_current_command.return_value = "claude"
        backend.get_history.return_value = ""
        late_step = MagicMock()
        if failure == "after the pane write":
            late_step.side_effect = RuntimeError("late bookkeeping failed")
        else:
            backend.send_keys.side_effect = InputNotSentError("nothing was written")

        def stop(*_args, **_kwargs):
            raise ServerStopped

        with (
            patch.object(terminal_service, "status_monitor", monitor),
            patch.object(terminal_service, "provider_manager") as manager,
            patch("cli_agent_orchestrator.backends.registry._backend", backend),
            patch.object(terminal_service, "MemoryService") as memory,
            patch("cli_agent_orchestrator.services.memory_briefing.discard_briefing_block"),
            patch.object(terminal_service, "update_last_active", late_step),
            patch.object(terminal_service, "_notify_caller_of_deferred_failure", stop),
        ):
            manager.get_provider.return_value = provider
            memory.return_value.get_curated_memory_context.return_value = ""

            async def run():
                task = terminal_service._schedule_deferred_init(
                    provider, W, "the task", None, None, delete_on_failure=False
                )
                await task

            with pytest.raises(ServerStopped):
                asyncio.run(run())
        return backend

    def _stored_first_task(self):
        with database.SessionLocal() as db:
            row = db.query(database.TerminalModel).filter_by(id=W).one()
            return json.loads(row.initial_delivery_json)

    def test_failed_after_the_pane_write_of_the_first_send(self, busy, task):  # noqa: F811
        """The write went through and a later step of ``dispatch_input`` raised.

        The text may be in the worker's pane, so the row must say so and the
        restart notice must say to check before sending again (#882).
        """
        task("pending")
        backend = self._first_task_fails("after the pane write")
        assert backend.send_keys.call_count == 1
        stored = self._stored_first_task()
        assert stored["state"] == "failed"
        assert stored["typed"] is True

        _restart(busy)

        (notice,) = _failure_notices(S)
        assert "may have been typed" in notice.message
        assert "into the worker's pane at least once" in notice.message
        assert "its delivery and effect are not confirmed" in notice.message
        assert "Check the worker's terminal before you send the task again" in notice.message
        assert "may never have received" not in notice.message
        assert _all_waits_closed()

    def test_failed_before_anything_was_written(self, busy, task):  # noqa: F811
        """The backend proved nothing was written: today's notice stands."""
        task("pending")
        self._first_task_fails("before the pane write")
        stored = self._stored_first_task()
        assert stored["state"] == "failed"
        assert "typed" not in stored

        _restart(busy)

        (notice,) = _failure_notices(S)
        assert "it may never have received the task" in notice.message
        assert "typed" not in notice.message
        assert _all_waits_closed()

    @staticmethod
    def _damage_first_task_record(value):
        with database.SessionLocal() as db:
            row = db.query(database.TerminalModel).filter_by(id=W).one()
            row.initial_delivery_json = value
            db.commit()

    @pytest.mark.parametrize(
        "value", ['"failed"', "[1, 2]", "42"], ids=["a string", "a list", "a number"]
    )
    def test_a_first_task_record_that_is_not_an_object(self, busy, value, caplog):  # noqa: F811
        """A damaged record of an accepted first task cannot say whether it was typed.

        So the wait is closed with the notice that says to check the worker's
        terminal before sending again, not the one that says it may never have
        arrived (#882). It used to raise in ``_first_task_state``, and the
        recovery skipped the wait with an AttributeError.
        """
        svc.create_delegation_edge(S, W, EdgeSource.ASSIGN)
        self._damage_first_task_record(value)
        with caplog.at_level("WARNING"):
            for _ in range(2):
                _restart(busy)
        assert "restart recovery skipped" not in caplog.text
        (notice,) = _failure_notices(S)
        assert "may have been typed" in notice.message
        assert "into the worker's pane at least once" in notice.message
        assert "Check the worker's terminal before you send the task again" in notice.message
        assert "may never have received" not in notice.message
        assert _all_waits_closed()

    @pytest.mark.parametrize(
        "value", ['"failed"', "[1, 2]", "42"], ids=["a string", "a list", "a number"]
    )
    def test_a_damaged_record_does_not_break_the_follow_up_check(self, busy, value):  # noqa: F811
        """``hides_a_cut_off_task`` reads the same record (#2015) and must not raise on it.

        A raise there fails the repeated create. A damaged record is not a cut-off
        first task, so a follow-up's wait does not hide one.
        """
        edge = svc.create_delegation_edge(S, W, EdgeSource.SEND_MESSAGE)
        self._damage_first_task_record(value)
        assert svc.hides_a_cut_off_task(edge) is False

    @pytest.mark.parametrize("started", ["delivered_at", "message_id"])
    def test_a_damaged_record_leaves_a_wait_that_started_alone(self, busy, started):  # noqa: F811
        """Only a first task that is still unconfirmed is reported."""
        if started == "delivered_at":
            svc.create_delegation_edge(S, W, EdgeSource.ASSIGN)
            database.mark_assign_edges_delivered(W)
        else:
            _send(S, W, "follow-up", expect_reply=True)
        self._damage_first_task_record("[1, 2]")
        (edge,) = list_open_edges_out_of(S)
        assert svc._first_task_state(edge) is None
        _restart(busy)
        assert _failure_notices(S) == []
        assert len(list_open_edges_out_of(S)) == 1

    def test_no_first_task_record_is_not_reported(self, busy):  # noqa: F811
        """None is no first task: nothing to report, as before."""
        svc.create_delegation_edge(S, W, EdgeSource.ASSIGN)
        self._damage_first_task_record(None)
        _restart(busy)
        assert _failure_notices(S) == []
        assert len(list_open_edges_out_of(S)) == 1

    def test_failed_and_already_reported(self, busy, task):  # noqa: F811
        task("failed")
        create_inbox_message(W, S, "its start failed", is_system_notice=True)
        _restart(busy)
        assert len(_inbox(S)) == 1
        assert _all_waits_closed()

    @pytest.mark.parametrize(
        "text",
        [f"Worker {W} is waiting on an interactive prompt; the task was not delivered.", "429"],
        ids=["a prompt", "the provider's own words"],
    )
    def test_failed_and_reported_just_before_the_stop(self, busy, task, text):  # noqa: F811
        task("failed")
        # The notice and the close of the caller's waits are one commit, so the
        # stop lands right after that commit: the caller has been told, and no
        # wait is left for the restart to notice a second time.
        with _stops_after("close_delegation_edge_with_message"):
            terminal_service._notify_caller_of_deferred_failure(W, text, None, False)
        _restart(busy)
        assert _notices(S) == [text]
        assert _all_waits_closed()

    @pytest.mark.parametrize("other", ["a failed follow-up", "a stop after a follow-up"])
    def test_failed_after_a_notice_about_something_else(self, busy, task, other):  # noqa: F811
        """That notice names another message, so S still has to hear about its task."""
        if other == "a failed follow-up":
            task("pending")
            _send(S, W, "follow-up")
            _fail_next(busy, W)
        else:
            _armed(S, W)
            assert _stop(busy, W) == 1
            task("pending")
        assert len(_notices(S)) == 1
        with database.SessionLocal() as db:
            db.execute(sql("UPDATE terminals SET initial_delivery = :s"), {"s": _FAILED})
            db.commit()

        for _ in range(2):
            _restart(busy)

        _, *later = _notices(S)
        assert len(later) == 1 and "before the task for worker" in later[0]
        assert _all_waits_closed()

    @pytest.mark.parametrize(
        "sender, receiver, by_cao", [(C, S, True), (W, C, True), (W, S, False)]
    )
    def test_failed_with_only_other_messages_around(
        self, busy, task, sender, receiver, by_cao  # noqa: F811
    ):
        create_inbox_message(sender, receiver, "something else", is_system_notice=by_cao)
        task("failed")
        _restart(busy)
        assert len(_failure_notices(S)) == 1
        assert _all_waits_closed()

    def test_a_wait_that_started_is_kept(self, busy, task):  # noqa: F811
        task("failed")
        database.mark_assign_edges_delivered(W)
        create_inbox_message(W, S, "a notice", is_system_notice=True)
        _restart(busy)
        assert len(list_open_edges_out_of(S)) == 1

    def test_the_recovery_itself_is_interrupted(self, busy, monkeypatch, task):  # noqa: F811
        monkeypatch.setattr(terminal_service, "initial_delivery_pending", lambda _t: False)
        task("pending")
        with _stops_after("update_terminal_initial_delivery"):
            asyncio.run(terminal_service.recover_interrupted_initial_deliveries())
        asyncio.run(terminal_service.recover_interrupted_initial_deliveries())
        _restart(busy)
        assert len(_failure_notices(S)) == 1
        assert _all_waits_closed()

    @pytest.mark.parametrize("state", ["pending", None])
    def test_one_not_settled_yet_keeps_its_wait(self, busy, task, state):  # noqa: F811
        task(state)
        _restart(busy)
        assert _inbox(S) == []
        assert [e.delivered_at for e in list_open_edges_out_of(S)] == [None]


class TestTheStartupStep:
    def test_a_wait_in_good_order_is_left_alone(self, busy):  # noqa: F811
        _armed(C, S)
        _send(S, W, "started")
        _type_next(busy, W)
        _send(W, S, "its answer")
        _send(S, W, "waiting")
        before = [vars(e) for e in list_open_edges_into(W) + list_open_edges_into(S)]
        _restart(busy)
        assert [vars(e) for e in list_open_edges_into(W) + list_open_edges_into(S)] == before
        assert len(_typed(busy)) == 1

    def test_one_failing_step_does_not_stop_the_others(
        self, busy, monkeypatch, caplog
    ):  # noqa: F811
        with _stops_after("update_message_status"):
            _send(S, W, "typed")
            _type_next(busy, W)
        failed = _send(C, S, "failed")
        update_message_status(failed, MessageStatus.FAILED)

        def broken():
            raise RuntimeError("its text")

        monkeypatch.setattr(svc, "list_untracked_messages", broken)
        _restart(busy)
        assert all(e.delivered_at for e in list_open_edges_out_of(S))
        assert len(_failure_notices(C)) == 1
        assert "RuntimeError" in caplog.text
        assert "its text" not in caplog.text

    @pytest.mark.parametrize("own", ["idle", "ended", "failed"])
    @pytest.mark.parametrize(
        "damage",
        [
            "UPDATE delegation_edges SET source = 'newer' WHERE id = 1",
            "UPDATE delegation_edges SET created_at = NULL WHERE id = 1",
            "UPDATE delegation_edges SET created_at = 'half' WHERE id = 1",
            "UPDATE inbox SET status = 'newer' WHERE id = 1",
            "UPDATE inbox SET status = 'failed', created_at = 'half' WHERE id = 1",
            "UPDATE inbox SET status = 'pending', created_at = 'half' WHERE id = 1",
            "UPDATE terminals SET metadata = '{\"half' WHERE id = 'dddd0004'",
            "UPDATE terminals SET initial_delivery = '{\"half' WHERE id = 'dddd0004'",
        ],
    )
    def test_a_damaged_row_stops_only_its_own_repair(self, busy, damage, own):  # noqa: F811
        """The damaged wait is the first one, and C waits for the same worker as S."""
        database.create_terminal("dddd0004", "cao-s", "d", "claude_code", caller_id=S)
        for caller in (S, C):
            broken = create_inbox_message(caller, "dddd0004", "secret text").id
            svc.create_delegation_edge(
                caller, "dddd0004", EdgeSource.SEND_MESSAGE, message_id=broken
            )
            update_message_status(broken, MessageStatus.DELIVERED)
        for caller in (S, C):
            sent = _send(caller, W, "follow-up", expect_reply=True)
            update_message_status(
                sent, MessageStatus.FAILED if own == "failed" else MessageStatus.DELIVERED
            )
        if own == "ended":
            database.delete_terminal(W, end_reason="deleted")
        with database.SessionLocal() as db:
            db.execute(sql(damage))
            db.commit()

        _restart(busy)

        waits = [e for e in _raw_waits() if e.worker_id == W]
        if own == "idle":
            assert [e.state for e in waits] == ["open"] * 2
            assert all(e.started for e in waits)
        else:
            assert [e.state for e in waits] == ["worker_ended"] * 2
        assert all(e.started for e in _raw_waits() if e.caller_id == C and e.worker_id != W)

    @pytest.mark.parametrize("part", ["message", "stored reply", "linked reply"])
    @pytest.mark.parametrize(
        "damage",
        [
            "status = 'newer'",
            "created_at = NULL, status = 'delivered'",
            "created_at = 'half', status = 'failed'",
        ],
    )
    def test_nobody_waits_for_good_for_a_message_it_cannot_read(
        self, busy, caplog, part, damage  # noqa: F811
    ):
        if part == "message":
            message = _send(S, W, "secret text")
        else:
            _armed(S, W)
            store = _send if part == "linked reply" else lambda *a: create_inbox_message(*a).id
            message = store(W, S, "secret text")
        with database.SessionLocal() as db:
            db.execute(sql(f"UPDATE inbox SET {damage}"))
            db.commit()

        _restart(busy)
        assert _stop(busy, W) == 1

        assert _all_waits_closed()
        named = [r for r in caplog.messages if str([message]) in r]
        assert len(named) == 1
        assert "secret" not in caplog.text

    @pytest.mark.parametrize("told", [True, False], ids=["sender told", "not told yet"])
    def test_a_reply_it_cannot_read_does_not_hide_a_failed_follow_up(
        self, busy, told
    ):  # noqa: F811
        message = _send(S, W, "follow-up")
        reply = _send(W, S, "progress")
        if told:
            _fail_next(busy, W)
        else:
            update_message_status(message, MessageStatus.FAILED)
        with database.SessionLocal() as db:
            db.execute(sql("UPDATE inbox SET status = 'newer' WHERE id = :i"), {"i": reply})
            db.commit()

        for _ in range(2):
            _restart(busy)
        _run_dry(busy)

        first, *rest = _notices(S)
        assert first.startswith("[CAO delivery failed]") and f"message {message} " in first
        assert [n.split("]")[0] for n in rest] == (["[CAO auto-forward"] if told else [])
        assert _all_waits_closed()

    def test_a_reply_it_cannot_read_does_not_hide_the_end_of_its_worker(self, busy):  # noqa: F811
        _send(S, W, "follow-up")
        reply = _send(W, S, "progress")
        _fail_next(busy, W)
        with database.SessionLocal() as db:
            db.execute(sql("UPDATE inbox SET status = 'newer' WHERE id = :i"), {"i": reply})
            db.commit()
        database.delete_terminal(W, end_reason="deleted")
        _restart(busy)
        assert [n.split("]")[0] for n in _notices(S)] == [
            "[CAO delivery failed",
            "[CAO worker ended",
        ]
        assert _all_waits_closed()

    def test_a_wait_with_an_unknown_state_is_named(self, busy, caplog):  # noqa: F811
        _send(S, W, "secret text")
        _armed(C, W)
        database.close_delegation_edge(list_open_edges_out_of(C)[0].id, EdgeState.REPLIED)
        with database.SessionLocal() as db:
            db.execute(sql("UPDATE delegation_edges SET state = 'newer' WHERE id = 1"))
            db.commit()
        _restart(busy)
        assert "delegation_edges row 1" in caplog.text
        assert "delegation_edges row 2" not in caplog.text
        assert "secret" not in caplog.text
        assert [w.state for w in _raw_waits()] == ["newer", "replied"]

    @pytest.mark.parametrize("left", ["task failed", "reply failed", "follow-up"])
    def test_a_damaged_wait_beside_it_changes_nothing(self, busy, left):  # noqa: F811
        """The damaged wait is on the same worker, or on the sender itself."""
        if left == "follow-up":
            _armed(C, S)
            create_inbox_message(S, W, "follow-up")
        for caller in (C, S) if left != "follow-up" else ():
            svc.create_delegation_edge(caller, W, EdgeSource.ASSIGN)
        if left == "reply failed":
            database.mark_assign_edges_delivered(W)
            update_message_status(_send(W, S, "the final answer"), MessageStatus.FAILED)
            with _stops_after("delete_terminal"):
                database.delete_terminal(W, end_reason="deleted")
        with database.SessionLocal() as db:
            db.execute(sql("UPDATE delegation_edges SET created_at = 'half' WHERE id = 1"))
            if left == "task failed":
                state = json.dumps({"state": "failed"})
                db.execute(sql("UPDATE terminals SET initial_delivery = :s"), {"s": state})
            db.commit()

        _restart(busy)

        if left == "follow-up":
            assert len(list_open_edges_out_of(S)) == 1
        else:
            (notice,) = [m for m in _inbox(S) if m.is_system_notice]
            assert ("the final answer" in notice.message) == (left == "reply failed")
            assert [e.state for e in _raw_waits() if e.caller_id == S] == ["worker_ended"]

    def test_a_damaged_row_is_named_by_its_id_only(self, busy, caplog):  # noqa: F811
        _send(S, W, "secret text")
        lost = create_inbox_message(C, S, "secret too").id
        with database.SessionLocal() as db:
            db.execute(sql("UPDATE delegation_edges SET source = 'secret'"))
            db.execute(sql("UPDATE inbox SET created_at = 'secret' WHERE id = :i"), {"i": lost})
            db.commit()
        _restart(busy)
        assert "delegation_edges row 1" in caplog.text
        assert f"inbox row {lost}" in caplog.text
        assert "secret" not in caplog.text

    def test_a_link_it_cannot_remove_stops_nothing_else(self, busy, monkeypatch):  # noqa: F811
        unread = _send(C, S, "a status it does not know")
        with _stops_after("update_message_status"):
            _send(S, W, "follow-up")
            _type_next(busy, W)
        with database.SessionLocal() as db:
            db.execute(sql("UPDATE inbox SET status = 'newer' WHERE id = :i"), {"i": unread})
            db.commit()

        with monkeypatch.context() as patch:
            broken = MagicMock(side_effect=RuntimeError("database is locked"))
            patch.setattr(svc, "clear_reply_in_flight", broken)
            _restart(busy)
        broken.assert_called_once_with([unread], keep_open=True)

        assert _stop(busy, W) == 1
        assert list_open_edges_out_of(S) == []

    def test_the_wait_it_cannot_report_is_named(self, busy, monkeypatch, caplog):  # noqa: F811
        first, second = _send(S, W, "secret text"), _send(C, S, "other")
        for message in (first, second):
            update_message_status(message, MessageStatus.FAILED)
        real = svc.handle_messages_failed

        def fails_once(receiver, messages, *args, **kwargs):
            if messages[0].id == first:
                raise ValueError(messages[0].message)
            real(receiver, messages, *args, **kwargs)

        monkeypatch.setattr(svc, "handle_messages_failed", fails_once)
        _restart(busy)
        assert len(_failure_notices(C)) == 1
        assert f"message {first}" in caplog.text
        assert "secret" not in caplog.text

    def test_it_does_not_read_wait_by_wait(self, busy):  # noqa: F811
        """A thousand waits in good order must not hold up the start."""

        def statements(waits):
            for i in range(waits):
                message = create_inbox_message(S, W, f"typed {i}").id
                svc.create_delegation_edge(S, W, EdgeSource.SEND_MESSAGE, message_id=message)
            with database.SessionLocal() as db:
                db.execute(sql("UPDATE inbox SET status = 'delivered'"))
                db.commit()
            seen = []
            listener = lambda *args: seen.append(args[2])  # noqa: E731
            engine = database.SessionLocal.kw["bind"]
            event.listen(engine, "before_cursor_execute", listener)
            try:
                _restart(busy)
            finally:
                event.remove(engine, "before_cursor_execute", listener)
            assert all(e.started for e in _raw_waits())
            return len(seen)

        assert statements(3) == statements(30)

    @pytest.mark.parametrize("left", ["failed", "ended"])
    def test_its_notices_go_out_with_the_plugin_registry(self, busy, left):  # noqa: F811
        registry = object()
        message = _send(S, W, "follow-up")
        if left == "failed":
            update_message_status(message, MessageStatus.FAILED)
        else:
            database.delete_terminal(W, end_reason="deleted")
        _status(busy, TerminalStatus.PROCESSING)
        svc.recover_waits_after_restart(registry)
        assert busy.delivered == [(S, W, registry)]


@contextmanager
def _right_before(at, run, times=1):
    """Another process runs ``run`` right before the first ``times`` reads that ``at`` picks.

    A lock it takes makes that read fail at once, and is gone afterwards.
    """
    engine = database.SessionLocal.kw["bind"]
    other = sqlite3.connect(engine.url.database, isolation_level=None)
    hits = []

    def before(_connection, cursor, statement, parameters, *_rest):
        if statement.startswith("SELECT") and len(hits) < times and at(statement, parameters):
            hits.append(statement)
            cursor.execute("PRAGMA busy_timeout = 0")
            other.execute(run)

    def unlock(_context):
        if other.in_transaction:
            other.execute("ROLLBACK")

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "handle_error", unlock)
    try:
        yield hits
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "handle_error", unlock)
        other.close()


@contextmanager
def _fails_once(nth, after_commit=True):
    """The ``nth`` step of the database fails: a statement, a commit, or the moment after one.

    A failed commit is rolled back, as ``RollbackOnFailedCommitConnection`` does in the server.
    """
    engine = database.SessionLocal.kw["bind"]
    steps = []

    def step(name, connection=None):
        steps.append(name)
        if len(steps) == nth:
            if connection is not None:
                connection.connection.rollback()
            raise OperationalError(name, {}, sqlite3.OperationalError("database is locked"))

    listeners = [
        (engine, "before_cursor_execute", lambda *args: step(args[2])),
        (engine, "commit", lambda connection: step("commit", connection)),
        (Session, "after_commit", lambda _session: step("after the commit")),
    ]
    if not after_commit:
        listeners.pop()
    for listener in listeners:
        event.listen(*listener)
    try:
        yield steps
    finally:
        for listener in listeners:
            event.remove(*listener)


LOCK = "BEGIN EXCLUSIVE"


def _waits_on_a_worker(statement, _parameters):
    return "delegation_edges.worker_id = ? AND delegation_edges.state = ?" in statement


def _tasks_not_started(statement, _parameters):
    return "delegation_edges.source = ? AND delegation_edges.state = ?" in statement


def _every_wait(statement, _parameters):
    return statement.endswith(
        "WHERE delegation_edges.closed_at IS NULL ORDER BY delegation_edges.id"
    )


def _second_wait(statement, parameters):
    return "delegation_edges.id = ?" in statement and parameters[-1] == 2


def _damage_the_first_wait():
    with database.SessionLocal() as db:
        db.execute(sql("UPDATE delegation_edges SET created_at = 'half' WHERE id = 1"))
        db.commit()


class TestADatabaseError:
    """It says nothing about the row, so it is no reason to leave a wait out."""

    @pytest.fixture(
        params=[
            (lambda: database.list_open_edges_into(W), _waits_on_a_worker),
            (lambda: database.list_unarmed_assign_edges(W), _tasks_not_started),
            (lambda: database.list_open_edges(), _every_wait),
        ],
        ids=["into a worker", "not started", "all"],
    )
    def reader(self, request, busy):  # noqa: F811
        for caller in (C, S, C):
            svc.create_delegation_edge(caller, W, EdgeSource.ASSIGN)
        return request.param

    def test_it_is_not_taken_for_a_damaged_wait(self, reader, caplog):
        read, _ = reader
        _damage_the_first_wait()
        with _right_before(_second_wait, LOCK) as hits, pytest.raises(OperationalError):
            read()
        assert len(hits) == 1
        assert "row 2" not in caplog.text
        assert [e.id for e in read()] == [2, 3]

    def test_it_does_not_start_a_search_for_damage(self, reader):
        read, listing = reader
        reads = []
        engine = database.SessionLocal.kw["bind"]
        listener = lambda *args: reads.append(args[2])  # noqa: E731
        with _right_before(listing, LOCK), pytest.raises(OperationalError):
            event.listen(engine, "before_cursor_execute", listener)
            try:
                read()
            finally:
                event.remove(engine, "before_cursor_execute", listener)
        assert len(reads) == 1

    @pytest.mark.parametrize(
        "change",
        [
            "DELETE FROM delegation_edges WHERE id = 2",
            "UPDATE delegation_edges SET state = 'replied', closed_at = created_at WHERE id = 2",
        ],
        ids=["deleted", "closed"],
    )
    def test_a_wait_that_ends_during_the_search_is_not_damaged(self, reader, change, caplog):
        read, _ = reader
        _damage_the_first_wait()
        with _right_before(_second_wait, change) as hits:
            assert [e.id for e in read()] == [3]
        assert len(hits) == 1
        assert "row 1" in caplog.text
        assert "row 2" not in caplog.text

    @pytest.mark.parametrize("damaged", [True, False])
    def test_a_short_one_does_not_cost_the_caller_of_an_ended_worker_its_notice(
        self, busy, damaged  # noqa: F811
    ):
        _armed(C, W)
        _armed(S, W)
        if damaged:
            _damage_the_first_wait()
        with _right_before(_second_wait if damaged else _waits_on_a_worker, LOCK) as hits:
            svc.handle_worker_ended(W, "was deleted")
        assert len(hits) == 1
        assert [n.split("]")[0] for n in _notices(S)] == ["[CAO worker ended"]

    def test_one_anywhere_in_a_delete_costs_no_notice_and_repeats_none(self, busy):  # noqa: F811
        """Each read, write and commit fails once in turn, also just after it was stored."""
        for nth in range(1, 200):
            _armed(C, W)
            _armed(S, W)
            svc.create_delegation_edge(S, W, EdgeSource.SEND_MESSAGE, message_id=nth)
            _armed(W, C)
            with _fails_once(nth) as steps:
                try:
                    svc.handle_worker_ended(W, "was deleted")
                except OperationalError:
                    pass  # deletion goes on, and closes what is left without a notice
            database.close_open_edges_for_terminal(W, EdgeState.WORKER_ENDED)
            told = {name: [n.split("]")[0] for n in _notices(name)] for name in (C, S)}
            assert told == {C: ["[CAO worker ended"], S: ["[CAO worker ended"]}, (nth, steps[-1])
            assert _all_waits_closed()
            if len(steps) < nth:
                break
            with database.SessionLocal() as db:
                db.execute(sql("DELETE FROM inbox"))
                db.execute(sql("DELETE FROM delegation_edges"))
                db.commit()
        assert nth > 10

    def test_a_long_one_closes_no_wait_of_an_ended_worker(self, busy):  # noqa: F811
        _armed(S, W)
        with _right_before(_waits_on_a_worker, LOCK, times=9), pytest.raises(OperationalError):
            svc.handle_worker_ended(W, "was deleted")
        assert _edge_states() == ["open"]
        svc.handle_worker_ended(W, "was deleted")
        assert len(_notices(S)) == 1
        assert _all_waits_closed()

    def test_the_caller_still_gets_a_lost_reply(self, busy):  # noqa: F811
        """Its mark is cleared by then, so nothing would tell the caller later."""
        _armed(S, W)
        _send(W, S, "the final answer")
        database.delete_terminal(W, end_reason="deleted")
        with _right_before(_waits_on_a_worker, LOCK, times=9) as hits:
            _fail_next(busy, S)
        assert hits
        (notice,) = _notices(S)
        assert "the final answer" in notice
        assert _all_waits_closed()

    def test_a_short_one_does_not_hide_a_reply(self, busy):  # noqa: F811
        _armed(S, W)
        with _right_before(_waits_on_a_worker, LOCK) as hits:
            _send(W, S, "answer")
        assert len(hits) == 1
        _run_dry(busy)
        assert [m.message for m in _inbox(S)] == ["answer"]
        assert _all_waits_closed()

    def test_a_short_one_does_not_cost_the_waits_their_repair(self, busy):  # noqa: F811
        """The repair runs once per start, and an unlinked reply ends as "went idle"."""
        _armed(S, W)
        create_inbox_message(W, S, "answer")
        with _right_before(_every_wait, LOCK) as hits:
            _restart(busy)
        assert len(hits) == 1
        _run_dry(busy)
        assert [m.message for m in _inbox(S)] == ["answer"]
        assert _all_waits_closed()
