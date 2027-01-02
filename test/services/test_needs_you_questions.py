"""Worker questions in the ``needs_you_record`` table (issue #1768, step 3).

A terminal that starts waiting for an answer opens a ``worker_question`` row, and the first
recorded status that shows it stopped waiting closes it. All backends record their status changes
through ``database.record_launch_status_event``, so most tests drive that function.
"""

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.backends.base import InputNotSentError, TerminalNotFoundError
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.models.terminal import (
    ProviderExitedInputBlockedError,
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.services import (
    event_store,
    herdr_app_inbox_service,
    needs_you_record,
    settings_service,
    status_monitor,
    terminal_service,
)
from cli_agent_orchestrator.services.herdr_inbox_service import HerdrInboxService
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

TID = "aaaa1111"
OTHER = "bbbb2222"
WAITING = "waiting_user_answer"
T0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)


def _at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


class _Store:
    def __init__(self, path: Path, settings_file: Path) -> None:
        self.path = path
        self.settings_file = settings_file

    def journal(self, enabled: bool) -> None:
        self.settings_file.write_text(json.dumps({"events": {"enabled": enabled}}))

    def sql(self, statement: str, *args: Any) -> List[tuple]:
        with closing_transaction(sqlite3.connect(str(self.path))) as conn:
            return conn.execute(statement, args).fetchall()

    def rows(self) -> List[tuple]:
        return self.sql(
            "SELECT subject_id, raised_at, closed_at, outcome, closed_via, closed_by "
            "FROM needs_you_record WHERE kind = 'worker_question' ORDER BY id"
        )

    def events(self) -> List[Dict[str, Any]]:
        return [
            {"event": kind, "subject": subject, "item": item, **json.loads(payload)}
            for kind, subject, item, payload in self.sql(
                "SELECT kind, subject_id, correlation_id, payload FROM cao_events "
                "WHERE kind LIKE 'needs_you.%' ORDER BY seq"
            )
        ]


@pytest.fixture
def store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> _Store:
    path = tmp_path / "cao.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    request.addfinalizer(engine.dispose)
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    monkeypatch.setattr(database, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(event_store, "DATABASE_FILE", path, raising=False)
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)
    monkeypatch.delenv("CAO_EVENTS_ENABLED", raising=False)
    # Sends noted by another test must not label this one's answers.
    monkeypatch.setattr(needs_you_record, "_sends", {}, raising=False)
    handle = _Store(path, settings_file)
    handle.journal(True)
    database.init_db()
    for terminal_id in (TID, OTHER):
        database.create_terminal(terminal_id, "cao-demo", f"w-{terminal_id}", "kiro_cli")
    return handle


def _status(status: str, seconds: int, terminal_id: str = TID) -> None:
    database.record_launch_status_event(terminal_id, status, _at(seconds))


def _drain() -> None:
    status_monitor._status_event_executor().submit(lambda: None).result(timeout=10)


def _iso(seconds: int) -> str:
    return _at(seconds).isoformat()


# --- open and close ---------------------------------------------------------


def test_a_question_opens_one_row_and_an_answer_in_the_terminal_closes_it(store: _Store) -> None:
    _status("processing", 0)
    assert store.rows() == []
    _status(WAITING, 10)
    assert store.rows() == [(TID, _iso(10), None, None, None, None)]
    _status("processing", 70)
    assert store.rows() == [(TID, _iso(10), _iso(70), "answered", "terminal", None)]


@pytest.mark.parametrize("after", ["processing", "idle", "completed"])
def test_every_status_that_shows_the_wait_ended_closes_the_row(store: _Store, after: str) -> None:
    _status(WAITING, 10)
    _status(after, 20)
    assert [row[2:5] for row in store.rows()] == [(_iso(20), "answered", "terminal")]


def test_an_error_ends_the_question_without_counting_as_an_answer(store: _Store) -> None:
    _status(WAITING, 10)
    _status("error", 20)
    assert [row[2:5] for row in store.rows()] == [(_iso(20), "ended", "error")]


def test_unknown_proves_nothing_so_the_question_stays_open(store: _Store) -> None:
    """A restart can read ``unknown`` first; the pane may still show the same prompt."""
    _status(WAITING, 10)
    _status("unknown", 20)
    _status(WAITING, 30)
    assert store.rows() == [(TID, _iso(10), None, None, None, None)]


def test_a_repeated_waiting_reading_keeps_the_first_raise_time(store: _Store) -> None:
    _status(WAITING, 10)
    _status(WAITING, 500)
    assert store.rows() == [(TID, _iso(10), None, None, None, None)]
    assert len(store.events()) == 1


def test_a_second_question_gets_its_own_row(store: _Store) -> None:
    _status(WAITING, 10)
    _status("processing", 20)
    _status(WAITING, 30)
    assert [row[1:4] for row in store.rows()] == [
        (_iso(10), _iso(20), "answered"),
        (_iso(30), None, None),
    ]


def test_terminals_do_not_close_each_others_questions(store: _Store) -> None:
    _status(WAITING, 10)
    _status(WAITING, 11, OTHER)
    _status("processing", 20, OTHER)
    assert [(row[0], row[3]) for row in store.rows()] == [(TID, None), (OTHER, "answered")]


def test_the_row_names_the_current_launch(store: _Store) -> None:
    launch_id = database.create_launch_record(TID, "cao-demo", "kiro_cli", None, None, None, None)
    _status(WAITING, 10)
    assert store.sql("SELECT launch_id FROM needs_you_record") == [(launch_id,)]


def test_an_ended_launch_is_not_the_current_one(store: _Store) -> None:
    database.create_launch_record(TID, "cao-demo", "kiro_cli", None, None, None, None)
    database.finalize_launch_records([TID], "deleted")
    _status(WAITING, 10)
    assert store.sql("SELECT launch_id FROM needs_you_record") == [(None,)]


# --- how the answer came in -------------------------------------------------


def test_input_sent_through_cao_during_the_wait_is_recorded_as_an_answer(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _status(WAITING, 10)
    monkeypatch.setattr(needs_you_record, "_now", lambda: _at(15))
    with needs_you_record.sending(TID):
        # The agent can react before the send returns, so the note must already be there.
        _status("processing", 16)
    assert [row[2:5] for row in store.rows()] == [(_iso(16), "answered", "answer")]


def test_input_sent_before_the_question_is_not_its_answer(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(needs_you_record, "_now", lambda: _at(5))
    with needs_you_record.sending(TID):
        pass
    _status(WAITING, 10)
    _status("processing", 20)
    assert store.rows()[0][4] == "terminal"


@pytest.mark.parametrize(
    "error", [InputNotSentError("not written"), TerminalNotFoundError("no pane")]
)
def test_a_send_that_typed_nothing_is_not_an_answer(
    store: _Store, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    _status(WAITING, 10)
    monkeypatch.setattr(needs_you_record, "_now", lambda: _at(15))
    with pytest.raises(type(error)):
        with needs_you_record.sending(TID):
            raise error
    _status("processing", 20)
    assert store.rows()[0][4] == "terminal"


def test_a_send_that_failed_after_it_may_have_typed_is_an_answer(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The text may be in the pane and the agent may act on it: CAO did send."""
    _status(WAITING, 10)
    monkeypatch.setattr(needs_you_record, "_now", lambda: _at(15))
    with pytest.raises(RuntimeError):
        with needs_you_record.sending(TID):
            raise RuntimeError("tmux timed out")
    _status("processing", 20)
    assert store.rows()[0][4] == "answer"


def test_a_failed_send_keeps_the_note_of_an_earlier_good_one(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _status(WAITING, 10)
    monkeypatch.setattr(needs_you_record, "_now", lambda: _at(15))
    with needs_you_record.sending(TID):
        pass
    with pytest.raises(InputNotSentError):
        with needs_you_record.sending(TID):
            raise InputNotSentError("not written")
    _status("processing", 20)
    assert store.rows()[0][4] == "answer"


@pytest.mark.parametrize(
    "key, via",
    [("Enter", "answer"), ("y", "answer"), ("Escape", "answer"), ("Down", "terminal")]
    + [(key, "terminal") for key in ("Up", "Left", "Right", "Tab", "BTab", "C-u", "C-c", "C-d")]
    # /key accepts a capital letter and tmux reads C-C as C-c, so these are the same keys.
    + [(key, "terminal") for key in ("C-U", "C-C", "C-D")],
)
def test_a_key_sent_by_cao_answers_unless_it_moves_the_cursor_or_interrupts(
    store: _Store, monkeypatch: pytest.MonkeyPatch, key: str, via: str
) -> None:
    backend = MagicMock()
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(terminal_service, "status_monitor", MagicMock())
    monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda *a, **k: None)
    _status(WAITING, 10)
    assert terminal_service.send_special_key(TID, key) is True
    backend.send_special_key.assert_called_once()
    database.record_launch_status_event(TID, "processing")
    assert store.rows()[0][4] == via


def test_text_pasted_by_cao_is_an_answer(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """MCP ``answer_user_prompt`` and AG-UI paste through ``dispatch_input``, not ``/answer``."""
    seen: List[str] = []

    def send_keys(*args: Any, **kwargs: Any) -> None:
        # The agent moves on while the paste is still being submitted.
        database.record_launch_status_event(TID, "processing")
        seen.append("sent")

    backend = MagicMock()
    backend.send_keys.side_effect = send_keys
    backend.supports_event_inbox.return_value = True
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(terminal_service, "status_monitor", MagicMock())
    monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda *a, **k: None)
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda *a, **k: None)
    _status(WAITING, 10)
    terminal_service.dispatch_input(TID, "yes")
    assert seen == ["sent"]
    assert store.rows()[0][3:5] == ("answered", "answer")


def test_a_send_that_marks_the_agent_working_first_is_still_an_answer(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Vibe is marked PROCESSING, and the row closed, before any key is sent."""
    monitor = status_monitor.StatusMonitor()
    provider = MagicMock(
        assume_processing_on_dispatch=True, paste_enter_count=1, paste_submit_delay=0
    )
    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(status_monitor, "get_backend", lambda: backend, raising=False)
    monkeypatch.setattr(terminal_service, "status_monitor", monitor)
    monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda *a, **k: None)
    monkeypatch.setattr(terminal_service, "_refuse_if_provider_gone", lambda *a, **k: None)
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda *a, **k: provider)
    monitor._apply_detection(TID, TerminalStatus.WAITING_USER_ANSWER)
    _drain()
    closed_before_send: List[Any] = []
    backend.send_keys.side_effect = lambda *a, **k: closed_before_send.append(store.rows()[0][3])
    terminal_service.dispatch_input(TID, "yes")
    _drain()
    assert closed_before_send == ["answered"]
    assert store.rows()[0][3:5] == ("answered", "answer")


@pytest.mark.parametrize(
    "error, via",
    [
        (InputNotSentError("not written"), "terminal"),
        (RuntimeError("tmux timed out"), "answer"),
    ],
    ids=["typed-nothing", "may-have-typed"],
)
def test_a_failed_paste_is_an_answer_only_if_it_may_have_typed(
    store: _Store, monkeypatch: pytest.MonkeyPatch, error: Exception, via: str
) -> None:
    monkeypatch.setattr(needs_you_record, "_now", lambda: _at(15))
    backend = MagicMock()
    backend.send_keys.side_effect = error
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(terminal_service, "status_monitor", MagicMock())
    monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda *a, **k: None)
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda *a, **k: None)
    _status(WAITING, 10)
    with pytest.raises(type(error)):
        terminal_service.dispatch_input(TID, "yes")
    _status("processing", 20)
    assert store.rows()[0][4] == via


def test_a_failed_send_does_not_erase_a_send_that_overlapped_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _status(WAITING, 10)
    monkeypatch.setattr(needs_you_record, "_now", lambda: _at(15))
    with pytest.raises(InputNotSentError):
        with needs_you_record.sending(TID):
            with needs_you_record.sending(TID):
                pass
            raise InputNotSentError("not written")
    _status("processing", 20)
    assert store.rows()[0][4] == "answer"


def test_a_send_after_the_wait_ended_is_not_its_answer(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The status row can be written late, after CAO already sent the next message."""
    _status(WAITING, 10)
    monkeypatch.setattr(needs_you_record, "_now", lambda: _at(21))
    with needs_you_record.sending(TID):
        pass
    _status("processing", 20)
    assert store.rows()[0][4] == "terminal"


def test_only_a_few_sends_are_remembered_and_a_delete_forgets_them(store: _Store) -> None:
    for _ in range(50):
        with needs_you_record.sending(TID):
            pass
    assert len(needs_you_record._sends[TID]) == needs_you_record.SENDS_KEPT
    database.delete_terminal(TID, end_reason="deleted")
    assert TID not in needs_you_record._sends


# --- teardown ---------------------------------------------------------------


@pytest.mark.parametrize("how", ["one", "ids", "session"])
def test_deleting_the_terminal_ends_its_open_question(store: _Store, how: str) -> None:
    _status(WAITING, 10)
    if how == "one":
        database.delete_terminal(TID, end_reason="deleted")
    elif how == "ids":
        database.delete_terminals_by_ids([TID], end_reason="deleted")
    else:
        database.delete_terminals_by_session("cao-demo", end_reason="deleted")
    (row,) = store.rows()
    assert row[2] is not None and row[3:5] == ("ended", "delete")


def test_a_late_status_write_cannot_reopen_a_deleted_terminal(store: _Store) -> None:
    """tmux writes status rows from a queue, so one can land after the delete."""
    database.delete_terminal(TID, end_reason="deleted")
    _status(WAITING, 10)
    assert store.rows() == []


def test_startup_ends_questions_whose_terminal_is_gone_and_keeps_the_rest(store: _Store) -> None:
    _status(WAITING, 10)
    _status(WAITING, 11, OTHER)
    store.sql("DELETE FROM terminals WHERE id = ?", TID)  # the server died before closing the row
    database.init_db()
    database.init_db()
    assert [(row[0], row[3], row[4]) for row in store.rows()] == [
        (TID, "ended", "delete"),
        (OTHER, None, None),
    ]
    assert [event["event"] for event in store.events()].count("needs_you.closed") == 1


# --- journal and failures ---------------------------------------------------


def test_each_open_and_close_adds_one_event_without_content(store: _Store) -> None:
    _status(WAITING, 10)
    _status("processing", 20)
    assert store.events() == [
        {
            "event": "needs_you.opened",
            "kind": "worker_question",
            "subject": "1",
            "item": TID,
            "item_id": TID,
            "raised_at": _iso(10),
            "source": "status",
        },
        {
            "event": "needs_you.closed",
            "kind": "worker_question",
            "subject": "1",
            "item": TID,
            "item_id": TID,
            "closed_at": _iso(20),
            "outcome": "answered",
            "closed_via": "terminal",
        },
    ]


def test_with_events_off_the_rows_are_the_same_and_no_event_is_written(store: _Store) -> None:
    store.journal(False)
    _status(WAITING, 10)
    _status("processing", 20)
    assert store.rows() == [(TID, _iso(10), _iso(20), "answered", "terminal", None)]
    assert store.events() == []


@pytest.mark.parametrize("blocked", ["needs_you.opened", "needs_you.closed"])
def test_a_failed_event_undoes_the_row_change_and_keeps_the_status_row(
    store: _Store, blocked: str
) -> None:
    if blocked == "needs_you.closed":
        _status(WAITING, 10)
    before = store.rows()
    store.sql(
        "CREATE TRIGGER block BEFORE INSERT ON cao_events WHEN NEW.kind = '" + blocked + "' "
        "BEGIN SELECT RAISE(ABORT, 'unwritable'); END"
    )
    status = WAITING if blocked == "needs_you.opened" else "processing"
    _status(status, 20)
    assert store.rows() == before
    newest = "SELECT status FROM launch_status_events ORDER BY id DESC LIMIT 1"
    assert store.sql(newest) == [(status,)]
    # The next reading that shows the wait is over closes the row that was left open.
    store.sql("DROP TRIGGER block")
    if blocked == "needs_you.closed":
        _status("idle", 30)
        assert store.rows()[0][2:4] == (_iso(30), "answered")


def test_a_fault_is_logged_by_type_only(store: _Store, caplog: pytest.LogCaptureFixture) -> None:
    store.sql(
        "CREATE TRIGGER block BEFORE INSERT ON needs_you_record "
        "BEGIN SELECT RAISE(ABORT, 'private detail'); END"
    )
    _status(WAITING, 10)
    assert "Could not update needs_you_record for a status: IntegrityError" in caplog.text
    assert "private detail" not in caplog.text


def test_a_status_row_that_failed_to_write_skips_the_question(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a held lock the status write has already waited out the timeout once."""
    store.sql(
        "CREATE TRIGGER block BEFORE INSERT ON launch_status_events "
        "BEGIN SELECT RAISE(ABORT, 'locked'); END"
    )
    _status(WAITING, 10)
    assert store.rows() == []


def test_a_failed_close_never_fails_the_delete(store: _Store) -> None:
    _status(WAITING, 10)
    store.sql(
        "CREATE TRIGGER block BEFORE UPDATE ON needs_you_record "
        "BEGIN SELECT RAISE(ABORT, 'unwritable'); END"
    )
    assert database.delete_terminal(TID, end_reason="deleted") is True
    assert store.rows()[0][2] is None


def test_plan_rows_are_left_alone(store: _Store) -> None:
    """A plan row with the same subject text must not be closed by a terminal's status."""
    store.sql(
        "INSERT INTO needs_you_record (kind, subject_id, raised_at) VALUES (?, ?, ?)",
        "plan_approval",
        TID,
        _iso(1),
    )
    _status(WAITING, 10)
    _status("processing", 20)
    database.delete_terminal(TID, end_reason="deleted")
    open_rows = store.sql("SELECT kind FROM needs_you_record WHERE closed_at IS NULL")
    assert open_rows == [("plan_approval",)]


# --- input that CAO holds or refuses leaves no note -------------------------
#
# ``closed_via`` says "answer" when CAO typed into the terminal during the wait. A send that the
# inbox holds, or that a guard refuses, types nothing, so the next answer in the pane must still
# read "terminal". These tests run the real ``dispatch_input`` and ``send_special_key`` with the
# pane replaced, and look at the note and at the row.


@pytest.fixture
def wired(store: _Store, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    backend = MagicMock()
    backend.get_pane_current_command.return_value = "codex"
    monitor = MagicMock()
    monitor.get_status.return_value = TerminalStatus.IDLE
    provider = MagicMock(
        paste_enter_count=1,
        paste_submit_delay=0,
        assume_processing_on_dispatch=False,
        shell_baseline="bash",
        blocks_orchestrated_input_while_waiting_user_answer=True,
    )
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(terminal_service, "status_monitor", monitor)
    monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda *a, **k: None)
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda *a, **k: provider)
    monkeypatch.setattr(
        terminal_service, "_check_pane_for_unreported_dialog", lambda *a, **k: _NO_HOLD
    )
    monkeypatch.setattr(needs_you_record, "_now", lambda: _at(15))
    return SimpleNamespace(backend=backend, monitor=monitor, provider=provider)


_NO_HOLD = terminal_service._NO_PANE_HOLD
_HELD = terminal_service._PaneDialogCheck(held=True)


def _refused_by_identity_gate(wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = TerminalInputBlockedError(
        "not verified", reason=TerminalInputBlockedReason.IDENTITY_PENDING
    )
    monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda *a, **k: refusal)


def _status_read_as(status: TerminalStatus) -> Any:
    def arrange(wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
        wired.monitor.get_status.return_value = status

    return arrange


def _agent_changed(wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """The check before each send (#2274) finds another agent in the pane."""

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise TerminalInputBlockedError(
            "another agent", reason=TerminalInputBlockedReason.AGENT_CHANGED
        )

    monkeypatch.setattr(terminal_service, "_refuse_if_agent_changed", refuse)


def _pane_check_holds(wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        terminal_service, "_check_pane_for_unreported_dialog", lambda *a, **k: _HELD
    )


def _pane_is_the_shell_again(wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    wired.backend.get_pane_current_command.return_value = "bash"


def _status_turns_to_error_before_typing(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired.monitor.get_status.side_effect = [TerminalStatus.IDLE, TerminalStatus.ERROR]


# Each refusal of ``dispatch_input``: how to arrange it, the call that meets it, what is raised.
_REFUSED_PASTES = [
    pytest.param(
        _refused_by_identity_gate, {}, TerminalInputBlockedError, id="identity-check-pending"
    ),
    pytest.param(
        _status_read_as(TerminalStatus.ERROR),
        {},
        ProviderExitedInputBlockedError,
        id="provider-in-error",
    ),
    pytest.param(
        _status_read_as(TerminalStatus.WAITING_USER_ANSWER),
        {"orchestration_type": OrchestrationType.SEND_MESSAGE},
        TerminalInputBlockedError,
        id="machine-input-into-a-prompt",
    ),
    pytest.param(
        _status_read_as(TerminalStatus.WAITING_USER_ANSWER),
        {"refuse_if_waiting": True},
        TerminalInputBlockedError,
        id="refuse-if-waiting",
    ),
    pytest.param(_pane_check_holds, {}, TerminalInputBlockedError, id="pane-check-hold"),
    pytest.param(_agent_changed, {}, TerminalInputBlockedError, id="agent-changed"),
    pytest.param(
        _pane_is_the_shell_again, {}, ProviderExitedInputBlockedError, id="pane-back-at-shell"
    ),
    pytest.param(
        _status_turns_to_error_before_typing,
        {},
        ProviderExitedInputBlockedError,
        id="error-read-again-before-typing",
    ),
]


@pytest.mark.parametrize("arrange, kwargs, error", _REFUSED_PASTES)
def test_a_refused_paste_leaves_no_note_and_the_pane_answer_reads_terminal(
    store: _Store,
    wired: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    arrange: Any,
    kwargs: Dict[str, Any],
    error: type,
) -> None:
    arrange(wired, monkeypatch)
    _status(WAITING, 10)
    with pytest.raises(error):
        terminal_service.dispatch_input(TID, "yes", **kwargs)
    wired.backend.send_keys.assert_not_called()
    assert needs_you_record._sends == {}
    _status("processing", 20)  # the person answers in the pane
    assert store.rows()[0][3:5] == ("answered", "terminal")


def test_a_paste_into_a_terminal_with_no_row_leaves_no_note(wired: SimpleNamespace) -> None:
    with pytest.raises(terminal_service.TerminalRowMissingError):
        terminal_service.dispatch_input("ffff0000", "yes")
    assert needs_you_record._sends == {}


@pytest.mark.parametrize(
    "fault",
    [
        "arming the monitor",
        "the provider's bookkeeping",
        "the backend saying nothing was typed",
        "the backend finding no pane",
    ],
)
def test_a_paste_that_typed_nothing_leaves_no_note(
    store: _Store, wired: SimpleNamespace, fault: str
) -> None:
    boom = RuntimeError("tmux is gone")
    if fault == "arming the monitor":
        wired.monitor.notify_input_sent.side_effect = boom
    elif fault == "the provider's bookkeeping":
        wired.provider.record_dispatched_message.side_effect = boom
    elif fault == "the backend saying nothing was typed":
        wired.backend.send_keys.side_effect = InputNotSentError("not written")
    else:
        wired.backend.send_keys.side_effect = TerminalNotFoundError("no pane")
    _status(WAITING, 10)
    with pytest.raises(Exception):
        terminal_service.dispatch_input(TID, "yes")
    assert needs_you_record._sends == {}
    _status("processing", 20)
    assert store.rows()[0][4] == "terminal"


def test_a_paste_that_failed_in_the_send_keeps_its_note(
    store: _Store, wired: SimpleNamespace
) -> None:
    """A timeout or a broken pipe after the paste went out: the text may be in the pane."""
    wired.backend.send_keys.side_effect = RuntimeError("tmux timed out")
    _status(WAITING, 10)
    with pytest.raises(RuntimeError):
        terminal_service.dispatch_input(TID, "yes")
    assert len(needs_you_record._sends[TID]) == 1
    _status("processing", 20)
    assert store.rows()[0][3:5] == ("answered", "answer")


def test_a_failure_after_the_paste_was_sent_keeps_its_note(
    store: _Store, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The text is in the pane; what fails later (the touch, a plugin) does not unsend it."""

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(terminal_service, "update_last_active", fail)
    _status(WAITING, 10)
    with pytest.raises(RuntimeError):
        terminal_service.dispatch_input(TID, "yes")
    wired.backend.send_keys.assert_called_once()
    assert len(needs_you_record._sends[TID]) == 1
    _status("processing", 20)
    assert store.rows()[0][4] == "answer"


def test_a_paste_that_goes_through_leaves_one_note(store: _Store, wired: SimpleNamespace) -> None:
    """The positive the refusal tests above are read against."""
    _status(WAITING, 10)
    terminal_service.dispatch_input(TID, "yes")
    assert len(needs_you_record._sends[TID]) == 1
    _status("processing", 20)
    assert store.rows()[0][3:5] == ("answered", "answer")


def _key_refused_by_identity_gate(wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _refused_by_identity_gate(wired, monkeypatch)


_REFUSED_KEYS = [
    pytest.param(_key_refused_by_identity_gate, TerminalInputBlockedError, id="identity-check"),
    pytest.param(_pane_is_the_shell_again, ProviderExitedInputBlockedError, id="pane-at-shell"),
]


@pytest.mark.parametrize("arrange, error", _REFUSED_KEYS)
def test_a_refused_key_leaves_no_note_and_the_pane_answer_reads_terminal(
    store: _Store,
    wired: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    arrange: Any,
    error: type,
) -> None:
    arrange(wired, monkeypatch)
    _status(WAITING, 10)
    with pytest.raises(error):
        terminal_service.send_special_key(TID, "Enter")
    wired.backend.send_special_key.assert_not_called()
    assert needs_you_record._sends == {}
    _status("processing", 20)
    assert store.rows()[0][3:5] == ("answered", "terminal")


def test_a_key_for_a_terminal_with_no_row_leaves_no_note(wired: SimpleNamespace) -> None:
    with pytest.raises(ValueError):
        terminal_service.send_special_key("ffff0000", "Enter")
    assert needs_you_record._sends == {}


@pytest.mark.parametrize(
    "error", [InputNotSentError("not written"), TerminalNotFoundError("no pane")]
)
def test_a_key_that_typed_nothing_leaves_no_note(
    store: _Store, wired: SimpleNamespace, error: Exception
) -> None:
    wired.backend.send_special_key.side_effect = error
    _status(WAITING, 10)
    with pytest.raises(type(error)):
        terminal_service.send_special_key(TID, "Enter")
    assert needs_you_record._sends == {}
    _status("processing", 20)
    assert store.rows()[0][3:5] == ("answered", "terminal")


def test_a_key_that_failed_in_the_send_keeps_its_note(
    store: _Store, wired: SimpleNamespace
) -> None:
    wired.backend.send_special_key.side_effect = RuntimeError("tmux timed out")
    _status(WAITING, 10)
    with pytest.raises(RuntimeError):
        terminal_service.send_special_key(TID, "Enter")
    assert len(needs_you_record._sends[TID]) == 1
    _status("processing", 20)
    assert store.rows()[0][3:5] == ("answered", "answer")


def test_an_interrupt_that_failed_in_the_send_is_still_no_answer(
    store: _Store, wired: SimpleNamespace
) -> None:
    wired.backend.send_special_key.side_effect = RuntimeError("tmux timed out")
    _status(WAITING, 10)
    with pytest.raises(RuntimeError):
        terminal_service.send_special_key(TID, "C-C")
    assert needs_you_record._sends == {}


def _herdr_app_backend_refusing_keys(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """The real ``HerdrAppBackend.send_special_key`` over a fake herdr-core that answers
    ``terminal.keys`` with ``error``."""
    from test.backends.fake_hc import FakeHc

    from cli_agent_orchestrator.backends.herdr_app_backend import (
        HerdrAppBackend,
        cao_home_label,
    )

    hc = FakeHc()
    hc.add_terminal(
        {
            "cao.managed": "1",
            "cao.home": cao_home_label(),
            "cao.session": "cao-demo",
            "cao.window": f"w-{TID}",
            "cao.terminal_id": TID,
        },
        name=f"cao-{TID}",
        foreground={"name": "codex", "cwd": "/tmp", "argv": ["codex"]},
    )
    real_call = hc.call

    def call(method: str, params: Any = None, timeout: float = 10.0) -> Any:
        if method == "terminal.keys":
            raise error
        return real_call(method, params, timeout)

    monkeypatch.setattr(hc, "call", call)
    backend = HerdrAppBackend(herdr_app_session="cao", client=hc)
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)


@pytest.mark.parametrize("how", ["bad key name", "terminal gone", "request never written"])
def test_a_key_the_herdr_core_did_not_type_leaves_no_note(
    store: _Store, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Through the real backend: what it says typed nothing must leave no note (issue #1768)."""
    from cli_agent_orchestrator.clients.hc_rpc import HcNotSentError, HcRpcError

    error: Exception = {
        "bad key name": HcRpcError("invalid_params", "terminal.keys: unknown key"),
        "terminal gone": HcRpcError("not_found", "no terminal"),
        "request never written": HcNotSentError("herdr-core unreachable for terminal.keys"),
    }[how]
    _herdr_app_backend_refusing_keys(wired, monkeypatch, error)
    _status(WAITING, 10)
    with pytest.raises(InputNotSentError):
        terminal_service.send_special_key(TID, "Enter")
    assert needs_you_record._sends == {}
    _status("processing", 20)  # the person answers in the pane
    assert store.rows()[0][3:5] == ("answered", "terminal")


@pytest.mark.parametrize("how", ["unavailable", "other kind", "timeout"])
def test_a_key_the_herdr_core_may_have_typed_keeps_its_note(
    store: _Store, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """``unavailable`` is pinned here: it is known for terminal.send, not for terminal.keys."""
    from cli_agent_orchestrator.clients.hc_rpc import HcRpcError

    error: Exception = {
        "unavailable": HcRpcError("unavailable", "terminal.keys unavailable"),
        "other kind": HcRpcError("internal", "input.rs failed"),
        "timeout": TimeoutError(),
    }[how]
    _herdr_app_backend_refusing_keys(wired, monkeypatch, error)
    _status(WAITING, 10)
    with pytest.raises(type(error)):
        terminal_service.send_special_key(TID, "Enter")
    assert len(needs_you_record._sends[TID]) == 1
    _status("processing", 20)
    assert store.rows()[0][3:5] == ("answered", "answer")


def test_a_key_that_goes_through_is_the_answer(store: _Store, wired: SimpleNamespace) -> None:
    _status(WAITING, 10)
    assert terminal_service.send_special_key(TID, "Enter") is True
    _status("processing", 20)
    assert store.rows()[0][3:5] == ("answered", "answer")


# --- which launch the row names, as main's own helper says ------------------
#
# ``database.get_newest_open_launch_ids`` is how CAO maps a terminal id to its current launch: the
# launch the terminal row names by ``launch_uid`` if that is still open, none if it has ended, and
# for a row without a ``launch_uid`` the newest open launch of the id. A question is asked of the
# same launch, so each test also checks that the row agrees with that helper.


def _launch_id_of_row(store: _Store, terminal_id: str) -> Any:
    ((launch_id,),) = store.sql(
        "SELECT launch_id FROM needs_you_record WHERE subject_id = ?", terminal_id
    )
    return launch_id


def _launch_id_by_uid(store: _Store, launch_uid: str) -> Any:
    ((launch_id,),) = store.sql("SELECT id FROM launch_records WHERE launch_uid = ?", launch_uid)
    return launch_id


def _named_terminal(terminal_id: str, launch_uid: str) -> None:
    database.create_terminal(
        terminal_id,
        "cao-demo",
        f"w-{terminal_id}",
        "kiro_cli",
        launch=database.LaunchInput(launch_uid=launch_uid),
    )


def test_the_row_names_the_launch_the_terminal_row_names(store: _Store) -> None:
    _named_terminal("cccc3333", "uid-c")
    _status(WAITING, 10, "cccc3333")
    named = _launch_id_by_uid(store, "uid-c")
    assert _launch_id_of_row(store, "cccc3333") == named
    assert database.get_newest_open_launch_ids(["cccc3333"]) == {"cccc3333": named}


def test_a_newer_open_launch_of_the_same_id_does_not_replace_the_named_one(
    store: _Store,
) -> None:
    """A reused terminal id: the terminal row names its own launch, not the newest record."""
    _named_terminal("cccc3333", "uid-c")
    database.create_launch_record("cccc3333", "cao-demo", "kiro_cli", None, None, None, None)
    _status(WAITING, 10, "cccc3333")
    named = _launch_id_by_uid(store, "uid-c")
    assert _launch_id_of_row(store, "cccc3333") == named
    assert database.get_newest_open_launch_ids(["cccc3333"]) == {"cccc3333": named}


def test_a_named_launch_that_has_ended_leaves_the_row_with_no_launch(store: _Store) -> None:
    """Not an older open launch of the same id: that is what main's helper says too."""
    database.create_launch_record("cccc3333", "cao-demo", "kiro_cli", None, None, None, None)
    _named_terminal("cccc3333", "uid-c")
    database.finalize_launch_records(["cccc3333"], "launch_failed", {"cccc3333": "uid-c"})
    assert database.get_newest_open_launch_ids(["cccc3333"]) == {}
    _status(WAITING, 10, "cccc3333")
    assert _launch_id_of_row(store, "cccc3333") is None


def test_a_terminal_row_without_a_launch_uid_keeps_the_newest_open_launch(store: _Store) -> None:
    """A row from before ``launch_uid`` existed: the old rule, as main's helper keeps it."""
    database.create_launch_record(TID, "cao-demo", "kiro_cli", None, None, None, None)
    newest = database.create_launch_record(TID, "cao-demo", "kiro_cli", None, None, None, None)
    _status(WAITING, 10)
    assert _launch_id_of_row(store, TID) == newest
    assert database.get_newest_open_launch_ids([TID]) == {TID: newest}


# --- what main changed about status and sends since the first version --------


def test_a_retry_after_a_failed_turn_cannot_reopen_the_row_that_the_error_ended(
    store: _Store, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2171: a person may retry while the CLI still runs. The error already ended the question."""
    monkeypatch.setattr(terminal_service, "_runs_after_failed_turn", lambda *a, **k: True)
    _status(WAITING, 10)
    _status("error", 12)
    wired.monitor.get_status.return_value = TerminalStatus.ERROR
    terminal_service.dispatch_input(TID, "try again", allow_failed_turn=True)
    assert len(needs_you_record._sends[TID]) == 1  # the retry is a send, and only noted
    _status("processing", 20)
    assert [row[2:5] for row in store.rows()] == [(_iso(12), "ended", "error")]


def test_a_retry_that_is_refused_after_a_failed_turn_leaves_no_note(
    store: _Store, wired: SimpleNamespace
) -> None:
    _status("error", 12)
    wired.monitor.get_status.return_value = TerminalStatus.ERROR
    with pytest.raises(ProviderExitedInputBlockedError):
        terminal_service.dispatch_input(TID, "try again", allow_failed_turn=False)
    assert needs_you_record._sends == {}


def _kiro_like_monitor(monkeypatch: pytest.MonkeyPatch, releases: bool) -> Any:
    monitor = status_monitor.StatusMonitor()
    provider = SimpleNamespace(waiting_release_on_processing=releases)
    monkeypatch.setattr(
        status_monitor, "provider_manager", SimpleNamespace(get_provider=lambda _id: provider)
    )
    return monitor


def test_a_prompt_answered_in_the_pane_is_released_and_recorded_when_work_resumes(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1437: an opted-in provider leaves waiting_user_answer as soon as work resumes.

    Before, the latch held the status for the whole turn, so the row closed only when the turn
    ended. Now the row closes at the resume, with the same outcome: CAO sent nothing.
    """
    monitor = _kiro_like_monitor(monkeypatch, releases=True)
    monitor._apply_detection(TID, TerminalStatus.WAITING_USER_ANSWER)
    _drain()
    assert [row[2:4] for row in store.rows()] == [(None, None)]
    monitor._apply_detection(TID, TerminalStatus.PROCESSING, settled=True)  # nothing armed it
    _drain()
    assert [row[3:5] for row in store.rows()] == [("answered", "terminal")]


def test_a_provider_that_does_not_release_keeps_the_row_open_until_the_turn_ends(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monitor = _kiro_like_monitor(monkeypatch, releases=False)
    monitor._apply_detection(TID, TerminalStatus.WAITING_USER_ANSWER)
    monitor._apply_detection(TID, TerminalStatus.PROCESSING, settled=True)
    _drain()
    assert [row[2:4] for row in store.rows()] == [(None, None)]  # still waiting as far as CAO says


def test_a_rollback_that_names_another_launch_leaves_the_question_of_the_live_terminal(
    store: _Store,
) -> None:
    """#2238: the rollback of a failed create deletes only a row of its own launch."""
    _named_terminal("cccc3333", "uid-new")
    _status(WAITING, 10, "cccc3333")
    assert (
        database.delete_terminal("cccc3333", end_reason="launch_failed", launch_uid="uid-old")
        is False
    )
    assert store.sql("SELECT closed_at FROM needs_you_record WHERE subject_id = 'cccc3333'") == [
        (None,)
    ]
    assert database.delete_terminal("cccc3333", end_reason="launch_failed", launch_uid="uid-new")
    assert store.sql("SELECT outcome, closed_via FROM needs_you_record") == [("ended", "delete")]


# --- the writers on their own -----------------------------------------------


def test_recording_unknown_directly_changes_nothing(store: _Store) -> None:
    _status(WAITING, 10)
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        needs_you_record.record_question_status(
            conn, TID, "unknown", observed_at=_iso(20), journal=True
        )
    assert store.rows() == [(TID, _iso(10), None, None, None, None)]


def test_closing_a_row_that_another_writer_closed_first_does_nothing(store: _Store) -> None:
    """A delete and a status write can both find the row open; only one of them closes it."""
    _status(WAITING, 10)
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        questions = needs_you_record.open_questions(conn, [TID])
    _status("processing", 20)
    events = store.events()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        closed = needs_you_record.close_questions(
            conn,
            questions,
            closed_at=_iso(30),
            outcome="ended",
            closed_via="delete",
            journal=True,
        )
    assert closed == 0
    assert store.rows()[0][2:5] == (_iso(20), "answered", "terminal")
    assert store.events() == events


# --- every backend's status changes reach the record ------------------------


def test_a_tmux_terminal_opens_and_closes_the_row_through_the_monitor(store: _Store) -> None:
    monitor = status_monitor.StatusMonitor()
    monitor._apply_detection(TID, TerminalStatus.WAITING_USER_ANSWER)
    _drain()
    assert [row[2:4] for row in store.rows()] == [(None, None)]
    monitor.notify_input_sent(TID)  # the next status is a new cycle, not a redraw
    monitor._apply_detection(TID, TerminalStatus.PROCESSING)
    _drain()
    assert [row[3:5] for row in store.rows()] == [("answered", "terminal")]


def test_a_herdr_tui_terminal_opens_and_closes_the_row(store: _Store) -> None:
    service = HerdrInboxService(socket_path="/tmp/test.sock")
    asyncio.run(service._record_agent_status(TID, "blocked", _at(10)))
    assert store.rows() == [(TID, _iso(10), None, None, None, None)]
    asyncio.run(service._record_agent_status(TID, "working", _at(20)))
    assert store.rows() == [(TID, _iso(10), _iso(20), "answered", "terminal", None)]


def test_a_herdr_app_terminal_opens_and_closes_the_row(store: _Store) -> None:
    herdr_app_inbox_service._record_status(TID, TerminalStatus.WAITING_USER_ANSWER)
    assert [row[2:4] for row in store.rows()] == [(None, None)]
    herdr_app_inbox_service._record_status(TID, TerminalStatus.PROCESSING)
    assert [row[3:5] for row in store.rows()] == [("answered", "terminal")]


# --- teardown through the service -------------------------------------------


def test_the_service_teardown_of_a_terminal_row_ends_its_question(store: _Store) -> None:
    """Session teardown, the retention sweep and the stale-row purge all end in this function."""
    _status(WAITING, 10)
    assert terminal_service.delete_terminal_row(TID, None, end_reason="deleted") is True
    (row,) = store.rows()
    assert row[2] is not None and row[3:5] == ("ended", "delete")


# --- which launch the row names ---------------------------------------------


def test_the_row_names_the_newest_open_launch_of_the_terminal(store: _Store) -> None:
    """The rule a change to how a terminal names its launch has to keep, or change on purpose."""
    database.create_launch_record(TID, "cao-demo", "kiro_cli", None, None, None, None)
    newest = database.create_launch_record(TID, "cao-demo", "kiro_cli", None, None, None, None)
    _status(WAITING, 10)
    assert store.sql("SELECT launch_id FROM needs_you_record") == [(newest,)]
