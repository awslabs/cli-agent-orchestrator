"""cao-server stops right after one commit and starts again: nobody waits for good, nobody is told twice (#1904)."""

import asyncio
import json
import sys
from contextlib import contextmanager
from test.services.test_delegation_callback_service import live  # noqa: F401
from test.services.test_delegation_callback_service import (
    C,
    S,
    W,
    _armed,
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

import pytest
from sqlalchemy import event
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

    def test_a_question_sent_after_the_follow_up_does_not_hide_it(self, busy):  # noqa: F811
        lost = create_inbox_message(S, W, "follow-up").id
        _send(W, S, "a question", expect_reply=True)
        _restart(busy)
        assert [e.message_id for e in list_open_edges_out_of(S)] == [lost]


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
            _type_next(busy, W)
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

    def test_the_newest_reply_is_linked_and_an_existing_link_is_kept(self, busy):  # noqa: F811
        _armed(S, W)
        create_inbox_message(W, S, "one")
        newest = create_inbox_message(W, S, "two").id
        _restart(busy)
        assert [e.reply_message_id for e in list_open_edges_out_of(S)] == [newest]
        create_inbox_message(W, S, "three")
        _restart(busy)
        assert [e.reply_message_id for e in list_open_edges_out_of(S)] == [newest]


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
            _type_next(busy, W)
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


class TestTheFirstTask:
    @pytest.fixture
    def task(self, busy):  # noqa: F811
        def in_state(state):
            svc.create_delegation_edge(S, W, EdgeSource.ASSIGN)
            with database.SessionLocal() as db:
                row = db.query(database.TerminalModel).filter_by(id=W).one()
                row.initial_delivery_json = json.dumps({"state": state})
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

    def test_failed_and_already_reported(self, busy, task):  # noqa: F811
        task("failed")
        create_inbox_message(W, S, "its start failed", is_system_notice=True)
        _restart(busy)
        assert len(_inbox(S)) == 1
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
            raise RuntimeError("database is locked")

        monkeypatch.setattr(svc, "list_untracked_messages", broken)
        _restart(busy)
        assert all(e.delivered_at for e in list_open_edges_out_of(S))
        assert len(_failure_notices(C)) == 1
        assert "database is locked" in caplog.text
