"""A wait takes over what is already known about its task or message when it opens (#1977).

The real database, edge rules, delivery, completion check and restart repair run here.
Only the pane is simulated (see ``pane`` in ``test_two_callers_one_answer``).
"""

from test.services.test_restart_waits import ServerStopped, _fails_once
from test.services.test_two_callers_one_answer import pane  # noqa: F401
from test.services.test_two_callers_one_answer import MAYBE, S, W, X, _ask, _received

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.models.delegation import EdgeSource, EdgeState
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.services import delegation_callback_service as svc
from cli_agent_orchestrator.services import inbox_service as inbox_module
from cli_agent_orchestrator.services.terminal_service import (
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
)

FAILED_START = "Worker dddd0005 failed to initialize: program not found"
AFTER_THE_STOP = "its last words"


@pytest.fixture(autouse=True)
def idle_worker(pane):  # noqa: F811
    pane.monitor.notify_input_sent(W)
    pane.answers("an old answer", W)


def _first_task(state, **more):
    db.update_terminal_initial_delivery(W, {"state": state, **more})


def _open():
    """What the create route does once it has the worker."""
    edge = svc.try_twice(lambda: db.create_delegation_edge(S, W, EdgeSource.ASSIGN))
    svc.end_late_wait(edge)


def _tells(pane):
    """The notices that S has, once W has stopped and every regular check has run."""
    if db.get_terminal_metadata(W):
        pane.monitor.notify_input_sent(W)
        pane.answers(AFTER_THE_STOP, W)
        svc.evaluate_completion(W)
    svc.sweep()
    svc.sweep()
    return [m.message for m in db.get_inbox_messages(S, limit=50) if m.is_system_notice]


def _waits():
    return db.list_open_edges_out_of(S)


def _went_idle(notices, unsure=False):
    """``unsure``: W was sent something else too, so the notice has to say that."""
    (notice,) = notices
    right = notice.startswith("[CAO auto-forward]") and AFTER_THE_STOP in notice
    return right and (MAYBE in notice) == unsure


# 1 and 2: the first task


@pytest.mark.parametrize("first", ["task", "wait"])
def test_the_wait_starts_whether_the_task_or_the_wait_came_first(pane, first):  # noqa: F811
    _first_task("pending")
    if first == "wait":
        _open()
    _first_task("delivered")
    db.mark_assign_edges_delivered(W)
    if first == "task":
        _open()
    assert _went_idle(_tells(pane))
    assert _waits() == []


@pytest.mark.parametrize("arrived", [True, False])
def test_an_answer_from_before_the_wait_counts(pane, arrived):  # noqa: F811
    _first_task("delivered")
    answer = db.create_inbox_message(W, S, "the answer").id
    if arrived:
        db.update_message_status(answer, MessageStatus.DELIVERED)
    _open()
    if not arrived:
        assert _tells(pane) == []
        db.update_message_status(answer, MessageStatus.DELIVERED)
        db.close_edges_replied_by([answer])
    assert _tells(pane) == []
    assert _waits() == []


@pytest.mark.parametrize("other", ["failed answer", "notice", "stopped", "from X", "to X"])
def test_what_is_no_answer_does_not_end_the_wait(pane, other):  # noqa: F811
    _first_task("delivered")
    sender, receiver = {"from X": (X, S), "to X": (W, X)}.get(other, (W, S))
    notices = {"notice": "[CAO delivery failed] ...", "stopped": "[CAO worker ended] ERROR ..."}
    text = notices.get(other, "a text")
    sent = db.create_inbox_message(sender, receiver, text, is_system_notice=other in notices).id
    status = MessageStatus.FAILED if other == "failed answer" else MessageStatus.DELIVERED
    db.update_message_status(sent, status)
    _open()
    (wait,) = _waits()
    assert wait.delivered_at and wait.reply_message_id is None
    assert _went_idle([notice for notice in _tells(pane) if notice != text])
    assert _waits() == []


def test_an_early_answer_that_fails_leaves_a_started_wait(pane):  # noqa: F811
    _first_task("delivered")
    answer = db.create_inbox_message(W, S, "the answer").id
    _open()
    db.update_message_status(answer, MessageStatus.FAILED)
    svc.handle_messages_failed(S, [db.get_inbox_message(answer)], "pane is gone")
    for message in db.get_pending_messages(W, limit=9):
        db.update_message_status(message.id, MessageStatus.DELIVERED)
    assert _went_idle(_tells(pane))
    assert _waits() == []


@pytest.mark.parametrize("record", ['{"state', "[]", '"text"'])
def test_a_damaged_task_record_does_not_stop_the_create(pane, record):  # noqa: F811
    with db.SessionLocal() as session:
        session.query(db.TerminalModel).filter_by(id=W).update({"initial_delivery_json": record})
        session.commit()
    db.create_delegation_edge(S, W, EdgeSource.ASSIGN)
    assert [edge.state for edge in _waits()] == [EdgeState.OPEN]


# 3: the worker is gone, or its start failed


@pytest.mark.parametrize(
    "known", [None, "start failed", "ended", "answered", "another notice", "failed answer"]
)
def test_a_wait_on_a_worker_that_is_gone_ends(pane, known):  # noqa: F811
    text = {
        "start failed": FAILED_START,
        "ended": f"[CAO worker ended] Worker {W} was deleted",
        "another notice": "[CAO delivery failed] Your message 7 to ...",
    }.get(known)
    if text:
        db.create_inbox_message(W, S, text, is_system_notice=True)
    if known in ("answered", "failed answer"):
        answer = db.create_inbox_message(W, S, "the answer").id
        arrived = known == "answered"
        db.update_message_status(
            answer, MessageStatus.DELIVERED if arrived else MessageStatus.FAILED
        )
    db.delete_terminal(W, end_reason="deleted")
    _open()
    new = [notice for notice in _tells(pane) if notice != text]
    if known in (None, "another notice", "failed answer"):
        (notice,) = new
        assert notice.startswith("[CAO worker ended]") and W in notice
    else:
        assert new == []
    assert _waits() == []


@pytest.mark.parametrize("told_first", [True, False])
def test_a_failed_start_is_reported_once(pane, told_first):  # noqa: F811
    _first_task("failed", kind="provider_init_error")
    if not told_first:
        _open()
    db.create_inbox_message(W, S, FAILED_START, is_system_notice=True)
    db.close_open_edges_for_terminal(W, EdgeState.WORKER_ENDED)
    if told_first:
        _open()
    assert _tells(pane) == [FAILED_START]
    assert _waits() == []


def test_a_failed_worker_may_be_deleted_right_after_the_wait_opens(pane):  # noqa: F811
    """The deletion tells everyone who waits. S knows already, so it has no open wait at any time."""
    _first_task("failed", kind="provider_init_error")
    db.create_inbox_message(W, S, FAILED_START, is_system_notice=True)
    edge = db.create_delegation_edge(S, W, EdgeSource.ASSIGN)
    svc.handle_worker_ended(W, "was deleted")
    db.delete_terminal(W, end_reason="deleted")
    svc.end_late_wait(edge)
    assert _tells(pane) == [FAILED_START]


def test_an_answer_despite_a_failed_start_can_fail_too(pane):  # noqa: F811
    """S's wait outlives the failed start for that answer. Afterwards only W's next stop can end it."""
    _first_task("pending")
    _open()
    _first_task("failed", kind="task_not_started")
    answer = _ask(W, "started after all", receiver=S, expect_reply=False)
    db.create_inbox_message(W, S, FAILED_START, is_system_notice=True)
    db.close_open_edges_for_terminal(W, EdgeState.WORKER_ENDED)
    db.update_message_status(answer, MessageStatus.FAILED)
    svc.handle_messages_failed(S, [db.get_inbox_message(answer)], "pane is gone")
    for message in db.get_pending_messages(W, limit=9):
        db.update_message_status(message.id, MessageStatus.DELIVERED)
    assert _went_idle([text for text in _tells(pane) if text != FAILED_START])
    assert _waits() == []


# 4: a follow-up


@pytest.mark.parametrize("first", ["typing", "wait"])
def test_a_follow_up_may_be_typed_before_its_wait_opens(pane, first):  # noqa: F811
    sent = db.create_inbox_message(S, W, "one more thing").id
    if first == "wait":
        svc.on_send_message(S, W, sent, expect_reply=False)
    assert pane.box.deliver_pending(W) == 1
    if first == "typing":
        svc.on_send_message(S, W, sent, expect_reply=False)
    assert _went_idle(_tells(pane))
    assert _waits() == []


def test_a_follow_up_that_failed_before_its_wait_opened_leaves_none(pane):  # noqa: F811
    sent = db.create_inbox_message(S, W, "one more thing").id
    db.update_message_status(sent, MessageStatus.FAILED)
    svc.on_send_message(S, W, sent, expect_reply=False)
    with db.SessionLocal() as session:
        assert session.query(db.DelegationEdgeModel).one().closed_at is not None
    assert _waits() == []
    assert _tells(pane) == []


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize("earlier", [None, FAILED_START, "[CAO worker ended] Worker reached ERROR"])
def test_a_follow_up_to_a_worker_that_is_gone_is_reported_once(  # noqa: F811
    pane, monkeypatch, typed, earlier
):
    """An earlier notice is no news of this end: W had recovered from what it reports."""
    typed_at_once = []
    monkeypatch.setattr(svc, "_deliver", lambda *args: typed_at_once.append(args[:2]))
    if earlier:
        db.create_inbox_message(W, S, earlier, is_system_notice=True)
    sent = db.create_inbox_message(S, W, "one more thing").id
    if typed:
        assert pane.box.deliver_pending(W) == 1
    db.delete_terminal(W, end_reason="deleted")
    svc.on_send_message(S, W, sent, expect_reply=True)
    db.fail_orphaned_pending_messages(-1)  # what the sweep does with a message for a lost terminal
    notice = [text for text in _tells(pane) if text != earlier]
    assert len(notice) == 1 and notice[0].startswith("[CAO worker ended]")
    assert typed_at_once == [(S, W)]
    assert _waits() == []


def test_the_send_succeeds_when_ending_its_wait_fails(pane, monkeypatch, caplog):  # noqa: F811
    """The message is stored, so an error must not fail the send. The next start ends the wait."""
    sent = db.create_inbox_message(S, W, "a secret text").id
    assert pane.box.deliver_pending(W) == 1
    db.delete_terminal(W, end_reason="deleted")
    with monkeypatch.context() as broken:
        broken.setattr(svc, "_close_and_notify", lambda *_args: 1 / 0)
        svc.on_send_message(S, W, sent, expect_reply=True)
    assert "ZeroDivisionError" in caplog.text and "a secret text" not in caplog.text
    assert len(_waits()) == 1
    svc.recover_waits_after_restart()
    (notice,) = _tells(pane)
    assert notice.startswith("[CAO worker ended]")
    assert _waits() == []


def test_an_answer_to_something_older_does_not_end_the_wait(pane):  # noqa: F811
    older = db.create_inbox_message(W, S, "about the first task").id
    db.update_message_status(older, MessageStatus.DELIVERED)
    sent = db.create_inbox_message(S, W, "one more thing").id
    assert pane.box.deliver_pending(W) == 1
    svc.on_send_message(S, W, sent, expect_reply=False)
    assert _went_idle(_tells(pane))
    assert _waits() == []


def test_a_message_that_stays_delivered_keeps_its_wait_started(pane):  # noqa: F811
    sent = _ask(S, "one more thing", W, expect_reply=False)
    assert pane.box.deliver_pending(W) == 1
    (started,) = _waits()
    db.update_message_status(sent, MessageStatus.DELIVERED)
    assert started.delivered_at and _waits() == [started]


def test_a_message_put_back_in_the_queue_has_not_started_its_wait(pane, monkeypatch):  # noqa: F811
    """It is marked DELIVERED just before it is typed. The wait opens then, and a dialog refuses it."""
    pane.monitor.notify_input_sent(W)
    pane.answers("the answer to something older", W)
    sent = db.create_inbox_message(S, W, "one more thing").id
    typing = inbox_module.terminal_service.dispatch_input.side_effect

    def refused(*_args, **_kwargs):
        svc.on_send_message(S, W, sent, expect_reply=False)
        raise TerminalInputBlockedError(
            "a dialog is open", reason=TerminalInputBlockedReason.WAITING_USER_ANSWER
        )

    inbox_module.terminal_service.dispatch_input.side_effect = refused
    pane.box.deliver_pending(W)
    assert db.get_inbox_message(sent).status == MessageStatus.PENDING
    svc.evaluate_completion(W)
    svc.sweep()
    assert _received(S) == []

    inbox_module.terminal_service.dispatch_input.side_effect = typing
    assert pane.box.deliver_pending(W) == 1
    assert _went_idle(_tells(pane))
    assert _waits() == []


def test_an_answer_after_other_questions_is_marked_as_uncertain(pane):  # noqa: F811
    """X's question was typed after S's message, and before S's wait opened."""
    sent = db.create_inbox_message(S, W, "one more thing").id
    assert pane.box.deliver_pending(W) == 1
    pane.answers("answer for S", W)
    db.create_inbox_message(X, W, "something else")
    assert pane.box.deliver_pending(W) == 1
    svc.on_send_message(S, W, sent, expect_reply=False)
    (notice,) = _tells(pane)
    assert MAYBE in notice


# A locked database, and a server stop


def _case(pane, name):  # noqa: F811
    """Prepare one of the late waits; return the step that opens it."""
    if name == "task was faster":
        _first_task("delivered")
        return _open
    if name == "worker gone":
        db.delete_terminal(W, end_reason="deleted")
        return _open
    sent = db.create_inbox_message(S, W, "one more thing").id
    assert pane.box.deliver_pending(W) == 1
    return lambda: svc.on_send_message(S, W, sent, expect_reply=False)


CASES = pytest.mark.parametrize("name", ["task was faster", "worker gone", "follow-up was faster"])


def _told_once(pane, name, unsure=False):  # noqa: F811
    notices = _tells(pane)
    assert _waits() == []
    if name == "worker gone":
        (notice,) = notices
        assert notice.startswith("[CAO worker ended]")
    else:
        assert _went_idle(notices, unsure)


@CASES
@pytest.mark.parametrize("nth", range(1, 7))
def test_a_database_that_fails_once_while_the_wait_opens(pane, name, nth):  # noqa: F811
    """The step of the database that opens the wait."""
    step = _case(pane, name)
    wrapped = {n: getattr(db, n) for n in ("create_delegation_edge",)}
    seen = []

    def failing(real):
        def once(*args, **kwargs):
            if seen:
                return real(*args, **kwargs)
            with _fails_once(nth, after_commit=False) as steps:
                try:
                    return real(*args, **kwargs)
                finally:
                    seen.extend(steps)

        return once

    with pytest.MonkeyPatch.context() as patch:
        for function, real in wrapped.items():
            patch.setattr(db, function, failing(real))
            patch.setattr(svc, function, failing(real), raising=False)
        step()
    _told_once(pane, name)


@CASES
def test_a_server_stop_after_any_commit_while_the_wait_opens(pane, name):  # noqa: F811
    """The next start puts right what the stop cut off, and S hears it once."""
    for nth in range(1, 9):
        step = _case(pane, name)
        commits = []

        def committed(_session):
            commits.append(1)
            if len(commits) >= nth:
                raise ServerStopped

        event.listen(Session, "after_commit", committed)
        try:
            step()
            stopped = False
        except ServerStopped:
            stopped = True
        finally:
            event.remove(Session, "after_commit", committed)
        if stopped:
            svc.recover_waits_after_restart()
        _told_once(pane, name)
        if not stopped:
            break
        with db.SessionLocal() as session:
            session.query(db.InboxModel).delete()
            session.query(db.DelegationEdgeModel).delete()
            session.commit()
        if name == "worker gone":
            db.create_terminal(W, "s", W, "claude_code", "developer", caller_id=S)
    assert not stopped and nth > 1


def test_ending_a_late_wait_is_tried_twice(pane, monkeypatch):  # noqa: F811
    _first_task("delivered")
    db.delete_terminal(W, end_reason="deleted")
    close, tries = svc._close_and_notify, []

    def locked_once(*args):
        tries.append(args)
        if len(tries) == 1:
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return close(*args)

    monkeypatch.setattr(svc, "_close_and_notify", locked_once)
    _open()
    (notice,) = _tells(pane)
    assert notice.startswith("[CAO worker ended]")


@pytest.mark.parametrize("own_task", [True])
def test_a_wait_that_ends_while_it_opens_is_recorded(pane, monkeypatch, own_task):  # noqa: F811
    """The event log gets its end, and S no longer counts as waiting."""
    events, labels = [], []
    monkeypatch.setattr(db, "_closed_event", lambda *args: events.append(args))
    monkeypatch.setattr(svc, "refresh_waiting_labels", lambda ids: labels.append(list(ids)))
    if not own_task:
        _open()  # a create without a task: the message takes this wait over
    sent = db.create_inbox_message(S, W, "the task").id
    answer = db.create_inbox_message(W, S, "the answer").id
    for message in (sent, answer):
        db.update_message_status(message, MessageStatus.DELIVERED)
    svc.on_send_message(S, W, sent, expect_reply=False)
    assert _waits() == []
    assert events == [(db.find_any_edge(S, W).id, EdgeState.REPLIED)]
    assert labels == [[S]]
