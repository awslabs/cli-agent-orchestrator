"""The "needs you" list: what is waiting for a person right now (issue #1669, first step).

Two sources, one list. A terminal waiting on a person is read from the live status and timed from
``launch_status_events``. A plan waiting for approval is read from ``workflow_plan_request``,
which stays open while ``workflow_plan_approval`` has no row for that plan.

The list is content-free: kind, id and when the wait began. It never carries a prompt, an answer,
an input or a plan.
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Optional

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import approval_store
from cli_agent_orchestrator.services import status_monitor as status_monitor_module
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

T0 = datetime(2026, 10, 1, 12, 0, 0, tzinfo=timezone.utc)
WAITING = TerminalStatus.WAITING_USER_ANSWER.value
PLAN_A = "plan-v1:" + "a" * 64
PLAN_B = "plan-v1:" + "b" * 64


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _iso(seconds: float) -> str:
    return _at(seconds).isoformat()


@pytest.fixture
def world(tmp_path, monkeypatch, request) -> SimpleNamespace:
    """A throwaway database plus an empty in-memory status table."""
    from cli_agent_orchestrator.services import plan_requests

    path = tmp_path / "needs-you.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    request.addfinalizer(engine.dispose)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    monkeypatch.setattr(approval_store, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(plan_requests, "DATABASE_FILE", path, raising=False)
    database._migrate_workflow_plan_approval()
    database._migrate_workflow_plan_request()
    live: dict = {}
    monkeypatch.setattr(status_monitor_module.status_monitor, "_last_status", live)
    # A tmux-shaped backend, so no test builds a real one. The Herdr tests swap it.
    from cli_agent_orchestrator.backends import registry
    from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend

    monkeypatch.setattr(registry, "_backend", object.__new__(TmuxBackend))

    def add_terminal(terminal_id: str, status: Optional[TerminalStatus]) -> None:
        database.create_terminal(terminal_id, "session-1", "window-1", "kiro_cli")
        if status is not None:
            live[terminal_id] = status

    def record(terminal_id: str, status: str, seconds: float) -> None:
        database.record_launch_status_event(terminal_id, status, observed_at=_at(seconds))

    def request_plan(plan_id: str, name: str, first: str, last: Optional[str] = None) -> None:
        with closing_transaction(sqlite3.connect(str(path))) as conn:
            conn.execute(
                "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)",
                (plan_id, name, first, last or first),
            )

    return SimpleNamespace(
        path=path,
        live=live,
        add_terminal=add_terminal,
        record=record,
        request_plan=request_plan,
    )


def _items():
    from cli_agent_orchestrator.services import needs_you

    return needs_you.collect()


def _by_id(items):
    return {item["id"]: item for item in items}


# ---------------------------------------------------------------------------
# 7. A waiting terminal shows when it started waiting
# ---------------------------------------------------------------------------


def test_a_waiting_terminal_shows_when_it_started_waiting_not_when_read(world):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", "processing", 0)
    world.record("aaaa0001", WAITING, 60)

    assert _items() == [{"kind": "worker_question", "id": "aaaa0001", "waiting_since": _iso(60)}]


def test_a_terminal_with_no_recorded_time_is_still_listed_with_a_null_time(world):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)

    assert _items() == [{"kind": "worker_question", "id": "aaaa0001", "waiting_since": None}]


def test_the_time_is_the_first_row_of_the_latest_unbroken_run_of_waiting_rows(world):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 0)  # an earlier question, since answered
    world.record("aaaa0001", "processing", 10)
    world.record("aaaa0001", WAITING, 20)  # the current question
    world.record("aaaa0001", WAITING, 30)

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(20)


def test_a_waiting_terminal_whose_latest_row_is_not_waiting_has_a_null_time(world):
    """The live status can run ahead of the row writer; the old run is not this wait."""
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 0)
    world.record("aaaa0001", "processing", 10)

    assert _by_id(_items())["aaaa0001"]["waiting_since"] is None


def test_another_terminals_rows_are_not_mixed_in(world):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.add_terminal("bbbb0002", TerminalStatus.WAITING_USER_ANSWER)
    world.record("bbbb0002", WAITING, 5)
    world.record("aaaa0001", WAITING, 50)

    items = _by_id(_items())
    assert items["aaaa0001"]["waiting_since"] == _iso(50)
    assert items["bbbb0002"]["waiting_since"] == _iso(5)


def test_only_a_live_waiting_status_is_listed(world):
    world.add_terminal("aaaa0001", TerminalStatus.IDLE)
    world.add_terminal("bbbb0002", TerminalStatus.PROCESSING)
    world.add_terminal("cccc0003", None)
    world.add_terminal("dddd0004", TerminalStatus.WAITING_USER_ANSWER)
    for terminal_id in ("aaaa0001", "bbbb0002", "cccc0003", "dddd0004"):
        world.record(terminal_id, WAITING, 1)  # old rows alone never make a terminal waiting

    assert [item["id"] for item in _items()] == ["dddd0004"]


def test_an_answered_terminal_disappears_and_a_new_question_gets_a_new_time(world):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 0)
    assert [item["id"] for item in _items()] == ["aaaa0001"]

    world.live["aaaa0001"] = TerminalStatus.PROCESSING
    world.record("aaaa0001", "processing", 30)
    assert _items() == []

    world.live["aaaa0001"] = TerminalStatus.WAITING_USER_ANSWER
    world.record("aaaa0001", WAITING, 90)
    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(90)


def test_a_deleted_terminal_disappears(world):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 0)
    assert [item["id"] for item in _items()] == ["aaaa0001"]

    assert database.delete_terminal("aaaa0001", end_reason="deleted") is True

    assert world.live["aaaa0001"] == TerminalStatus.WAITING_USER_ANSWER, "the monitor is stale"
    assert _items() == []


# ---------------------------------------------------------------------------
# 8. A restart keeps the original time, unless it writes another status in between
# ---------------------------------------------------------------------------


def test_after_a_restart_a_second_waiting_row_keeps_the_original_time(world):
    """The monitor starts empty, so its first reading is written as a transition again."""
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 0)
    world.record("aaaa0001", WAITING, 3600)  # the first reading after the restart

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(0)


def test_a_restart_that_first_writes_unknown_starts_the_wait_again(world):
    """Pins a known limit rather than hiding it.

    ``StatusMonitor._apply_detection_locked`` lets an initial UNKNOWN through when nothing is cached
    (``last is None``), so a restart can write ``unknown`` before it reads the dialog again. That
    breaks the run of waiting rows, and the age restarts at the post-restart row, so the time is
    LATER than the wait. Other cases make it EARLIER (see the lost-write and merged-question tests
    below), so the time is approximate in both directions.
    """
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 0)
    world.record("aaaa0001", "unknown", 3600)
    world.record("aaaa0001", WAITING, 3601)

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(3601)


# ---------------------------------------------------------------------------
# A wait is timed only from rows written since the terminal's CURRENT launch
# ---------------------------------------------------------------------------


@pytest.fixture
def launches(world, monkeypatch):
    """Launch records at chosen times, the way ``compute_busy_seconds`` windows a launch."""
    now = {"at": T0}
    monkeypatch.setattr(database, "_utcnow", lambda: now["at"])

    def start(terminal_id: str, seconds: float) -> None:
        now["at"] = _at(seconds)
        assert database.create_launch_record(
            terminal_id, "session-1", "kiro_cli", "developer", "installed", None, None
        )

    def end(terminal_id: str, seconds: float) -> None:
        now["at"] = _at(seconds)
        database.finalize_launch_records([terminal_id], "deleted")

    return SimpleNamespace(start=start, end=end)


def test_a_reused_terminal_id_does_not_inherit_the_old_terminals_wait(world, launches):
    """The old terminal was deleted while it waited; the new one's first written row is waiting."""
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    launches.start("aaaa0001", 0)
    world.record("aaaa0001", WAITING, 10)  # the old terminal's question
    launches.end("aaaa0001", 20)  # deleted while waiting
    launches.start("aaaa0001", 100)  # a new launch reuses the id
    world.record("aaaa0001", WAITING, 110)  # the new terminal's own question

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(110)


def test_a_late_row_of_the_old_launch_is_not_part_of_the_new_wait(world, launches):
    """The previous launch was never finalized, so the window opens at this launch's creation."""
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    launches.start("aaaa0001", 0)
    world.record("aaaa0001", WAITING, 10)
    launches.start("aaaa0001", 100)
    world.record("aaaa0001", WAITING, 110)

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(110)


def test_a_new_launch_with_no_row_of_its_own_has_a_null_time_not_the_old_one(world, launches):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    launches.start("aaaa0001", 0)
    world.record("aaaa0001", WAITING, 10)
    launches.end("aaaa0001", 20)
    launches.start("aaaa0001", 100)

    assert _by_id(_items())["aaaa0001"]["waiting_since"] is None


def test_the_current_launchs_own_run_is_still_found_across_a_reuse(world, launches):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    launches.start("aaaa0001", 0)
    world.record("aaaa0001", WAITING, 10)
    launches.end("aaaa0001", 20)
    launches.start("aaaa0001", 100)
    world.record("aaaa0001", "processing", 105)
    world.record("aaaa0001", WAITING, 110)
    world.record("aaaa0001", WAITING, 120)

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(110)


def test_a_lost_status_write_makes_the_time_too_early_and_this_is_known(world):
    """Pins a known limit rather than hiding it.

    ``record_launch_status_event`` swallows a failed write. If the ``processing`` row written after
    an answer is lost, the next question joins the old run and the time is the OLD question's. The
    list cannot tell, so the time is approximate and can be too early as well as too late.
    """
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 0)  # the answered question
    # the "processing" row after the answer was lost
    world.record("aaaa0001", WAITING, 7200)  # the current question

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(0)


def test_an_answer_followed_at_once_by_a_new_question_is_one_run(world):
    """The monitor never saw the status in between, so no row separates the two questions."""
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 0)
    world.record("aaaa0001", WAITING, 5)

    assert _by_id(_items())["aaaa0001"]["waiting_since"] == _iso(0)


# ---------------------------------------------------------------------------
# Plan items follow the approval posture
# ---------------------------------------------------------------------------


def _set_require_approval(tmp_path, monkeypatch, value) -> None:
    import json

    from cli_agent_orchestrator.services import settings_service

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({"workflow": {"require_approval": value}}))
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)
    monkeypatch.delenv("CAO_WORKFLOW_REQUIRE_APPROVAL", raising=False)


def test_with_approval_not_required_no_plan_item_is_listed_and_the_row_stays(
    world, tmp_path, monkeypatch
):
    world.request_plan(PLAN_A, "deploy", _iso(10))
    _set_require_approval(tmp_path, monkeypatch, False)

    assert _items() == []
    with closing_transaction(sqlite3.connect(str(world.path))) as conn:
        assert conn.execute("SELECT plan_id FROM workflow_plan_request").fetchall() == [(PLAN_A,)]


def test_turning_approval_back_on_shows_the_stored_request_again(world, tmp_path, monkeypatch):
    world.request_plan(PLAN_A, "deploy", _iso(10))
    _set_require_approval(tmp_path, monkeypatch, False)
    assert _items() == []

    _set_require_approval(tmp_path, monkeypatch, True)

    assert [item["id"] for item in _items()] == [PLAN_A]


def test_with_approval_not_required_a_waiting_terminal_is_still_listed(
    world, tmp_path, monkeypatch
):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.request_plan(PLAN_A, "deploy", _iso(10))
    _set_require_approval(tmp_path, monkeypatch, False)

    assert [item["id"] for item in _items()] == ["aaaa0001"]


def test_an_unreadable_posture_keeps_the_plan_items(world, tmp_path, monkeypatch):
    """A broken settings file fails closed everywhere else, so it must not hide a plan here."""
    from cli_agent_orchestrator.services import settings_service

    world.request_plan(PLAN_A, "deploy", _iso(10))
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", broken)
    monkeypatch.delenv("CAO_WORKFLOW_REQUIRE_APPROVAL", raising=False)

    assert [item["id"] for item in _items()] == [PLAN_A]


# ---------------------------------------------------------------------------
# Plan requests
# ---------------------------------------------------------------------------


def test_an_open_plan_request_is_listed_with_its_workflow_and_both_times(world):
    world.request_plan(PLAN_A, "deploy", _iso(10), _iso(500))

    assert _items() == [
        {
            "kind": "plan_approval",
            "id": PLAN_A,
            "waiting_since": _iso(10),
            "workflow_name": "deploy",
            "last_requested_at": _iso(500),
        }
    ]


def test_an_approved_plan_request_is_not_listed(world):
    world.request_plan(PLAN_A, "deploy", _iso(10))
    world.request_plan(PLAN_B, "backup", _iso(20))
    approval_store.grant(PLAN_A, "me")

    assert [item["id"] for item in _items()] == [PLAN_B]


# ---------------------------------------------------------------------------
# One list: oldest first, nothing dropped, nothing but metadata
# ---------------------------------------------------------------------------


def test_the_list_is_oldest_first_across_both_kinds_and_unknown_times_come_last(world):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 300)
    world.add_terminal("bbbb0002", TerminalStatus.WAITING_USER_ANSWER)  # no time recorded
    world.add_terminal("cccc0003", TerminalStatus.WAITING_USER_ANSWER)
    world.record("cccc0003", WAITING, 100)
    world.request_plan(PLAN_A, "deploy", _iso(200))
    world.request_plan(PLAN_B, "backup", _iso(50))

    assert [item["id"] for item in _items()] == [PLAN_B, "cccc0003", PLAN_A, "aaaa0001", "bbbb0002"]


def test_a_time_without_an_offset_is_read_as_utc_when_ordering(world):
    world.request_plan(PLAN_A, "deploy", "2026-10-01T12:05:00")  # no offset: UTC
    world.request_plan(PLAN_B, "backup", _iso(0))  # 12:00:00+00:00

    assert [item["id"] for item in _items()] == [PLAN_B, PLAN_A]


def test_equal_times_are_ordered_the_same_way_every_time(world):
    world.add_terminal("bbbb0002", TerminalStatus.WAITING_USER_ANSWER)
    world.record("bbbb0002", WAITING, 100)
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 100)
    world.request_plan(PLAN_A, "deploy", _iso(100))

    first = [item["id"] for item in _items()]
    assert first == [item["id"] for item in _items()]
    assert first == [PLAN_A, "aaaa0001", "bbbb0002"], "ties go by kind, then id"


def test_there_is_no_silent_cap(world):
    for number in range(650):
        world.request_plan(f"plan-v1:{number:064x}", "deploy", _iso(number))
    for number in range(30):
        terminal_id = f"{number:08x}"
        world.add_terminal(terminal_id, TerminalStatus.WAITING_USER_ANSWER)

    assert len(_items()) == 680


def test_an_item_carries_only_metadata(world):
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.record("aaaa0001", WAITING, 1)
    world.request_plan(PLAN_A, "deploy", _iso(2))

    keys = {item["kind"]: set(item) for item in _items()}
    assert keys == {
        "worker_question": {"kind", "id", "waiting_since"},
        "plan_approval": {"kind", "id", "waiting_since", "workflow_name", "last_requested_at"},
    }


def test_a_store_fault_is_reported_not_hidden(world, monkeypatch):
    from cli_agent_orchestrator.services import needs_you, plan_requests

    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)

    def broken():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(plan_requests, "list_open", broken)

    with pytest.raises(needs_you.NeedsYouUnavailable):
        needs_you.collect()


@pytest.mark.parametrize("failing", ["list_all_terminals", "get_waiting_since"])
def test_a_fault_in_the_terminal_half_is_reported_not_hidden(world, monkeypatch, failing):
    from sqlalchemy.exc import OperationalError

    from cli_agent_orchestrator.services import needs_you

    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)
    world.request_plan(PLAN_A, "deploy", _iso(10))

    def broken(*_args, **_kwargs):
        raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    monkeypatch.setattr(database, failing, broken)

    with pytest.raises(needs_you.NeedsYouUnavailable):
        needs_you.collect()


def test_the_list_never_calls_the_status_monitor_that_can_detect_or_write(world, monkeypatch):
    """Only the cached reading: no re-detection, no pane capture, no write."""

    def forbidden(*_a, **_k):
        raise AssertionError("the list must read the cached status only")

    for name in ("get_status", "status_observation", "_fresh_capture_pane_status"):
        monkeypatch.setattr(status_monitor_module.status_monitor, name, forbidden, raising=False)
    world.add_terminal("aaaa0001", TerminalStatus.WAITING_USER_ANSWER)

    assert [item["id"] for item in _items()] == ["aaaa0001"]
