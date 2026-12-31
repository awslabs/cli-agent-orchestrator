"""Creates repeated at the same time on one idempotency key tell the caller once.

A client that times out can repeat ``POST /sessions/{name}/terminals`` while its last repeat
still runs. The requests share one event loop here. The real app, database file, edge rules
and delivery run. Only the pane is simulated.
"""

import asyncio
from test.api.test_cut_off_first_task_notice import (  # noqa: F401
    CUT_OFF,
    FORWARD,
    KEY,
    TASK,
    WORKER,
    _answers_in_plain_text,
    _follow_up,
    _restart,
    _send,
    _stored_worker,
    _told,
    cut_off,
)
from test.services.test_two_callers_one_answer import C, pane  # noqa: F401

import httpx
import pytest

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.models.delegation import EdgeSource, EdgeState
from cli_agent_orchestrator.services import delegation_callback_service as svc


def _repeat_at_once(client, count):
    """Send ``count`` equal creates on one event loop; each must return the stored worker."""

    async def requests():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as http:
            return await asyncio.gather(
                *(
                    http.post(
                        "/sessions/s/terminals",
                        params={
                            "agent_profile": "developer",
                            "provider": "claude_code",
                            "caller_id": C,
                            "defer_init": "true",
                            "expect_callback": "true",
                            "idempotency_key": KEY,
                        },
                        json={
                            "initial_message": TASK,
                            "initial_message_orchestration_type": "assign",
                        },
                    )
                    for _ in range(count)
                )
            )

    responses = asyncio.run(requests())
    assert [r.status_code for r in responses] == [201] * count, [r.text for r in responses]
    assert {r.json()["id"] for r in responses} == {WORKER}


def _edges(source=EdgeSource.ASSIGN):
    with db.SessionLocal() as session:
        rows = session.query(db.DelegationEdgeModel).filter_by(
            caller_id=C, worker_id=WORKER, source=source.value
        )
        return [row.state for row in rows]


def _all_look_before_any_opens(monkeypatch, count):
    """Hold every request after its look for an edge until all ``count`` have looked."""
    look, looked, all_looked = main.find_any_edge, [], asyncio.Event()
    to_thread = asyncio.to_thread

    async def held(func, /, *args, **kwargs):
        result = await to_thread(func, *args, **kwargs)
        if func is look:
            looked.append(result)
            if len(looked) == count:
                all_looked.set()
            await asyncio.wait_for(all_looked.wait(), 20)
        return result

    monkeypatch.setattr(main.asyncio, "to_thread", held)
    return looked


@pytest.mark.parametrize("count", [2, 6])
def test_repeats_at_the_same_time_send_one_notice(
    client, cut_off, monkeypatch, count
):  # noqa: F811
    with monkeypatch.context() as patch:
        looked = _all_look_before_any_opens(patch, count)
        _repeat_at_once(client, count)
    assert looked == [None] * count
    assert _told() == [CUT_OFF]
    assert _edges() == [EdgeState.WORKER_ENDED.value]


@pytest.mark.parametrize("run", range(20))
@pytest.mark.parametrize("count", [2, 6])
def test_repeats_in_their_natural_order_send_one_notice(client, cut_off, count, run):  # noqa: F811
    _repeat_at_once(client, count)
    assert _told() == [CUT_OFF]
    assert _edges() == [EdgeState.WORKER_ENDED.value]


@pytest.mark.parametrize("count", [2, 6])
def test_a_follow_up_keeps_its_own_wait(client, cut_off, count):  # noqa: F811
    _follow_up(cut_off)
    _repeat_at_once(client, count)
    assert _told() == [CUT_OFF]
    assert _edges() == [EdgeState.WORKER_ENDED.value]
    assert _edges(EdgeSource.SEND_MESSAGE) == [EdgeState.OPEN.value]


def test_repeats_one_after_the_other_send_one_notice(client, cut_off):  # noqa: F811
    for _ in range(4):
        _repeat_at_once(client, 1)
        assert _told() == [CUT_OFF]
        assert _edges() == [EdgeState.WORKER_ENDED.value]


@pytest.mark.parametrize("count", [1, 2, 6])
def test_a_task_that_was_delivered_has_one_wait(client, pane, monkeypatch, count):  # noqa: F811
    _stored_worker(pane, "delivered")
    with monkeypatch.context() as patch:
        _all_look_before_any_opens(patch, count)
        _repeat_at_once(client, count)
    assert _told() == []
    assert _edges() == [EdgeState.OPEN.value]
    _answers_in_plain_text(pane)
    assert _told() == [FORWARD]
    assert db.list_open_edges_into(WORKER) == []


def _duplicates(count):
    """Open ``count`` assign edges for the pair, as overlapping creates once did."""
    for _ in range(count):
        db.create_delegation_edge(C, WORKER, EdgeSource.ASSIGN)
    assert _edges() == [EdgeState.OPEN.value] * count


@pytest.mark.parametrize("count", [1, 2, 3])
def test_duplicates_found_at_a_restart_send_one_notice(client, cut_off, count):  # noqa: F811
    _duplicates(count)
    _restart()
    _repeat_at_once(client, 1)
    assert _told() == [CUT_OFF]
    assert _edges() == [EdgeState.WORKER_ENDED.value] * count


@pytest.mark.parametrize("count", [1, 2, 3])
def test_duplicates_found_by_a_repeat_send_one_notice(
    client, cut_off, monkeypatch, count
):  # noqa: F811
    """The repeat looks before the duplicates are stored, so it goes on to close them."""
    look = main.find_any_edge

    def look_first(*args):
        found = look(*args)
        _duplicates(count)
        return found

    with monkeypatch.context() as patch:
        patch.setattr(main, "find_any_edge", look_first)
        _repeat_at_once(client, 1)
    assert _told() == [CUT_OFF]
    assert _edges() == [EdgeState.WORKER_ENDED.value] * count


@pytest.mark.parametrize("count", [2, 3])
def test_two_closers_of_the_same_duplicates_send_one_notice(
    cut_off, monkeypatch, count
):  # noqa: F811
    """The second closer runs to its end after the first has listed the edges."""
    _duplicates(count)
    listed, told = svc.list_unarmed_assign_edges, []

    def overtaken(worker_id):
        edges = listed(worker_id)
        monkeypatch.setattr(svc, "list_unarmed_assign_edges", listed)
        told.append(svc.handle_task_never_delivered(worker_id))
        return edges

    monkeypatch.setattr(svc, "list_unarmed_assign_edges", overtaken)
    told.append(svc.handle_task_never_delivered(WORKER))
    assert told == [1, 0]
    assert _told() == [CUT_OFF]
    assert _edges() == [EdgeState.WORKER_ENDED.value] * count


@pytest.mark.parametrize("unmarked", [1, 2])
@pytest.mark.parametrize("restarted", [True, False], ids=["restart", "live"])
def test_a_reply_on_its_way_to_the_oldest_duplicate_leaves_no_other_open(
    cut_off, restarted, unmarked
):  # noqa: F811
    """No current code stores this: a new edge takes over the mark. The rows are seeded."""
    _duplicates(1)
    reply = _send(WORKER, C, "all done")
    (marked,) = db.list_open_edges_into(WORKER)
    assert marked.reply_message_id == reply.id
    newer = [db.create_delegation_edge(C, WORKER, EdgeSource.ASSIGN).id for _ in range(unmarked)]
    with db.SessionLocal() as session:
        session.query(db.DelegationEdgeModel).filter(db.DelegationEdgeModel.id.in_(newer)).update(
            {"reply_message_id": None}, synchronize_session=False
        )
        session.commit()

    if restarted:
        _restart()
    else:
        assert svc.handle_task_never_delivered(WORKER) == 1
    ended = [EdgeState.WORKER_ENDED.value] * unmarked
    assert _edges() == [EdgeState.OPEN.value, *ended]
    assert _told() == [CUT_OFF]
    (left,) = db.list_open_edges_into(WORKER)
    assert (left.id, left.reply_message_id) == (marked.id, reply.id)

    # The reply ends the wait that it was marked on, and nothing more is reported.
    assert svc.handle_task_never_delivered(WORKER) == 0
    cut_off.monitor.notify_input_sent(C)
    cut_off.answers("at the prompt", C)
    cut_off.box.deliver_pending(C)
    _restart()
    assert _edges() == [EdgeState.REPLIED.value, *ended]
    assert _told() == [CUT_OFF]
