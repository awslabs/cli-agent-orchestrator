"""``launch_uid``: every launch has one id that never repeats, saved before its agent starts.

The create path is the real ``terminal_service.create_terminal`` on a real SQLite file.
Only the terminal backend, the FIFO reader and the agent CLI are doubles.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from test.fixtures.terminal_launch import install_launch_stubs
from typing import Any, Dict, Optional
from uuid import UUID

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import lineage_service, terminal_service

REAL_CREATE_ROW = database.create_terminal
REAL_DELETE_ROW = database.delete_terminal
TERMINAL = "worker-fixed"


class _Launcher:
    """Launches agents; ``provider`` and ``backend`` are the doubles behind them."""

    def __init__(self, provider: Any, backend: Any, providers: Any) -> None:
        self.provider, self.backend, self.providers = provider, backend, providers

    async def start(self, **values: Any) -> Any:
        values.setdefault("spawn_primitive", "operator_launch")
        return await terminal_service.create_terminal(
            "claude_code", "developer", new_session=True, **values
        )


@pytest.fixture
def launcher(monkeypatch, tmp_path) -> _Launcher:
    stubs = install_launch_stubs(monkeypatch, tmp_path)
    monkeypatch.setattr(terminal_service, "db_create_terminal", REAL_CREATE_ROW)
    monkeypatch.setattr(terminal_service, "db_delete_terminal", REAL_DELETE_ROW)
    return _Launcher(*stubs)


def _record(terminal_id: str = TERMINAL) -> Optional[Dict[str, Any]]:
    return database.get_launch_record(terminal_id)


def _launches(terminal_id: str = TERMINAL) -> list:
    with database.SessionLocal() as db:
        rows = db.query(database.LaunchRecordModel).filter_by(terminal_id=terminal_id)
        return [(row.launch_uid, row.end_reason) for row in rows.order_by("id")]


# --- A launch that starts ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_record_is_saved_before_the_agent_starts(launcher):
    seen = {}

    async def initialize():
        seen["row"] = database.get_terminal_metadata(TERMINAL)
        seen["record"] = _record()

    launcher.provider.initialize.side_effect = initialize
    terminal = await launcher.start()

    assert seen["record"]["launch_uid"] == seen["row"]["launch_uid"] == terminal.launch_uid
    assert UUID(terminal.launch_uid).version == 4
    assert seen["record"]["start_confirmed_at"] is None  # still starting
    after = _record()
    assert after["id"] == seen["record"]["id"]  # one launch, one record
    assert after["start_confirmed_at"] is not None
    assert after["ended_at"] is None


@pytest.mark.asyncio
async def test_a_deferred_launch_is_saved_first_and_confirmed_when_its_agent_is_up(launcher):
    ready = asyncio.Event()
    started = asyncio.Event()

    async def initialize():
        started.set()
        await ready.wait()

    launcher.provider.initialize.side_effect = initialize
    terminal = await launcher.start(defer_init=True)
    await asyncio.wait_for(started.wait(), timeout=10)
    assert _record()["launch_uid"] == terminal.launch_uid
    assert _record()["start_confirmed_at"] is None

    ready.set()
    for _ in range(200):
        if _record()["start_confirmed_at"] is not None:
            break
        await asyncio.sleep(0.01)
    assert _record()["start_confirmed_at"] is not None


@pytest.mark.asyncio
async def test_a_reused_terminal_id_gets_a_new_launch_uid(launcher):
    first = await launcher.start()
    assert database.delete_terminal(first.id, end_reason="deleted")
    second = await launcher.start()

    assert second.id == first.id
    assert second.launch_uid != first.launch_uid
    assert _launches() == [(first.launch_uid, "deleted"), (second.launch_uid, None)]


# --- A launch that fails to start ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_start_closes_the_record_as_failed(launcher, caplog):
    launcher.provider.initialize.side_effect = RuntimeError("no CLI")

    with pytest.raises(RuntimeError, match="no CLI"):
        await launcher.start()

    record = _record()
    assert record["end_reason"] == "launch_failed"
    assert record["ended_at"] is not None
    assert record["start_confirmed_at"] is None
    assert database.get_terminal_metadata(TERMINAL) is None
    assert f"(launch {record['launch_uid']})" in caplog.text  # how a user finds it


@pytest.mark.asyncio
async def test_a_failed_start_is_closed_also_when_its_row_is_kept(launcher):
    """The provider defers its cleanup, so the row stays as the handle for a later delete."""
    launcher.provider.initialize.side_effect = RuntimeError("no CLI")
    launcher.providers.cleanup_provider.return_value = False

    with pytest.raises(RuntimeError, match="no CLI"):
        await launcher.start()

    assert database.get_terminal_metadata(TERMINAL) is not None
    assert _record()["end_reason"] == "launch_failed"


@pytest.mark.asyncio
async def test_a_failed_start_never_closes_an_older_launch_of_the_same_id(launcher):
    """The older launch was never closed. It keeps its own state."""
    older = database.create_launch_record(TERMINAL, "s", "codex", None, None, None, None)
    launcher.provider.initialize.side_effect = RuntimeError("no CLI")

    with pytest.raises(RuntimeError, match="no CLI"):
        await launcher.start()

    assert [reason for _, reason in _launches()] == [None, "launch_failed"]
    assert database.get_launch_records_by_ids([older])[older]["ended_at"] is None


# --- A record that cannot be saved ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_write_stops_the_launch_with_a_clear_message(launcher, monkeypatch):
    def locked(*_args, **_kwargs):
        raise OperationalError(
            "INSERT INTO launch_records ...", {}, Exception("database is locked")
        )

    monkeypatch.setattr(database, "_add_launch_record", locked)

    with pytest.raises(terminal_service.LaunchNotSavedError) as failure:
        await launcher.start()

    assert str(failure.value) == (
        "CAO could not save this launch in its database, so it did not start the agent: "
        "database is locked"
    )
    launcher.provider.initialize.assert_not_called()
    launcher.providers.create_provider.assert_not_called()
    launcher.backend.kill_session.assert_called_once()  # the session made for it is gone
    assert database.get_terminal_metadata(TERMINAL) is None  # not a row without its record
    assert _record() is None


# --- While a launch is still starting ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_starting_launch_is_the_newest_open_one_for_every_reader(launcher):
    """Memory lineage and the backlog conductor read the launch that is starting, not an old one."""
    from cli_agent_orchestrator.services.backlog import conductor

    first = await launcher.start()
    database.delete_terminal(first.id, end_reason="deleted")
    seen = {}

    async def initialize():
        launch_id = _record()["id"]
        seen["store"] = database.get_newest_open_launch_ids([TERMINAL]) == {TERMINAL: launch_id}
        seen["parent"] = database.get_spawn_parent_info(TERMINAL).launch_id == launch_id
        (root,) = lineage_service.walk_lineage(TERMINAL)["nodes"]
        seen["lineage"] = (root["launch_id"], root["alive"]) == (launch_id, True)
        with database.SessionLocal() as db:
            raw = db.connection().connection.driver_connection
            seen["conductor"] = conductor.newest_open_launch(raw, TERMINAL) == launch_id

    launcher.provider.initialize.side_effect = initialize
    await launcher.start()

    assert seen == {"store": True, "parent": True, "lineage": True, "conductor": True}


@pytest.mark.asyncio
async def test_after_a_failed_launch_no_reader_takes_an_older_one_for_live(launcher):
    """The older launch of the id was never closed; the failed current one kept its row."""
    from cli_agent_orchestrator.services.backlog import conductor

    older = database.create_launch_record(TERMINAL, "s", "codex", None, None, None, None)
    launcher.provider.initialize.side_effect = RuntimeError("no CLI")
    launcher.providers.cleanup_provider.return_value = False
    with pytest.raises(RuntimeError, match="no CLI"):
        await launcher.start()
    assert database.get_terminal_metadata(TERMINAL) is not None

    assert database.get_newest_open_launch_ids([TERMINAL]) == {}
    parent = database.get_spawn_parent_info(TERMINAL)
    assert (parent.terminal_exists, parent.launch_id) == (True, None)
    (root,) = lineage_service.walk_lineage(TERMINAL)["nodes"]
    assert (root["launch_id"], root["alive"]) == (_record()["id"], False)
    with database.SessionLocal() as db:
        raw = db.connection().connection.driver_connection
        raw.row_factory = sqlite3.Row
        assert conductor.newest_open_launch(raw, TERMINAL) is None
        assert conductor.launch_live(raw, older, TERMINAL) is False
        assert conductor.observe(raw, older, TERMINAL) == "ended"


def test_a_row_without_an_id_keeps_the_rule_of_the_newest_open_launch(isolated_memory_db):
    from cli_agent_orchestrator.services.backlog import conductor

    database.create_terminal("old00001", "cao-old", "w", "codex")
    values = ("old00001", "cao-old", "codex", None, None, None, None)
    database.create_launch_record(*values)
    newest = database.create_launch_record(*values)

    assert database.get_newest_open_launch_ids(["old00001"]) == {"old00001": newest}
    assert database.get_spawn_parent_info("old00001").launch_id == newest
    with database.SessionLocal() as db:
        raw = db.connection().connection.driver_connection
        assert conductor.newest_open_launch(raw, "old00001") == newest


# --- A create that is cancelled ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cancel_while_the_agent_starts_leaves_everything_as_it_is(launcher):
    """The agent may be up by then, so CAO kills nothing and says that it does not know."""
    starting = asyncio.Event()

    async def initialize():
        starting.set()
        await asyncio.Event().wait()

    launcher.provider.initialize.side_effect = initialize
    create = asyncio.ensure_future(launcher.start())
    await asyncio.wait_for(starting.wait(), timeout=10)
    create.cancel()
    with pytest.raises(asyncio.CancelledError):
        await create

    launcher.backend.kill_session.assert_not_called()
    launcher.backend.kill_window.assert_not_called()
    assert database.get_terminal_metadata(TERMINAL)["launch_uid"] == _record()["launch_uid"]
    assert (_record()["ended_at"], _record()["start_confirmed_at"]) == (None, None)

    assert database.delete_terminal(TERMINAL, end_reason="deleted")
    assert _record()["end_reason"] == "deleted"


# --- Late writes, when another launch has the terminal id by then -----------------------------


def _replace(uid: Optional[str] = "uid-new") -> None:
    """Another create gets the same terminal id, in another session."""
    REAL_CREATE_ROW(
        TERMINAL, "cao-other", "w", "codex", launch=database.LaunchInput(launch_uid=uid)
    )


@pytest.mark.asyncio
async def test_a_late_teardown_never_ends_the_launch_that_got_the_id(launcher, monkeypatch):
    first = await launcher.start()
    real = database.finalize_launch_records

    def replaced_first(*args, **kwargs):
        _replace()  # after the delete was committed, before the old launch is ended
        return real(*args, **kwargs)

    monkeypatch.setattr(database, "finalize_launch_records", replaced_first)
    assert database.delete_terminal(TERMINAL, end_reason="deleted")

    assert _launches() == [(first.launch_uid, "deleted"), ("uid-new", None)]


@pytest.mark.parametrize("uid", ["uid-new", None], ids=["new", "without-uid"])
@pytest.mark.parametrize("step", ["SELECT terminals.launch_uid", "DELETE FROM terminals"])
def test_a_session_delete_leaves_an_id_that_another_session_got(isolated_memory_db, step, uid):
    """The listed row goes away and its id is used again before the delete reaches it."""
    REAL_CREATE_ROW(TERMINAL, "cao-s", "w", "codex", launch=database.LaunchInput(uid and "uid-old"))
    REAL_CREATE_ROW("worker-one", "cao-s", "w", "codex", launch=database.LaunchInput("uid-one"))
    moved = []

    def reuse_first(_conn, _cursor, statement, parameters, *_rest):
        if not moved and statement.startswith(step) and TERMINAL in parameters:
            moved.append(statement)
            assert REAL_DELETE_ROW(TERMINAL, end_reason="pane_closed")
            _replace(uid)

    event.listen(isolated_memory_db, "before_cursor_execute", reuse_first)
    try:
        deleted = database.delete_terminals_by_session("cao-s", end_reason="session_teardown")
    finally:
        event.remove(isolated_memory_db, "before_cursor_execute", reuse_first)

    assert moved and deleted == 1
    assert database.get_terminal_metadata("worker-one") is None
    assert _launches("worker-one") == [("uid-one", "session_teardown")]
    assert database.get_terminal_metadata(TERMINAL)["tmux_session"] == "cao-other"
    assert [reason for _, reason in _launches()] == ["pane_closed", None]


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.asyncio
async def test_a_late_start_result_never_reaches_the_launch_that_got_the_id(launcher, fails):
    """The first launch is deleted and its id reused while its own start still runs."""

    async def initialize():
        assert database.delete_terminal(TERMINAL, end_reason="deleted")
        _replace()
        with database.SessionLocal() as db:
            now = datetime.now(timezone.utc)
            db.add(
                database.KeptTerminalModel(
                    terminal_id=TERMINAL, session_name="cao-other", kept_until=now, reason="x"
                )
            )
            db.commit()
        if fails:
            raise RuntimeError("window gone")

    launcher.provider.initialize.side_effect = initialize
    if fails:
        with pytest.raises(RuntimeError, match="window gone"):
            await launcher.start()
    else:
        await launcher.start()

    assert [reason for _, reason in _launches()] == ["deleted", None]
    newest = _record()
    assert newest["launch_uid"] == "uid-new"
    assert newest["start_confirmed_at"] is None  # its own start is not done
    with database.SessionLocal() as db:
        assert db.get(database.KeptTerminalModel, TERMINAL) is not None
    assert database.get_terminal_metadata(TERMINAL)["launch_uid"] == "uid-new"


# --- A server restart during the start ----------------------------------------------------------


@pytest.mark.parametrize("window_closed, end_reason", [(False, None), (True, "launch_failed")])
@pytest.mark.parametrize("confirmed", [True, False])
def test_a_restart_ends_a_launch_only_when_cao_closed_its_window(
    isolated_memory_db, monkeypatch, confirmed, window_closed, end_reason
):
    """The first message failed, and says so. That is no evidence that the agent is not up."""
    database.create_terminal(
        "aaaa0001",
        "cao-s",
        "w",
        "kiro_cli" if window_closed else "codex",
        deferred_init_external_owner=True,
        initial_delivery={"state": "pending"},
        identity_verified=False if window_closed else None,
        launch=database.LaunchInput(launch_uid="uid-1"),
    )
    if confirmed:
        with database.SessionLocal() as db:
            row = db.query(database.LaunchRecordModel).filter_by(launch_uid="uid-1").one()
            row.start_confirmed_at = row.created_at
            db.commit()
    monkeypatch.setattr(terminal_service, "_reclaim_deferred_failure_runtime", lambda _tid: True)

    assert asyncio.run(terminal_service.recover_interrupted_deferred_init_external_owners())

    assert _launches("aaaa0001") == [("uid-1", end_reason)]
    row = database.get_terminal_metadata("aaaa0001")
    assert row["deferred_init_failure"]["kind"] == "interrupted_init"
    assert row["initial_delivery"]["state"] == "failed"
    (node,) = lineage_service.walk_lineage("aaaa0001")["nodes"]
    assert (node["start_confirmed_at"] is not None) is confirmed  # an open one says so


# --- Where a user sees it -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_id_is_shown_on_the_terminal_and_in_every_list(launcher):
    from cli_agent_orchestrator.models.terminal import Terminal

    terminal = await launcher.start()
    shown = [
        terminal_service.get_terminal(terminal.id),
        *database.list_terminals_by_session(terminal.session_name),
        *database.list_terminals_in_sessions([terminal.session_name]),
        *database.list_all_terminals(),
        *lineage_service.walk_lineage(terminal.id)["nodes"],
    ]
    assert [item["launch_uid"] for item in shown] == [terminal.launch_uid] * 5
    assert Terminal(**{"status": "idle", **terminal.model_dump()}).launch_uid == terminal.launch_uid


def test_an_old_row_has_no_id_and_none_is_invented(isolated_memory_db):
    database.create_terminal("old00001", "cao-old", "w", "codex")
    database.create_launch_record("old00001", "cao-old", "codex", None, None, None, None)

    database.confirm_launch_started(None)

    assert database.get_terminal_metadata("old00001")["launch_uid"] is None
    assert _record("old00001")["launch_uid"] is None
    assert _record("old00001")["start_confirmed_at"] is None
    (node,) = lineage_service.walk_lineage("old00001")["nodes"]
    assert node["launch_uid"] is None and node["launch_id"] is not None
