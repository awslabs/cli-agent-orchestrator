"""``GET /needs-you`` on the Herdr backends (review of #1761, finding F1).

On tmux the status is the status monitor's cached reading. On an event-inbox backend (Herdr, Herdr
app) nothing feeds that cache, so every terminal read ``None`` and a blocked pane was never listed
while the route still answered 200. There the status is the latest ``launch_status_events`` row of
the terminal's CURRENT launch, which both Herdr services write whenever a pane's state changes
between working, blocked, done and idle. It stays a
database read: no shell-out, no pane read.

These tests drive the REAL recorders (``HerdrInboxService._record_agent_status`` and
``HerdrAppInboxService._on_status``), so a change to what they write breaks them.
"""

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from test.services.test_needs_you import (  # noqa: F401  (fixtures and helpers)
    WAITING,
    _at,
    _by_id,
    _iso,
    _items,
    launches,
    world,
)
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend
from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import herdr_app_inbox_service, terminal_service
from cli_agent_orchestrator.services.herdr_app_inbox_service import HerdrAppInboxService
from cli_agent_orchestrator.services.herdr_inbox_service import HerdrInboxService

BACKENDS = {"herdr": HerdrBackend, "herdr-app": HerdrAppBackend}


class _Signals:
    """Feeds status events through the real service of the backend under test."""

    def __init__(self, kind: str, monkeypatch) -> None:
        self.kind = kind
        self.clock = {"now": _at(0)}
        self.service = self._fresh_service(monkeypatch)
        self._monkeypatch = monkeypatch

    def _fresh_service(self, monkeypatch):
        if self.kind == "herdr":
            return HerdrInboxService()
        monkeypatch.setattr(herdr_app_inbox_service, "_note_activity", lambda _tid: None)
        clock = self.clock

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock["now"]

        monkeypatch.setattr(herdr_app_inbox_service, "datetime", _Clock)
        return HerdrAppInboxService(
            SimpleNamespace(home_label="home", herdr_app_session="s"), lambda _tid: None
        )

    def restart(self) -> None:
        """A new cao-server process: the service's own memory of what it wrote is gone."""
        self.service = self._fresh_service(self._monkeypatch)

    def event(self, terminal_id: str, state: str, seconds: float) -> None:
        """``state`` is what the backend reports: working, blocked, idle or done."""
        self.clock["now"] = _at(seconds)
        if self.kind == "herdr":
            asyncio.run(self.service._record_agent_status(terminal_id, state, _at(seconds)))
        else:
            asyncio.run(self.service._on_status(terminal_id, {"state": state}))


@pytest.fixture(params=sorted(BACKENDS))
def herdr(request, world, monkeypatch) -> _Signals:
    monkeypatch.setattr(registry, "_backend", object.__new__(BACKENDS[request.param]))
    return _Signals(request.param, monkeypatch)


def _terminal(world, terminal_id: str = "aaaa0001") -> None:
    world.add_terminal(terminal_id, None)  # nothing in the cache, as on every Herdr backend


# ---------------------------------------------------------------------------
# A blocked Herdr terminal is listed, and leaves when the next status says so
# ---------------------------------------------------------------------------


def test_both_herdr_backends_are_event_inbox_backends():
    for backend in BACKENDS.values():
        assert object.__new__(backend).supports_event_inbox() is True


def test_a_blocked_terminal_is_listed_with_the_time_it_became_blocked(world, herdr):
    _terminal(world)
    herdr.event("aaaa0001", "working", 10)
    herdr.event("aaaa0001", "blocked", 60)

    assert _items() == [{"kind": "worker_question", "id": "aaaa0001", "waiting_since": _iso(60)}]


def test_the_status_rows_are_the_only_source_the_cache_is_ignored(world, herdr):
    """On Herdr the monitor's cache is empty; a stale cached value must not decide either."""
    _terminal(world)
    herdr.event("aaaa0001", "working", 10)
    world.live["aaaa0001"] = TerminalStatus.WAITING_USER_ANSWER

    assert _items() == []


def test_the_terminal_leaves_the_list_when_the_next_row_is_not_waiting(world, herdr):
    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)
    assert [item["id"] for item in _items()] == ["aaaa0001"]

    herdr.event("aaaa0001", "working", 40)

    assert _items() == []


def test_a_new_question_after_an_answer_gets_a_new_time(world, herdr):
    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)
    herdr.event("aaaa0001", "working", 40)
    herdr.event("aaaa0001", "blocked", 90)

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(90)


@pytest.mark.parametrize("state", ["idle", "done"])
def test_idle_and_done_are_not_waiting(world, herdr, state):
    _terminal(world)
    herdr.event("aaaa0001", state, 10)

    assert _items() == []


def test_a_terminal_with_no_row_at_all_is_not_listed(world, herdr):
    _terminal(world)

    assert _items() == []


def test_several_terminals_are_judged_separately(world, herdr):
    for terminal_id in ("aaaa0001", "bbbb0002", "cccc0003"):
        _terminal(world, terminal_id)
    herdr.event("aaaa0001", "blocked", 30)
    herdr.event("bbbb0002", "working", 31)
    herdr.event("cccc0003", "blocked", 10)

    assert [(i["id"], i["waiting_since"]) for i in _items()] == [
        ("cccc0003", _iso(10)),
        ("aaaa0001", _iso(30)),
    ]


def test_a_deleted_terminal_leaves_the_list(world, herdr):
    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)

    assert database.delete_terminal("aaaa0001", end_reason="deleted") is True

    assert _items() == []


# ---------------------------------------------------------------------------
# A row from an earlier launch of the same terminal id never counts
# ---------------------------------------------------------------------------


def test_a_row_of_an_earlier_launch_never_counts(world, herdr, launches):
    _terminal(world)
    launches.start("aaaa0001", 0)
    herdr.event("aaaa0001", "blocked", 10)  # the old terminal, deleted while blocked
    launches.end("aaaa0001", 20)
    launches.start("aaaa0001", 100)  # the same id is issued again

    assert _items() == [], "the new launch has written nothing yet"

    herdr.event("aaaa0001", "working", 110)
    assert _items() == []

    herdr.event("aaaa0001", "blocked", 120)
    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(120)


def test_an_unfinalized_earlier_launch_does_not_count_either(world, herdr, launches):
    _terminal(world)
    launches.start("aaaa0001", 0)
    herdr.event("aaaa0001", "blocked", 10)
    launches.start("aaaa0001", 100)  # the first launch was never closed

    assert _items() == []


def test_known_limit_a_row_written_before_the_new_launch_record_is_dropped(world, herdr, launches):
    """Answers the open question on #1761: can a new launch's first status row predate its record?

    Yes, on the synchronous path: ``terminal_service.create_terminal`` awaits
    ``provider.initialize()`` before it writes the launch record, so a status written during
    initialization is older than ``launch_records.created_at``. It matters only when the id was
    used before AND the earlier launch was never finalized, because only then does the window open
    at the new record's ``created_at``. This pins the limit; it is not a promise.
    """
    _terminal(world)
    launches.start("aaaa0001", 0)
    launches.start("aaaa0001", 100)  # earlier launch never finalized
    herdr.event("aaaa0001", "blocked", 90)  # written during initialization, before the record

    assert _items() == []


# ---------------------------------------------------------------------------
# What a terminal's row says is not the whole story
# ---------------------------------------------------------------------------


def _fail_initialization(terminal_id: str) -> None:
    with database.SessionLocal() as db:
        row = db.query(database.TerminalModel).filter_by(id=terminal_id).one()
        row.deferred_init_failure_json = json.dumps({"kind": "init_failed"})
        db.commit()


def test_a_durable_init_failure_reads_as_error_not_waiting(world, herdr):
    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)
    _fail_initialization("aaaa0001")

    assert _items() == []


def test_status_of_row_keeps_the_rules_live_status_of_row_has():
    row = {"id": "aaaa0001"}
    failed = {"id": "aaaa0001", "deferred_init_failure": {"kind": "init_failed"}}
    external = {"id": "aaaa0001", "deferred_init_external_owner": True}

    def reading(status):
        return lambda: status

    assert terminal_service.status_of_row(failed, reading(TerminalStatus.IDLE)) == "error"
    assert terminal_service.status_of_row(row, reading(None)) is None
    assert terminal_service.status_of_row(external, reading(TerminalStatus.ERROR)) == "unknown"
    assert terminal_service.status_of_row({}, reading(TerminalStatus.IDLE)) is None
    assert terminal_service.status_of_row({"id": ""}, reading(TerminalStatus.IDLE)) is None


def test_the_initial_message_mask_applies_to_a_completable_row_but_never_hides_waiting(
    monkeypatch,
):
    monkeypatch.setattr(terminal_service, "initial_delivery_pending", lambda _tid: True)
    row = {"id": "aaaa0001"}

    def reading(status):
        return lambda: status

    assert terminal_service.status_of_row(row, reading(TerminalStatus.COMPLETED)) == "unknown"
    assert terminal_service.status_of_row(row, reading(TerminalStatus.IDLE)) == "unknown"
    assert (
        terminal_service.status_of_row(row, reading(TerminalStatus.WAITING_USER_ANSWER)) == WAITING
    )


def test_a_blocked_terminal_is_listed_even_while_its_initial_message_is_pending(
    world, herdr, monkeypatch
):
    monkeypatch.setattr(terminal_service, "initial_delivery_pending", lambda _tid: True)
    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)

    assert [item["id"] for item in _items()] == ["aaaa0001"]


def test_a_status_value_the_enum_does_not_know_reads_as_no_status(world, herdr):
    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)
    database.record_launch_status_event("aaaa0001", "from-a-newer-version", observed_at=_at(20))

    assert _items() == []


# ---------------------------------------------------------------------------
# A database fault is a 503, never a short list
# ---------------------------------------------------------------------------


def test_a_fault_reading_the_rows_is_reported_not_hidden(world, herdr, monkeypatch):
    from cli_agent_orchestrator.services import needs_you

    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)

    def broken(*_a, **_k):
        raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    monkeypatch.setattr(database, "get_latest_status", broken)

    with pytest.raises(needs_you.NeedsYouUnavailable):
        needs_you.collect()


# ---------------------------------------------------------------------------
# tmux is unchanged, and must not fall back to old rows
# ---------------------------------------------------------------------------


def test_a_tmux_terminal_with_no_cached_status_is_not_listed_from_an_old_row(world):
    """The cache is the monitor's last APPLIED reading; the rows are a log it writes from a queue.

    Right after a restart the cache is empty, and the last row may be hours old for a pane that was
    answered while the server was down. Nothing corrects it until the monitor reads the pane again,
    which is cheap and correct. Reading the row instead would list a terminal that may not be
    waiting. So tmux keeps asking the cache only.
    """
    world.add_terminal("aaaa0001", None)
    world.record("aaaa0001", WAITING, 10)

    assert _items() == []


def test_a_tmux_terminal_is_listed_from_the_cache_even_when_its_rows_say_otherwise(world):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", "processing", 10)

    assert [item["id"] for item in _items()] == ["aaaa0001"]


def test_a_tmux_terminal_reads_the_cache_and_never_the_rows_for_its_status(world, monkeypatch):
    def forbidden(*_a, **_k):
        raise AssertionError("tmux must not read status rows for the status")

    monkeypatch.setattr(database, "get_latest_status", forbidden)
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 10)

    assert [item["id"] for item in _items()] == ["aaaa0001"]


# ---------------------------------------------------------------------------
# After a cao-server restart, and when an event was missed
# ---------------------------------------------------------------------------


def test_after_a_restart_a_still_blocked_pane_keeps_its_time_or_stays_listed(world, herdr):
    """Herdr rewrites each pane's current status when it reconnects (the settled-pane sweep, which
    calls ``_record_agent_status`` with an empty dedupe table). Herdr app has no such step, but its
    last row is still there. Either way a pane that is still blocked stays listed with its time."""
    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)

    herdr.restart()
    if herdr.kind == "herdr":
        herdr.event("aaaa0001", "blocked", 3600)  # the sweep writes the pane's current status

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(10)


def test_after_a_herdr_restart_an_answer_given_while_down_leaves_the_list(world, monkeypatch):
    """The Herdr service writes the pane's current status at reconnect, so the stale row is replaced."""
    monkeypatch.setattr(registry, "_backend", object.__new__(HerdrBackend))
    first = HerdrInboxService()
    _terminal(world)
    asyncio.run(first._record_agent_status("aaaa0001", "blocked", _at(10)))
    assert [item["id"] for item in _items()] == ["aaaa0001"]

    after_restart = HerdrInboxService()  # a new process: nothing remembered
    asyncio.run(after_restart._record_agent_status("aaaa0001", "working", _at(3600)))

    assert _items() == []


def test_known_limit_herdr_app_does_not_rewrite_statuses_at_reconnect(world, monkeypatch):
    """Herdr app records a status only on a ``status`` event; ``load_snapshot`` and the ``missed``
    handler remap addresses and reconcile rows, and write no status. A pane answered while the
    server was down (or during a gap the stream reported as ``missed``) stays listed until its next
    status event. Pinned as a limit."""
    monkeypatch.setattr(registry, "_backend", object.__new__(HerdrAppBackend))
    signals = _Signals("herdr-app", monkeypatch)
    _terminal(world)
    signals.event("aaaa0001", "blocked", 10)

    signals.restart()  # the pane is answered now, but no event reaches the new process

    assert [item["id"] for item in _items()] == ["aaaa0001"]
    signals.event("aaaa0001", "working", 3600)  # the next event corrects it
    assert _items() == []


def test_known_limit_a_status_write_that_failed_leaves_the_previous_row_in_force(
    world, herdr, monkeypatch
):
    """``record_launch_status_event`` swallows a failed write, and Herdr drops that transition
    rather than retrying (its dedupe entry already moved). The earlier row then decides."""
    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)

    real = database.record_launch_status_event

    def failing_write(*_a, **_k):
        return None

    monkeypatch.setattr(database, "record_launch_status_event", failing_write)
    herdr.event("aaaa0001", "working", 40)  # lost
    monkeypatch.setattr(database, "record_launch_status_event", real)

    assert [item["id"] for item in _items()] == ["aaaa0001"]


# ---------------------------------------------------------------------------
# A state CAO does not map writes no row (review of #1761, round 2)
# ---------------------------------------------------------------------------

# Both services map only working, blocked, done and idle (``HERDR_AGENT_STATUS_TO_TERMINAL_STATUS``
# and ``HC_STATUS_TO_TERMINAL_STATUS``). Anything else writes nothing and leaves the service's own
# record of the last status where it was. ``unknown`` is what Herdr reports for a pane it cannot
# identify (a launch wrapped in ``podman exec`` or ``docker exec``); ``error`` is deliberately
# unmapped on Herdr app.
UNMAPPED = ["unknown", "error"]


@pytest.mark.parametrize("state", UNMAPPED)
def test_known_limit_a_pane_that_was_never_mapped_is_not_listed(world, herdr, state):
    """A pane that only ever reports an unmapped state gets no row, so it is never listed. The
    monitor's cache is ignored on these backends, so even a cache that says waiting (the nearest
    stand-in here for ``GET /terminals/{id}`` reading a prompt off the screen) does not list it."""
    _terminal(world)
    world.live["aaaa0001"] = TerminalStatus.WAITING_USER_ANSWER

    herdr.event("aaaa0001", state, 10)
    herdr.event("aaaa0001", state, 40)

    assert _row_count(world.path) == 0
    assert database.get_latest_status(["aaaa0001"]) == {"aaaa0001": None}
    assert _items() == []


@pytest.mark.parametrize("state", UNMAPPED)
def test_known_limit_a_blocked_pane_that_moves_to_an_unmapped_state_stays_listed(
    world, herdr, state
):
    """The move writes no row, so the blocked row stays in force and keeps its time. A repeat of
    ``blocked`` writes nothing either (the service's own record still says blocked), and the first
    mapped state after that is what takes the terminal off the list."""
    _terminal(world)
    herdr.event("aaaa0001", "blocked", 10)

    herdr.event("aaaa0001", state, 40)

    assert _row_count(world.path) == 1
    assert _items() == [{"kind": "worker_question", "id": "aaaa0001", "waiting_since": _iso(10)}]

    herdr.event("aaaa0001", "blocked", 70)  # same as the last mapped status: no new row

    assert _row_count(world.path) == 1
    assert _items() == [{"kind": "worker_question", "id": "aaaa0001", "waiting_since": _iso(10)}]

    herdr.event("aaaa0001", "working", 100)  # a mapped state is recorded and decides again

    assert _row_count(world.path) == 2
    assert _items() == []


# ---------------------------------------------------------------------------
# database.get_latest_status
# ---------------------------------------------------------------------------


def test_get_latest_status_returns_the_newest_row_of_each_terminal(world):
    world.record("aaaa0001", "processing", 1)
    world.record("aaaa0001", WAITING, 2)
    world.record("bbbb0002", WAITING, 3)
    world.record("bbbb0002", "idle", 4)

    assert database.get_latest_status(["aaaa0001", "bbbb0002", "cccc0003"]) == {
        "aaaa0001": WAITING,
        "bbbb0002": "idle",
        "cccc0003": None,
    }


def test_get_latest_status_of_nothing_is_nothing(world):
    assert database.get_latest_status([]) == {}


def test_get_latest_status_orders_by_row_id_not_by_clock(world):
    """One writer appends the rows, so id is the transition order; a skewed clock cannot reorder."""
    world.record("aaaa0001", WAITING, 100)
    world.record("aaaa0001", "processing", 50)

    assert database.get_latest_status(["aaaa0001"]) == {"aaaa0001": "processing"}


def test_get_latest_status_does_not_write(world):
    world.record("aaaa0001", WAITING, 1)
    before = _row_count(world.path)

    database.get_latest_status(["aaaa0001"])

    assert _row_count(world.path) == before


def _row_count(path) -> int:
    from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

    with closing_transaction(sqlite3.connect(str(path))) as conn:
        return conn.execute("SELECT COUNT(*) FROM launch_status_events").fetchone()[0]


def test_the_two_readers_share_one_launch_window(world, launches):
    """``get_waiting_since`` and ``get_latest_status`` must cut the rows at the same place."""
    launches.start("aaaa0001", 0)
    world.record("aaaa0001", WAITING, 10)
    launches.end("aaaa0001", 20)
    launches.start("aaaa0001", 100)
    world.record("aaaa0001", WAITING, 110)

    assert database.get_latest_status(["aaaa0001"]) == {"aaaa0001": WAITING}
    assert database.get_waiting_since(["aaaa0001"], WAITING) == {
        "aaaa0001": _at(110).replace(tzinfo=timezone.utc)
    }
