"""A notice that CAO wrote never counts as the worker's answer (#1929).

CAO stores a "[CAO delivery failed]" notice with the receiver of the failed
message as its sender. S waits for W here, and such a notice about W reaches S
while W's real reply is still queued.
"""

from test.services.test_delegation_callback_service import live  # noqa: F401
from test.services.test_delegation_callback_service import (
    S,
    W,
    _armed,
    _failure_notices,
    _send,
)
from test.services.test_inbox_mark_read import busy  # noqa: F401
from test.services.test_inbox_mark_read import (
    _fail_next,
    _forwards,
    _mark,
    _status,
    _stop,
    _type_next,
    _typed,
)

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import (
    count_open_edges_by_caller,
    list_open_edges_out_of,
    update_message_status,
)
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import delegation_callback_service as svc

pytestmark = pytest.mark.usefixtures("isolated_memory_db")


@pytest.fixture
def owed(busy):  # noqa: F811
    """S waits for W; one more message to W failed; W's reply is queued behind that notice."""
    _armed(S, W)
    _send(S, W, "one more thing")
    _fail_next(busy, W)
    (busy.notice,) = _failure_notices(S)
    busy.reply = _send(W, S, "the answer")
    return busy


def _typed_notice(owed):
    _type_next(owed, S)
    assert "[CAO delivery failed]" in _typed(owed)[-1]


def _marked_as_read(owed):
    _status(owed, TerminalStatus.PROCESSING)
    assert _mark(S, owed.notice.id) == [owed.notice.id]


def _settled_by_the_sweep(owed):
    """The server stopped between typing the notice and settling what it answers."""
    update_message_status(owed.notice.id, MessageStatus.DELIVERED)
    svc.settle_stale_reply_marks()


def _repaired_at_the_start(owed):
    """As above, and W's reply was not linked yet either."""
    with database.SessionLocal() as db:
        db.query(database.DelegationEdgeModel).update({"reply_message_id": None})
        db.commit()
    update_message_status(owed.notice.id, MessageStatus.DELIVERED)
    svc.recover_waits_after_restart()
    svc.settle_stale_reply_marks()


@pytest.mark.parametrize(
    "gets_notice", [_typed_notice, _marked_as_read, _settled_by_the_sweep, _repaired_at_the_start]
)
class TestAnotherMessagesFailure:
    def test_the_wait_ends_with_the_reply(self, owed, gets_notice):
        gets_notice(owed)

        (wait,) = list_open_edges_out_of(S)
        assert wait.reply_message_id == owed.reply
        assert count_open_edges_by_caller() == {S: 1}

        _type_next(owed, S)
        assert "the answer" in _typed(owed)[-1]
        assert list_open_edges_out_of(S) == []
        assert count_open_edges_by_caller() == {}
        assert _stop(owed, W) == 0

    def test_a_reply_that_fails_leaves_the_wait(self, owed, gets_notice):
        """W is told and can send it again; if it stops instead, S hears that, once."""
        gets_notice(owed)
        _fail_next(owed, S)

        assert len(_failure_notices(W)) == 1
        assert len(list_open_edges_out_of(S)) == 1
        _type_next(owed, W)
        assert _stop(owed, W) == 1
        assert len(_forwards(S)) == 1
        assert list_open_edges_out_of(S) == []


def test_a_notice_about_the_workers_own_lost_reply_still_ends_the_wait(busy):  # noqa: F811
    """W has ended and its reply failed: that notice carries the reply, and nothing follows it."""
    _armed(S, W)
    _send(W, S, "the final answer")
    svc.handle_worker_ended(W, "was deleted")
    database.delete_terminal(W, end_reason="deleted")
    _fail_next(busy, S)

    (notice,) = _failure_notices(S)
    assert "the final answer" in notice.message
    assert list_open_edges_out_of(S) == []
    _type_next(busy, S)
    assert "the final answer" in _typed(busy)[-1]


@pytest.mark.parametrize("delivered", [_mark, None], ids=["marked", "typed"])
def test_an_earlier_reply_still_ends_the_wait(busy, delivered):  # noqa: F811
    """Only notices stop counting: any message that W wrote is an answer, as before."""
    _armed(S, W)
    first = _send(W, S, "first part")
    _send(W, S, "second part")
    _mark(S, first) if delivered else _type_next(busy, S)
    assert list_open_edges_out_of(S) == []
