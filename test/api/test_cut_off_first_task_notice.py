"""A caller hears once that a restart cut off its worker's first task (#2015).

cao-server stopped after it had stored the worker and before it opened the caller's wait.
The caller may write to the worker before it repeats the create, or after. The real route,
database, edge rules, delivery and completion check run here. Only the pane is simulated.
"""

import asyncio
import sqlite3
import time
from test.services.test_two_callers_one_answer import C, pane  # noqa: F401
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.models.delegation import EdgeSource
from cli_agent_orchestrator.models.inbox import MessageStatus, OrchestrationType
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import delegation_callback_service as svc
from cli_agent_orchestrator.services import terminal_service as ts

WORKER, KEY, TASK = "eeee0006", "retry-key", "do the task"


def _stored_worker(pane, state, before_the_stop=lambda: None):  # noqa: F811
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
    before_the_stop()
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


def _post_create(client):
    return client.post(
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


def _repeat_create(client):
    response = _post_create(client)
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


def _damage_with(expression, worker=WORKER):
    """Store what the ORM cannot: ``expression`` is SQL."""
    with db.SessionLocal() as session:
        session.execute(
            text(f"UPDATE terminals SET initial_delivery = {expression} WHERE id = :worker"),
            {"worker": worker},
        )
        session.commit()


def _damage(value):
    with db.SessionLocal() as session:
        row = session.query(db.TerminalModel).filter_by(id=WORKER).one()
        row.initial_delivery_json = value
        session.commit()


def _the_check_first_notice():
    """The one notice about the first task, which says that it may have been typed."""
    (notice,) = [m.message for m in db.get_inbox_messages(C, limit=50) if CUT_OFF in m.message]
    assert "typed, or may have been typed, into the worker's pane at least once" in notice
    assert "Check the worker's terminal before you send the task again" in notice
    assert "may never have received" not in notice
    return notice


def _workers():
    with db.SessionLocal() as session:
        return [row.id for row in session.query(db.TerminalModel).filter_by(caller_id=C)]


@pytest.mark.parametrize(
    "value", ['"damaged"', "[1, 2]", "42", '""', "{bad json", "", "null"], ids=repr
)
@pytest.mark.parametrize("first", ["follow-up", "create"])
def test_a_damaged_record_of_the_first_task_is_reported_once(client, cut_off, first, value):
    """The record does not fit the Terminal model, or is not JSON at all.

    The replay used to answer 500, or took the worker for gone and started a second one.
    """
    workers = _workers()
    assert WORKER in workers
    _damage(value)
    if first == "follow-up":
        _follow_up(cut_off)
        _repeat_create(client)
    else:
        _repeat_create(client)
        _follow_up(cut_off)
    _the_check_first_notice()
    _repeat_create(client)
    _restart()
    _repeat_create(client)
    assert _told() == [CUT_OFF]
    assert _workers() == workers

    # The follow-up keeps its own wait, and that still ends.
    (wait,) = db.list_open_edges_into(WORKER)
    assert wait.source == EdgeSource.SEND_MESSAGE
    _answers_in_plain_text(cut_off)
    assert _told() == [CUT_OFF, FORWARD]
    assert db.list_open_edges_into(WORKER) == []


def test_a_worker_whose_row_cannot_be_read_is_not_taken_for_gone(client, cut_off):
    """Only a missing row frees the key: the worker may be live, and a second one runs the task."""
    with db.SessionLocal() as session:
        session.query(db.TerminalModel).filter_by(id=WORKER).update({"metadata_json": "{bad json"})
        session.commit()
        keys = [(k.key, k.terminal_id) for k in session.query(db.IdempotencyKeyModel)]
    workers = _workers()
    response = _post_create(client)
    assert response.status_code == 500 and "cannot be read" in response.text
    assert (
        "Check the worker's terminal, and use a new idempotency key if the worker is gone."
        in response.json()["detail"]
    )
    assert _workers() == workers
    with db.SessionLocal() as session:
        assert [(k.key, k.terminal_id) for k in session.query(db.IdempotencyKeyModel)] == keys


def test_a_damaged_record_of_a_task_still_being_delivered_is_not_reported(
    client, cut_off, monkeypatch
):
    """The delivery that runs in this process settles the record and starts the wait."""
    _damage('"damaged"')
    monkeypatch.setattr(ts, "_pending_initial_delivery", {WORKER})
    _repeat_create(client)
    assert _told() == []
    assert db.get_terminal_metadata(WORKER)["initial_delivery"] == {"state": "pending"}
    (wait,) = db.list_open_edges_into(WORKER)
    assert wait.source == EdgeSource.ASSIGN and wait.delivered_at is None


def _stop_between_the_pane_write_and_the_confirmation():
    """Run the real start and ``dispatch_input``, and stop while it waits for the worker to start.

    Only the pane, the status monitor, the provider and the memory service are replaced.
    """
    provider = MagicMock(
        initialize=AsyncMock(),
        shell_baseline="bash",
        runtime_variant=None,
        paste_enter_count=1,
        paste_submit_delay=0.0,
        assume_processing_on_dispatch=False,
    )
    backend, monitor = MagicMock(), MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_pane_current_command.return_value = "claude"
    backend.get_history.return_value = ""
    monitor.get_status.return_value = TerminalStatus.IDLE
    monitor.output_generation.return_value = 0
    manager, memory = MagicMock(), MagicMock()
    manager.get_provider.return_value = provider
    memory.return_value.get_curated_memory_context.return_value = ""

    async def start_then_stop():
        waiting = asyncio.Event()

        async def confirm(*_args, **_kwargs):
            waiting.set()
            await asyncio.Event().wait()

        patch.setattr(ts, "_confirm_worker_started_or_resubmit", confirm)
        start = ts._schedule_deferred_init(provider, WORKER, TASK, None, None)
        await asyncio.wait_for(waiting.wait(), 20)
        start.cancel()
        await asyncio.gather(start, return_exceptions=True)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("cli_agent_orchestrator.backends.registry._backend", backend)
        patch.setattr(ts, "status_monitor", monitor)
        patch.setattr(ts, "provider_manager", manager)
        patch.setattr(ts, "MemoryService", memory)
        asyncio.run(start_then_stop())
    backend.send_keys.assert_called_once()
    assert TASK in str(backend.send_keys.call_args)
    assert db.get_terminal_metadata(WORKER)["initial_delivery"] == {"state": "pending"}


@pytest.mark.parametrize("follow_up", [True, False], ids=["follow-up", "no follow-up"])
def test_a_task_typed_before_the_stop_is_not_called_undelivered(
    client, pane, follow_up
):  # noqa: F811
    """The record is pending until the worker is seen to start, so it cannot say "not typed"."""
    _stored_worker(pane, "pending", _stop_between_the_pane_write_and_the_confirmation)
    if follow_up:
        _follow_up(pane)
    for _ in range(2):
        _repeat_create(client)
        _the_check_first_notice()
        assert _told() == [CUT_OFF]
    assert db.get_terminal_metadata(WORKER)["initial_delivery"]["typed"] is True


@pytest.mark.parametrize("kind", ["interrupted", "interrupted_init"])
def test_a_cut_off_task_stored_without_the_marker_may_have_been_typed(pane, kind):  # noqa: F811
    """Rows that an older version settled do not say that the task may have been typed."""
    _stored_worker(pane, "pending")
    db.update_terminal_initial_delivery(WORKER, {"state": "failed", "kind": kind})
    db.create_delegation_edge(C, WORKER, EdgeSource.ASSIGN)
    _restart()
    _the_check_first_notice()


def test_the_sweep_for_external_owners_marks_a_cut_off_task_too(pane):  # noqa: F811
    """It runs before the sweep for first tasks, and settles the record itself."""

    def swept():
        db.update_terminal_deferred_init_external_owner(WORKER, True)
        assert asyncio.run(ts.recover_interrupted_deferred_init_external_owners())

    _stored_worker(pane, "pending", swept)
    delivery = db.get_terminal_metadata(WORKER)["initial_delivery"]
    assert (delivery["kind"], delivery["typed"]) == ("interrupted_init", True)


@pytest.mark.parametrize("first", ["outcome", "repair", "repair during the outcome's write"])
def test_a_repair_does_not_strand_a_task_that_is_delivered(client, cut_off, monkeypatch, first):
    """The outcome is stored a moment before the delivery stops counting as running."""
    _damage("{bad json")
    monkeypatch.setattr(ts, "_pending_initial_delivery", {WORKER})
    if first == "repair":
        _repeat_create(client)
    elif first != "outcome":
        replace = db._replace_unchanged_initial_delivery

        def repaired_after_the_read(*args):
            monkeypatch.setattr(db, "_replace_unchanged_initial_delivery", replace)
            _repeat_create(client)
            assert db.get_terminal_metadata(WORKER)["initial_delivery"] == {"state": "pending"}
            return replace(*args)

        monkeypatch.setattr(db, "_replace_unchanged_initial_delivery", repaired_after_the_read)
    ts._persist_initial_delivery(WORKER, "delivered")
    _repeat_create(client)
    assert db.get_terminal_metadata(WORKER)["initial_delivery"] == {"state": "delivered"}
    assert _told() == []


DAMAGED = pytest.mark.parametrize("value", ['"damaged"', "42", "{bad json", "", "null"], ids=repr)


def _start_server():
    """The startup steps for first tasks, in the order of the lifespan."""
    asyncio.run(ts.repair_damaged_initial_deliveries())
    assert asyncio.run(ts.recover_interrupted_deferred_init_external_owners())
    _restart()


@DAMAGED
def test_a_live_worker_with_a_damaged_record_can_be_read_after_a_restart(client, cut_off, value):
    """GET used to answer 404 until the create was repeated, as if the worker were gone."""
    _damage(value)
    _start_server()
    response = client.get(f"/terminals/{WORKER}")
    assert response.status_code == 200, response.text
    delivery = response.json()["initial_delivery"]
    assert (delivery["state"], delivery["kind"]) == ("failed", "interrupted")
    assert delivery["typed"] is True
    assert "check the terminal before you re-send" in delivery["message"]

    # The caller had no wait yet, so the repeated create tells it, once.
    for _ in range(2):
        _repeat_create(client)
        _the_check_first_notice()
    assert _told() == [CUT_OFF]


def test_a_record_that_cannot_be_repaired_does_not_stop_the_others(cut_off, monkeypatch):
    db.create_terminal("aaaa0000", "s", "w", "claude_code", initial_delivery={"state": "pending"})
    _damage_with("'null'", "aaaa0000")
    _damage("null")
    first, second = db.list_damaged_initial_delivery_terminal_ids()
    repair = ts.repair_damaged_initial_delivery

    def fails_for_the_first(terminal_id, delivery):
        if terminal_id == first:
            raise OperationalError("UPDATE", {}, Exception("disk I/O error"))
        return repair(terminal_id, delivery)

    monkeypatch.setattr(ts, "repair_damaged_initial_delivery", fails_for_the_first)
    asyncio.run(ts.repair_damaged_initial_deliveries())
    assert db.list_damaged_initial_delivery_terminal_ids() == [first]


def test_a_held_lock_costs_the_startup_repair_one_timeout(isolated_memory_db, monkeypatch, caplog):
    """Not one for each damaged row: the server answers nothing until the repair is done."""
    timeout, workers = 1.0, ["aaaa0000", "aaaa0001", "aaaa0002"]
    for worker in workers:
        db.create_terminal(worker, "s", worker, "claude_code", initial_delivery={"state": "x"})
        _damage_with("'null'", worker)
    path = isolated_memory_db.url.database
    engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": timeout})
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine))
    other_process = sqlite3.connect(path, isolation_level=None)
    try:
        other_process.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        asyncio.run(ts.repair_damaged_initial_deliveries())
        took = time.monotonic() - started
        assert db.list_damaged_initial_delivery_terminal_ids() == workers
        other_process.execute("ROLLBACK")
        assert took < 2 * timeout
        assert "The database is locked" in caplog.text

        asyncio.run(ts.repair_damaged_initial_deliveries())
        assert db.list_damaged_initial_delivery_terminal_ids() == []
    finally:
        other_process.close()
        engine.dispose()


@DAMAGED
@pytest.mark.parametrize("repaired", [True, False], ids=["repaired", "repair failed"])
def test_the_sweep_for_external_owners_does_not_ask_for_a_second_run(
    pane, value, repaired
):  # noqa: F811
    """Nothing says that the task was not typed, so "Re-assign the task." could run it twice."""

    def swept():
        db.update_terminal_deferred_init_external_owner(WORKER, True)
        _damage(value)
        if repaired:
            asyncio.run(ts.repair_damaged_initial_deliveries())
        assert asyncio.run(ts.recover_interrupted_deferred_init_external_owners())

    _stored_worker(pane, "pending", swept)
    message = db.get_terminal_metadata(WORKER)["deferred_init_failure"]["message"]
    assert "Re-assign the task" not in message
    assert "check the terminal before you re-send the task" in message


NOT_TEXT = pytest.mark.parametrize(
    "expression",
    ["X'6E756C6C'", 'CAST(\'{"state": "pending"}\' AS BLOB)', "CAST(X'7B22FF' AS TEXT)"],
    ids=["BLOB null", "BLOB object", "text that is not UTF-8"],
)


@NOT_TEXT
def test_a_record_that_is_not_readable_text_does_not_stop_the_other_repairs(
    client, cut_off, expression
):
    workers = _workers()
    db.create_terminal("aaaa0000", "s", "w", "claude_code", initial_delivery={"state": "pending"})
    _damage_with(expression)
    _damage_with("'null'", "aaaa0000")
    _start_server()
    assert db.list_damaged_initial_delivery_terminal_ids() == []
    for worker in (WORKER, "aaaa0000"):
        response = client.get(f"/terminals/{worker}")
        assert response.status_code == 200, response.text
        assert response.json()["initial_delivery"]["typed"] is True

    _follow_up(cut_off)
    for _ in range(2):
        _repeat_create(client)
        _the_check_first_notice()
        assert _told() == [CUT_OFF]
    assert _workers() == workers


@NOT_TEXT
def test_a_repeated_create_repairs_a_record_that_is_not_readable_text(client, cut_off, expression):
    """The same without a restart after the damage."""
    workers = _workers()
    _damage_with(expression)
    _repeat_create(client)
    _the_check_first_notice()
    _follow_up(cut_off)
    _repeat_create(client)
    assert _told() == [CUT_OFF]
    assert _workers() == workers
    (wait,) = db.list_open_edges_into(WORKER)
    assert wait.source == EdgeSource.SEND_MESSAGE
