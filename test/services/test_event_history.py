"""Durable view history (issue #1770): the list after the start, the journal before it.

``event_history.history`` joins the in-memory list (events this process appended) with the journal
rows an earlier process wrote. The two sources mint different ids and write at different moments,
so the only rule under test is the boundary: the journal is read for ``ts < STARTED_AT`` and the
list holds everything after.
"""

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as db_mod
from cli_agent_orchestrator.clients.database import Base, LaunchRecordModel
from cli_agent_orchestrator.services import event_log_service, event_store
from cli_agent_orchestrator.services.event_log_service import RING_CAPACITY, get_event_log
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

NOW = datetime.now(timezone.utc)
STARTED = NOW - timedelta(minutes=10)  # this server process "started" ten minutes ago


def _before(minutes: float) -> datetime:
    """A time ``minutes`` before the start: a previous process wrote it."""
    return STARTED - timedelta(minutes=minutes)


@pytest.fixture(autouse=True)
def journal(tmp_path, monkeypatch):
    """A fresh journal file, a fresh list, the journal on, and a fixed process start."""
    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "journal.sqlite")
    monkeypatch.setenv("CAO_EVENTS_ENABLED", "true")
    monkeypatch.setattr(event_log_service, "STARTED_AT", STARTED)
    event_log_service.reset_event_log()
    event_store.migrate()
    yield tmp_path / "journal.sqlite"
    event_log_service.reset_event_log()


@pytest.fixture(autouse=True)
def launch_db(tmp_path, monkeypatch):
    """A fresh launch_records table wired as ``SessionLocal``."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'launch.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))
    return engine


def put(
    kind: str,
    at: datetime,
    subject_type: str,
    subject_id: str,
    payload: Optional[Dict[str, Any]] = None,
) -> None:
    """Write one real, validated journal row, then stamp it with the time ``at``."""
    seq = event_store.append(
        kind, subject_type=subject_type, subject_id=subject_id, payload=payload or {}
    )
    assert seq is not None
    with closing_transaction(sqlite3.connect(str(event_store.DATABASE_FILE))) as conn:
        conn.execute("UPDATE cao_events SET ts = ? WHERE seq = ?", (at.isoformat(), seq))


def launch(
    terminal_id: str,
    session: str,
    created: datetime,
    ended: Optional[datetime] = None,
    agent: str = "developer",
    uid: Optional[str] = None,
    end_reason: Optional[str] = None,
) -> None:
    """One launch record. With ``uid`` it is a launch from a version that writes the record first."""
    with db_mod.SessionLocal() as db:
        db.add(
            LaunchRecordModel(
                terminal_id=terminal_id,
                session_name=session,
                provider="kiro_cli",
                target_name=agent,
                created_at=created,
                ended_at=ended,
                end_reason=end_reason,
                launch_uid=uid,
            )
        )
        db.commit()


def terminal_created(terminal_id: str, at: datetime, profile: str = "developer") -> None:
    put(
        "terminal.created",
        at,
        "terminal",
        terminal_id,
        {"provider": "kiro_cli", "agent_profile": profile, "caller_id": None},
    )


def history(**kwargs: Any):
    from cli_agent_orchestrator.services import event_history

    return event_history.history(**kwargs)


def ids(events: List[Dict]) -> List[str]:
    return [e["id"] for e in events]


def ring(kind: str = "launch", terminal: str = "ring00001", session: str = "s-live") -> Dict:
    return get_event_log().append(kind, terminal, session, {"event_type": "post_create_terminal"})


# ------------------------------------------------------------------ restart


def test_events_from_before_the_restart_come_back_in_the_shape_of_the_list() -> None:
    put("session.created", _before(30), "session", "s-old")
    launch("abcd1234", "s-old", _before(30) - timedelta(seconds=1), _before(5))
    terminal_created("abcd1234", _before(29))
    put("terminal.ended", _before(5), "terminal", "abcd1234", {"reason": "user"})
    put("session.ended", _before(4), "session", "s-old", {"reason": "deleted"})

    events, incomplete = history()

    assert incomplete is None
    assert [(e["kind"], e["terminal_id"], e["session_name"]) for e in events] == [
        ("launch", None, "s-old"),
        ("launch", "abcd1234", "s-old"),
        ("completion", "abcd1234", "s-old"),
        ("completion", None, "s-old"),
    ]
    assert [e["detail"]["event_type"] for e in events] == [
        "post_create_session",
        "post_create_terminal",
        "post_kill_terminal",
        "post_kill_session",
    ]
    for event in events:
        assert set(event) == {"id", "kind", "terminal_id", "session_name", "timestamp", "detail"}
        assert event["detail"]["source"] == "journal"
    assert events[1]["detail"]["provider"] == "kiro_cli"
    assert events[1]["detail"]["agent_name"] == "developer"
    assert events[2]["detail"]["agent_name"] == "developer"  # from the launch record
    assert events[0]["timestamp"] == _before(30).isoformat()


def test_journal_events_come_first_and_the_list_comes_last() -> None:
    put("session.created", _before(3), "session", "s-old")
    live = ring()
    events, _ = history()
    assert [e["id"] for e in events][-1] == live["id"]
    assert events[0]["session_name"] == "s-old"
    assert len(events) == 2


def test_the_same_call_twice_returns_the_same_ids() -> None:
    put("session.created", _before(3), "session", "s-old")
    first, _ = history()
    second, _ = history()
    assert ids(first) == ids(second)


# ------------------------------------------------------------ journal off / empty


def test_journal_off_answers_from_the_list_alone(monkeypatch) -> None:
    put("session.created", _before(3), "session", "s-old")
    live = ring()
    monkeypatch.setenv("CAO_EVENTS_ENABLED", "false")

    events, incomplete = history()

    assert events == [live]
    assert incomplete is None


def test_nothing_recorded_answers_exactly_as_the_list_does() -> None:
    live = [ring(terminal=f"ring{i:05d}") for i in range(3)]

    events, incomplete = history()

    assert events == live == get_event_log().history()
    assert incomplete is None


def test_empty_list_and_empty_journal_is_an_empty_answer() -> None:
    assert history() == ([], None)


# ------------------------------------------------------------ boundary and duplicates


def test_a_row_the_journal_wrote_after_the_start_is_not_read_from_the_journal() -> None:
    """This process's own rows have a twin in the list; only the list may show them."""
    put("session.created", STARTED + timedelta(seconds=1), "session", "s-live")
    twin = get_event_log().append(
        "launch", None, "s-live", {"event_type": "post_create_session", "session_name": "s-live"}
    )

    events, _ = history()

    assert ids(events) == [twin["id"]]


def test_the_start_instant_belongs_to_the_list_side() -> None:
    put("session.created", STARTED, "session", "s-exact")
    put("session.created", STARTED - timedelta(microseconds=1), "session", "s-just-before")

    events, _ = history()

    assert [e["session_name"] for e in events] == ["s-just-before"]


def test_no_event_is_shown_twice() -> None:
    for i in range(5):
        put("session.created", _before(20 - i), "session", f"s-old{i}")
    for i in range(5):
        at = STARTED + timedelta(seconds=i + 1)
        put("session.created", at, "session", f"s-live{i}")  # the journal's copy of a live event
        get_event_log().append("launch", None, f"s-live{i}", {"event_type": "post_create_session"})

    events, _ = history()

    assert len(events) == 10
    assert len(set(ids(events))) == 10
    assert [e["session_name"] for e in events] == [f"s-old{i}" for i in range(5)] + [
        f"s-live{i}" for i in range(5)
    ]


def test_journal_rows_older_than_24_hours_are_not_shown() -> None:
    put("session.created", NOW - timedelta(hours=25), "session", "s-ancient")
    put("session.created", _before(3), "session", "s-recent")
    events, _ = history()
    assert [e["session_name"] for e in events] == ["s-recent"]


# ------------------------------------------------------------ the session name


def test_a_reused_terminal_id_gets_the_session_of_the_launch_it_belongs_to() -> None:
    launch("abcd1234", "s-first", _before(120), _before(100))
    launch("abcd1234", "s-second", _before(50), _before(20))
    terminal_created("abcd1234", _before(120))
    put("terminal.ended", _before(100), "terminal", "abcd1234", {"reason": "user"})
    terminal_created("abcd1234", _before(50))
    put("terminal.ended", _before(20), "terminal", "abcd1234", {"reason": "user"})

    events, _ = history()

    assert [e["session_name"] for e in events] == ["s-first", "s-first", "s-second", "s-second"]


def test_a_reused_id_an_unfinished_older_launch_does_not_capture_a_newer_terminals_events() -> None:
    launch("abcd1234", "s-first", _before(120), None)  # never finalized (server died)
    launch("abcd1234", "s-second", _before(50), None)
    put("terminal.ended", _before(10), "terminal", "abcd1234", {"reason": "user"})

    events, _ = history()

    assert [e["session_name"] for e in events] == ["s-second"]


def test_a_reuse_inside_the_write_window_is_unknown_not_a_guess() -> None:
    launch("abcd1234", "s-first", _before(120), _before(100))
    launch("abcd1234", "s-second", _before(100) + timedelta(seconds=10), None)
    put("terminal.ended", _before(100), "terminal", "abcd1234", {"reason": "user"})

    events, _ = history()

    assert events[0]["session_name"] is None
    assert events[0]["detail"]["agent_name"] is None


def test_a_missing_launch_record_is_unknown() -> None:
    terminal_created("abcd1234", _before(29))
    put("terminal.ended", _before(5), "terminal", "abcd1234", {"reason": "user"})
    put("session.created", _before(30), "session", "s-old")

    events, incomplete = history()

    assert incomplete is None
    by_kind = {(e["detail"]["event_type"]): e for e in events}
    assert by_kind["post_create_terminal"]["session_name"] is None
    assert by_kind["post_kill_terminal"]["session_name"] is None
    assert by_kind["post_kill_terminal"]["detail"]["agent_name"] is None
    assert by_kind["post_create_session"]["session_name"] == "s-old"  # needs no lookup


def test_a_launch_record_of_another_time_is_not_used() -> None:
    launch("abcd1234", "s-later", _before(2), None)  # created after the event by far more than 60 s
    terminal_created("abcd1234", _before(29))
    events, _ = history()
    assert events[0]["session_name"] is None


def test_a_launch_recorded_a_moment_after_its_terminal_created_event_is_found() -> None:
    """The journal writes terminal.created before the launch record exists."""
    terminal_created("abcd1234", _before(29))
    launch("abcd1234", "s-old", _before(29) + timedelta(milliseconds=40), None)
    events, _ = history()
    assert events[0]["session_name"] == "s-old"


def test_a_launch_saved_before_its_agent_started_is_found_however_long_the_start_took() -> None:
    """Main saves the record first; terminal.created follows once the agent is up."""
    launch("abcd1234", "s-new", _before(29) - timedelta(seconds=45), None, uid="uid-1")
    terminal_created("abcd1234", _before(29))
    events, _ = history()
    assert events[0]["session_name"] == "s-new"


def test_a_record_of_a_later_launch_is_never_taken_for_an_events_own_record() -> None:
    """A launch that saves its record first cannot have one just after its own events."""
    launch("abcd1234", "s-first", _before(120), _before(100), uid="uid-1")
    launch("abcd1234", "s-second", _before(100) + timedelta(seconds=10), None, uid="uid-2")
    put("terminal.ended", _before(100), "terminal", "abcd1234", {"reason": "user"})

    events, _ = history()

    assert events[0]["session_name"] == "s-first"
    assert events[0]["detail"]["agent_name"] == "developer"


def test_a_later_launch_is_not_the_answer_when_the_earlier_record_is_gone() -> None:
    launch("abcd1234", "s-second", _before(100) + timedelta(seconds=10), None, uid="uid-2")
    put("terminal.ended", _before(100), "terminal", "abcd1234", {"reason": "user"})

    events, _ = history()

    assert events[0]["session_name"] is None


def test_a_record_from_an_older_version_is_still_found_just_after_its_event() -> None:
    """Older versions wrote the record after terminal.created; those rows have no launch_uid."""
    terminal_created("abcd1234", _before(29))
    launch("abcd1234", "s-old", _before(29) + timedelta(milliseconds=40), None)
    launch("abcd1234", "s-new", _before(20), None, uid="uid-2")
    events, _ = history()
    assert events[0]["session_name"] == "s-old"


def test_a_launch_that_failed_to_start_names_its_own_session_and_no_other() -> None:
    launch("abcd1234", "s-first", _before(120), _before(100), uid="uid-1", end_reason="user")
    put("terminal.ended", _before(100), "terminal", "abcd1234", {"reason": "user"})
    launch("abcd1234", "s-failed", _before(60), _before(60) + timedelta(seconds=8), uid="uid-2",
           end_reason="launch_failed")  # fmt: skip
    put("terminal.ended", _before(60) + timedelta(seconds=8), "terminal", "abcd1234",
        {"reason": "launch_failed"})  # fmt: skip
    launch("abcd1234", "s-third", _before(30), _before(10), uid="uid-3", end_reason="user")
    terminal_created("abcd1234", _before(30) + timedelta(seconds=20))
    put("terminal.ended", _before(10), "terminal", "abcd1234", {"reason": "user"})

    events, _ = history()

    assert [e["session_name"] for e in events] == ["s-first", "s-failed", "s-third", "s-third"]


def test_an_event_long_after_a_failed_launch_is_not_given_its_session() -> None:
    launch("abcd1234", "s-failed", _before(60), _before(60) + timedelta(seconds=8), uid="uid-2",
           end_reason="launch_failed")  # fmt: skip
    terminal_created("abcd1234", _before(30))

    events, _ = history()

    assert events[0]["session_name"] is None


# ------------------------------------------------------------ messages


def queued(inbox_id: int, at: datetime, receiver: str = "recv0001", kind: Optional[str] = None):
    put(
        "message.queued",
        at,
        "message",
        str(inbox_id),
        {
            "inbox_id": inbox_id,
            "sender_id": "send0001",
            "receiver_id": receiver,
            "size_bytes": 5,
            "orchestration_type": kind,
        },
    )


def test_a_delivered_message_is_one_event_with_the_queued_row_supplying_its_metadata() -> None:
    launch("recv0001", "s-old", _before(60), None)
    queued(7, _before(20), kind="assign")
    put("message.delivered", _before(19), "message", "7", {"inbox_id": 7, "attempts": 1})

    events, _ = history()

    assert len(events) == 1
    event = events[0]
    assert event["kind"] == "handoff"
    assert event["terminal_id"] == "recv0001"
    assert event["session_name"] == "s-old"
    assert event["timestamp"] == _before(19).isoformat()
    assert event["detail"] == {
        "event_type": "post_send_message",
        "sender": "send0001",
        "receiver": "recv0001",
        "orchestration_type": "assign",
        "source": "journal",
    }


def test_a_message_marked_read_is_one_event_too() -> None:
    queued(8, _before(20))
    put("message.read", _before(19), "message", "8", {"inbox_id": 8})
    events, _ = history()
    assert [e["kind"] for e in events] == ["handoff"]


def test_a_queued_failed_or_unanswered_message_shows_nothing() -> None:
    queued(1, _before(20))  # still pending
    queued(2, _before(19))
    put("message.failed", _before(18), "message", "2", {"inbox_id": 2, "attempts": 3})
    events, _ = history()
    assert events == []


def test_a_delivered_message_whose_queued_row_is_gone_is_left_out_not_guessed() -> None:
    put("message.delivered", _before(19), "message", "9", {"inbox_id": 9, "attempts": 1})
    events, incomplete = history()
    assert events == []
    assert incomplete is None


def test_no_message_text_is_in_a_replayed_message_event() -> None:
    queued(7, _before(20))
    put("message.delivered", _before(19), "message", "7", {"inbox_id": 7, "attempts": 1})
    events, _ = history()
    assert "message" not in events[0]["detail"]
    assert "size_bytes" not in events[0]["detail"]


# ------------------------------------------------------------ filters and limit


def seed_mixed() -> None:
    put("session.created", _before(30), "session", "s-old")
    launch("abcd1234", "s-old", _before(30), _before(5))
    terminal_created("abcd1234", _before(29))
    queued(1, _before(20), receiver="abcd1234")
    put("message.delivered", _before(19), "message", "1", {"inbox_id": 1, "attempts": 1})
    put("terminal.ended", _before(5), "terminal", "abcd1234", {"reason": "user"})
    put("session.ended", _before(4), "session", "s-old", {"reason": "deleted"})


def test_kinds_filter_applies_to_the_journal_part() -> None:
    seed_mixed()
    assert [e["kind"] for e in history(kinds=["launch"])[0]] == ["launch", "launch"]
    assert [e["kind"] for e in history(kinds=["completion"])[0]] == ["completion", "completion"]
    assert [e["kind"] for e in history(kinds=["handoff"])[0]] == ["handoff"]
    assert [e["kind"] for e in history(kinds=["launch", "handoff"])[0]] == [
        "launch",
        "launch",
        "handoff",
    ]
    assert history(kinds=["a2a_delegation"])[0] == []


def test_kinds_the_journal_cannot_produce_do_not_read_the_journal(monkeypatch) -> None:
    seed_mixed()

    def boom(**_kwargs: Any):
        raise AssertionError("the journal must not be read")

    monkeypatch.setattr(event_store, "read_newest", boom)
    for kinds in (["other"], ["file_mod"], ["error"], []):
        events, incomplete = history(kinds=kinds)
        assert events == [] and incomplete is None


def test_since_is_an_exclusive_lower_bound_on_the_journal_part() -> None:
    seed_mixed()
    events, _ = history(since=_before(29).isoformat())
    assert [e["detail"]["event_type"] for e in events] == [
        "post_send_message",
        "post_kill_terminal",
        "post_kill_session",
    ]


def test_since_accepts_the_z_form_and_ignores_garbage() -> None:
    seed_mixed()
    z = _before(29).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert len(history(since=z)[0]) == 3
    assert len(history(since="not a time")[0]) == 5  # ignored, as the list ignores it


def test_limit_keeps_the_newest_across_the_boundary() -> None:
    for i in range(3):
        put("session.created", _before(30 - i), "session", f"s-old{i}")
    live = [ring(terminal=f"ring{i:05d}") for i in range(2)]

    events, _ = history(limit=4)

    assert [e["session_name"] for e in events[:2]] == ["s-old1", "s-old2"]
    assert ids(events[2:]) == ids(live)


def test_a_limit_the_list_fills_does_not_read_the_journal(monkeypatch) -> None:
    put("session.created", _before(30), "session", "s-old")
    live = [ring(terminal=f"ring{i:05d}") for i in range(3)]

    def boom(**_kwargs: Any):
        raise AssertionError("the journal must not be read")

    monkeypatch.setattr(event_store, "read_newest", boom)
    events, incomplete = history(limit=3)

    assert events == live and incomplete is None


def test_limit_zero_is_empty() -> None:
    put("session.created", _before(30), "session", "s-old")
    ring()
    assert history(limit=0) == ([], None)


def test_the_journal_part_alone_is_cut_to_the_limit_newest() -> None:
    for i in range(12):
        put("session.created", _before(30 - i), "session", f"s-old{i:02d}")
    events, _ = history(limit=5)
    assert [e["session_name"] for e in events] == [f"s-old{i:02d}" for i in range(7, 12)]


def test_more_than_the_list_capacity_of_live_events_is_exactly_the_list() -> None:
    put("session.created", _before(30), "session", "s-old")
    for i in range(RING_CAPACITY + 100):
        get_event_log().append("other", None, None, {"event_type": "agent_ui", "n": i})

    events, _ = history(limit=RING_CAPACITY)

    assert events == get_event_log().history(limit=RING_CAPACITY)
    assert len(events) == RING_CAPACITY


def test_a_filter_the_overflowed_list_cannot_answer_is_answered_by_the_journal_alone() -> None:
    """Documented: after an overflow there is a gap between the journal part and the list."""
    put("session.created", _before(30), "session", "s-old")
    for i in range(RING_CAPACITY + 100):
        get_event_log().append("other", None, None, {"event_type": "agent_ui", "n": i})

    events, _ = history(kinds=["launch"])

    assert [e["session_name"] for e in events] == ["s-old"]


def test_more_than_500_journal_rows_return_the_newest_500_at_most() -> None:
    with closing_transaction(sqlite3.connect(str(event_store.DATABASE_FILE))) as conn:
        for i in range(RING_CAPACITY + 50):
            conn.execute(
                "INSERT INTO cao_events (id, ts, kind, kind_version, subject_type, subject_id, "
                "payload) VALUES (?, ?, 'session.created', 1, 'session', ?, '{}')",
                (f"id-{i}", _before(600 - i * 0.5).isoformat(), f"s-{i:04d}"),
            )
    events, _ = history(limit=RING_CAPACITY)
    assert len(events) == RING_CAPACITY
    assert events[-1]["session_name"] == f"s-{RING_CAPACITY + 49:04d}"
    assert events[0]["session_name"] == "s-0050"


# ------------------------------------------------------------ failures


def test_an_unreadable_journal_returns_the_list_and_says_so(monkeypatch, caplog) -> None:
    put("session.created", _before(3), "session", "s-old")
    live = ring()

    def locked():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(event_store, "_connect", locked)
    with caplog.at_level(logging.WARNING):
        events, incomplete = history()

    assert events == [live]
    assert incomplete == "journal_unreadable"
    assert "journal" in caplog.text.lower()


def test_an_unreadable_launch_table_returns_the_list_and_says_so(monkeypatch) -> None:
    terminal_created("abcd1234", _before(29))
    live = ring()

    def broken(_ids):
        raise sqlite3.OperationalError("no such table: launch_records")

    monkeypatch.setattr(db_mod, "get_launch_records_for_terminals", broken)
    events, incomplete = history()

    assert events == [live]
    assert incomplete == "journal_unreadable"


def test_a_corrupt_payload_returns_the_list_and_says_so() -> None:
    with closing_transaction(sqlite3.connect(str(event_store.DATABASE_FILE))) as conn:
        conn.execute(
            "INSERT INTO cao_events (id, ts, kind, kind_version, subject_type, subject_id, "
            "payload) VALUES ('bad', ?, 'terminal.created', 1, 'terminal', 'abcd1234', '{not json')",
            (_before(5).isoformat(),),
        )
    live = ring()
    events, incomplete = history()
    assert events == [live]
    assert incomplete == "journal_unreadable"


def test_a_failed_read_is_not_an_empty_history(monkeypatch) -> None:
    """An empty journal and an unreadable one differ in the second element."""
    assert history() == ([], None)
    with closing_transaction(sqlite3.connect(str(event_store.DATABASE_FILE))) as conn:
        conn.execute("DROP TABLE cao_events")
    monkeypatch.setattr(event_store, "migrate", lambda *args, **kwargs: None)
    assert history() == ([], "journal_unreadable")
