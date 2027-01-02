"""The create route opens the caller's wait after it has stored the worker (#1977).

By then the worker's first task can have arrived or failed, or the worker can be gone.
The real route, create, background start, delete and database run here. The provider and
the terminal do nothing, and the tests force the order.
"""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.models.inbox import MessageStatus, OrchestrationType
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import delegation_callback_service as svc
from cli_agent_orchestrator.services import terminal_service as ts

CALLER, OLD_WORKER, KEY, TASK = "a1b2c3d4", "aa11bb22", "retry-key", "do the task"


@pytest.fixture
def provider(isolated_memory_db, monkeypatch):
    """A provider that starts at once. Its terminal is idle and has shown work."""
    db.create_terminal(CALLER, "cao-s", "caller", "claude_code", delegate_tools=["*"])
    provider = MagicMock(shell_baseline=None, runtime_variant=None, initialize=AsyncMock())
    backend = MagicMock()
    backend.create_window.return_value = "worker"
    backend.supports_event_inbox.return_value = False
    monkeypatch.setattr(ts, "get_backend", lambda: backend)
    monkeypatch.setattr(ts, "build_skill_catalog", lambda _profile: None)
    monkeypatch.setattr(ts.provider_manager, "create_provider", lambda *_a, **_k: provider)
    monkeypatch.setattr(ts, "dispatch_input", lambda *_a, **_k: 0)
    monkeypatch.setattr(ts, "_confirm_worker_started_or_resubmit", AsyncMock(return_value=True))
    monitor = MagicMock()
    monitor.get_status.return_value = TerminalStatus.IDLE
    monitor.started_on_last_input.return_value = True
    monkeypatch.setattr(svc, "status_monitor", monitor)
    monkeypatch.setattr(svc, "_last_response", lambda _t: "its last words")
    monkeypatch.setattr(svc, "_deliver", lambda *_a: None)
    yield provider
    # A delete stops the worker's pipe reader and its watchdog entry. Most tests here
    # delete no worker, and the watchdog would then read the next tests' terminals.
    assert all([ts.fifo_manager.stop_reader(worker) for worker in db.list_terminal_ids()])


def _create(client, task=TASK, **more):
    """The request that ``assign`` sends. Returns the worker's id once its start has ended."""
    starts, schedule = [], ts._schedule_deferred_init
    params = {
        "agent_profile": "developer",
        "provider": "claude_code",
        "caller_id": CALLER,
        "defer_init": "true",
        "expect_callback": "true",
        **more,
    }
    body = task and {"initial_message": task, "initial_message_orchestration_type": "assign"}

    async def request():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as http:
            response = await http.post("/sessions/cao-s/terminals", params=params, json=body)
            for start in starts:
                await asyncio.wait_for(start, 20)
        assert response.status_code == 201, response.text
        return response.json()["id"]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            ts, "_schedule_deferred_init", lambda *a, **k: starts.append(schedule(*a, **k))
        )
        return asyncio.run(request())


def _heard(worker):
    """What the caller is told once the worker is idle, whatever the sweep finds."""
    svc.evaluate_completion(worker)
    svc.sweep()
    return [m.message for m in db.get_inbox_messages(CALLER, limit=50) if m.is_system_notice]


def _open_the_wait_after(monkeypatch, owner, name):
    """Hold the create back until ``owner.name`` has returned in the background start."""
    done, real, create = threading.Event(), getattr(owner, name), db.create_delegation_edge

    def step(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            done.set()

    def opened(*args, **kwargs):
        assert done.wait(20)
        return create(*args, **kwargs)

    monkeypatch.setattr(owner, name, step)
    monkeypatch.setattr(main, "create_delegation_edge", opened)


@pytest.mark.parametrize(
    "faster", [None, "_persist_initial_delivery", "mark_assign_edges_delivered"]
)
def test_a_first_task_may_be_faster_than_the_create(client, provider, monkeypatch, faster):
    if faster:
        _open_the_wait_after(monkeypatch, ts, faster)
    worker = _create(client)
    (notice,) = _heard(worker)
    assert notice.startswith("[CAO auto-forward]") and "its last words" in notice
    assert db.list_open_edges_out_of(CALLER) == []


@pytest.mark.parametrize(
    "moment", [None, "_persist_initial_delivery", "_refresh_waiting_labels_of", "delete_terminal"]
)
def test_a_start_that_fails_at_once_is_reported_once(client, provider, monkeypatch, moment):
    provider.initialize.side_effect = RuntimeError("program not found")
    if moment:
        _open_the_wait_after(monkeypatch, ts, moment)
    worker = _create(client)
    (notice,) = _heard(worker)
    assert "failed to initialize: program not found" in notice
    assert db.list_open_edges_out_of(CALLER) == []


def test_a_worker_deleted_before_the_wait_opens_is_reported_as_ended(client, provider, monkeypatch):
    create = db.create_delegation_edge
    monkeypatch.setattr(
        main,
        "create_delegation_edge",
        lambda caller, worker, source, **kwargs: (
            ts.delete_terminal(worker, end_reason="deleted"),
            create(caller, worker, source, **kwargs),
        )[1],
    )
    worker = _create(client)
    (notice,) = _heard(worker)
    assert notice.startswith("[CAO worker ended]") and worker in notice
    assert db.list_open_edges_out_of(CALLER) == []


def _cut_off_create(state):
    """The server stopped after it stored the worker and before it opened the wait."""
    fingerprint = ts._request_fingerprint(
        provider="claude_code",
        agent_profile="developer",
        session_name="cao-s",
        working_directory=None,
        caller_id=CALLER,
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
        OLD_WORKER,
        "cao-s",
        "worker",
        "claude_code",
        agent_profile="developer",
        caller_id=CALLER,
        initial_delivery={"state": state},
        request_fingerprint=fingerprint,
        idempotency_key=ts._scoped_idempotency_key(KEY, fingerprint),
    )
    assert asyncio.run(ts.recover_interrupted_initial_deliveries())
    svc.recover_waits_after_restart()


@pytest.mark.parametrize("state", ["delivered", "pending"])
def test_a_create_repeated_after_a_server_stop(client, provider, state):
    _cut_off_create(state)
    for _ in range(2):
        assert _create(client, idempotency_key=KEY) == OLD_WORKER
        (notice,) = _heard(OLD_WORKER)
    if state == "pending":  # cut off: #1954 reports that
        assert notice.startswith("[CAO delivery failed] cao-server restarted")
    else:
        assert notice.startswith("[CAO auto-forward]")
    assert db.list_open_edges_out_of(CALLER) == []


@pytest.mark.parametrize("state", ["delivered", "pending"])
@pytest.mark.parametrize("arrived", [True, False])
def test_a_repeated_create_finds_the_answer_that_came_before(client, provider, state, arrived):
    _cut_off_create(state)
    answer = db.create_inbox_message(OLD_WORKER, CALLER, "the answer").id
    if arrived:
        db.update_message_status(answer, MessageStatus.DELIVERED)
    _create(client, idempotency_key=KEY)
    if not arrived:
        assert _heard(OLD_WORKER) == []
        db.update_message_status(answer, MessageStatus.DELIVERED)
        db.close_edges_replied_by([answer])
    assert _heard(OLD_WORKER) == []
    assert db.list_open_edges_out_of(CALLER) == []


def test_a_create_without_a_task_waits_for_the_first_message(client, provider):
    worker = _create(client, task=None, defer_init="false")
    assert _heard(worker) == []
    (wait,) = db.list_open_edges_out_of(CALLER)

    sent = db.create_inbox_message(CALLER, worker, TASK).id
    svc.on_send_message(CALLER, worker, sent, expect_reply=False)
    db.update_message_status(sent, MessageStatus.DELIVERED)
    db.mark_message_edges_delivered([sent])

    (notice,) = _heard(worker)
    assert notice.startswith("[CAO auto-forward]")
    assert db.list_open_edges_out_of(CALLER) == []
    assert db.find_any_edge(CALLER, worker).id == wait.id


def test_the_create_survives_a_database_that_is_locked_once(client, provider, monkeypatch):
    create, tries = db.create_delegation_edge, []

    def locked_once(*args, **kwargs):
        tries.append(args)
        if len(tries) == 1:
            raise OperationalError("INSERT", {}, Exception("database is locked"))
        return create(*args, **kwargs)

    monkeypatch.setattr(main, "create_delegation_edge", locked_once)
    worker = _create(client)
    assert len(tries) == 2
    assert len(_heard(worker)) == 1
    assert db.list_open_edges_out_of(CALLER) == []
