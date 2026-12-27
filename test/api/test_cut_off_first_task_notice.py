"""A caller hears once that a restart cut off its worker's first task (#2015).

cao-server stopped after it had stored the worker and before it opened the caller's wait.
The caller may write to the worker before it repeats the create, or after. The real route,
database, edge rules, delivery and completion check run here. Only the pane is simulated.
"""

import asyncio
from test.services.test_two_callers_one_answer import C, pane  # noqa: F401

import pytest
from sqlalchemy.exc import OperationalError

from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.models.delegation import EdgeSource
from cli_agent_orchestrator.models.inbox import MessageStatus, OrchestrationType
from cli_agent_orchestrator.services import delegation_callback_service as svc
from cli_agent_orchestrator.services import terminal_service as ts

WORKER, KEY, TASK = "eeee0006", "retry-key", "do the task"


def _stored_worker(pane, state):  # noqa: F811
    """What the first create left behind, after the next start."""
    fingerprint = ts._request_fingerprint(
        provider="claude_code",
        agent_profile="developer",
        session_name="s",
        working_directory=None,
        caller_id=C,
        model=None,
        use_worktree=False,
        engine=None,
        allowed_tools=None,
        env_vars=None,
        resume_session_id=None,
        initial_message=TASK,
        initial_message_orchestration_type=OrchestrationType.ASSIGN,
    )
    db.create_terminal(
        WORKER,
        "s",
        WORKER,
        "claude_code",
        "developer",
        caller_id=C,
        initial_delivery={"state": state},
        request_fingerprint=fingerprint,
        idempotency_key=ts._scoped_idempotency_key(KEY, fingerprint),
    )
    _restart()
    pane.monitor.notify_input_sent(WORKER)
    pane.answers("the prompt", WORKER)


def _restart():
    assert asyncio.run(ts.recover_interrupted_initial_deliveries())
    svc.recover_waits_after_restart()


@pytest.fixture
def cut_off(pane):  # noqa: F811
    _stored_worker(pane, "pending")
    return pane


def _repeat_create(client):
    response = client.post(
        "/sessions/s/terminals",
        params={
            "agent_profile": "developer",
            "provider": "claude_code",
            "caller_id": C,
            "defer_init": "true",
            "expect_callback": "true",
            "idempotency_key": KEY,
        },
        json={"initial_message": TASK, "initial_message_orchestration_type": "assign"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["id"] == WORKER


def _send(sender, receiver, text):
    message = db.create_inbox_message(sender, receiver, text)
    svc.on_send_message(sender, receiver, message.id, expect_reply=False)
    return message


def _follow_up(pane, typed=True):  # noqa: F811
    message = _send(C, WORKER, "one more thing")
    if typed:
        pane.box.deliver_pending(WORKER)
        assert pane.typed[-1] == (WORKER, "one more thing")
    return message


def _answers_in_plain_text(pane):  # noqa: F811
    pane.answers("its answer", WORKER)
    svc.evaluate_completion(WORKER)
    svc.sweep()


def _told():
    """The kinds of notices that the caller got, in order."""
    notices = [m for m in db.get_inbox_messages(C, limit=50) if m.is_system_notice]
    assert all(WORKER in m.message for m in notices)
    return [m.message.split("]")[0].lstrip("[") for m in notices]


CUT_OFF, FORWARD = "CAO delivery failed", "CAO auto-forward"


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "queued"])
@pytest.mark.parametrize("first", ["follow-up", "create"])
def test_the_order_of_follow_up_and_repeated_create_does_not_matter(client, cut_off, first, typed):
    if first == "follow-up":
        _follow_up(cut_off, typed)
        _repeat_create(client)
    else:
        _repeat_create(client)
        _follow_up(cut_off, typed)
    assert _told() == [CUT_OFF]
    _repeat_create(client)
    assert _told() == [CUT_OFF]

    # The follow-up keeps its own wait, and that still ends.
    (wait,) = db.list_open_edges_into(WORKER)
    assert wait.source == EdgeSource.SEND_MESSAGE
    if not typed:
        cut_off.box.deliver_pending(WORKER)
    _answers_in_plain_text(cut_off)
    _repeat_create(client)
    assert _told() == [CUT_OFF, FORWARD]
    assert db.list_open_edges_into(WORKER) == []


def test_a_follow_up_that_was_forwarded_does_not_hide_it(client, cut_off):
    _follow_up(cut_off)
    _answers_in_plain_text(cut_off)
    for _ in range(2):
        _repeat_create(client)
        assert _told() == [FORWARD, CUT_OFF]
    assert db.list_open_edges_into(WORKER) == []


@pytest.mark.parametrize("arrived", [True, False], ids=["arrived", "queued"])
def test_nothing_is_reported_once_the_worker_has_answered(client, cut_off, arrived):
    """The cut-off task may have reached it, so its answer counts, as for any open wait."""
    _follow_up(cut_off)
    _send(WORKER, C, "all done")
    if arrived:
        cut_off.monitor.notify_input_sent(C)
        cut_off.answers("at the prompt", C)
        cut_off.box.deliver_pending(C)
        assert cut_off.typed[-1][0] == C
        assert db.list_open_edges_into(WORKER) == []
    _repeat_create(client)
    if not arrived:
        cut_off.monitor.notify_input_sent(C)
        cut_off.answers("at the prompt", C)
        cut_off.box.deliver_pending(C)
    _answers_in_plain_text(cut_off)
    _repeat_create(client)
    assert _told() == []
    assert db.list_open_edges_into(WORKER) == []


def test_an_answer_that_never_arrived_does_not_hide_it(client, cut_off):
    _follow_up(cut_off)
    answer = _send(WORKER, C, "all done")
    db.update_message_status(answer.id, MessageStatus.FAILED)
    svc.handle_messages_failed(C, [answer], "the paste failed", reported_ids=[answer.id])
    for _ in range(2):
        _repeat_create(client)
        assert _told() == [CUT_OFF]


def test_a_task_that_was_delivered_is_not_reported(client, pane):  # noqa: F811
    _stored_worker(pane, "delivered")
    _follow_up(pane)
    _repeat_create(client)
    assert _told() == []
    _answers_in_plain_text(pane)
    _repeat_create(client)
    assert _told() == [FORWARD]
    assert db.list_open_edges_into(WORKER) == []


def test_a_second_stop_before_the_report_leaves_it_to_the_next_start(client, cut_off, monkeypatch):
    _follow_up(cut_off)
    with monkeypatch.context() as stopped:
        stopped.setattr(svc, "handle_task_never_delivered", lambda *_a, **_k: None)
        _repeat_create(client)
    assert _told() == []
    for _ in range(2):
        _restart()
        _repeat_create(client)
        assert _told() == [CUT_OFF]
    _answers_in_plain_text(cut_off)
    assert _told() == [CUT_OFF, FORWARD]
    assert db.list_open_edges_into(WORKER) == []


def test_a_database_that_is_locked_once_does_not_leave_a_wait_open(client, cut_off, monkeypatch):
    _follow_up(cut_off)
    close, tries = svc.close_delegation_edge_with_message, []

    def locked_once(*args, **kwargs):
        tries.append(args)
        if len(tries) == 1:
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return close(*args, **kwargs)

    monkeypatch.setattr(svc, "close_delegation_edge_with_message", locked_once)
    _repeat_create(client)
    assert _told() == [CUT_OFF]
    (wait,) = db.list_open_edges_into(WORKER)
    assert wait.source == EdgeSource.SEND_MESSAGE
