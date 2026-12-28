"""The idle-timeout sweep (#89) on a real SQLite store.

The status readers, the status rows, the inbox, the delegation edges, the keep marks and
the delivery lock are the production ones. Only the backend, the provider, the setting and
(except in the end-to-end test) the delete are doubles.
"""

import json
from datetime import datetime, timedelta, timezone
from test.services.test_ephemeral_bind import (  # noqa: F401
    launch_runtime,
    release_runtime,
    runtime_store,
)
from test.services.test_ephemeral_claim import claimed_store  # noqa: F401
from test.services.test_ephemeral_service import create_store  # noqa: F401
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.delegation import EdgeSource, EdgeState
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.manager import provider_manager
from cli_agent_orchestrator.services import cleanup_service, settings_service, terminal_service
from cli_agent_orchestrator.services.inbox_service import inbox_service
from cli_agent_orchestrator.services.settings_service import IdleTimeoutSettings
from cli_agent_orchestrator.services.status_monitor import status_monitor

CHILD = "aaaa0001"
SUPERVISOR = "bbbb0001"
WINDOW = 30  # minutes


def _ago(minutes):
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


class _World:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.deleted = []
        self.delivery_blocked = []  # per delete: was the delivery lock held?
        self.delete_result = True
        self.native = {}  # what the Herdr provider answers, by terminal
        self.swarm = set()
        self.backend = MagicMock()
        self.backend.supports_event_inbox.return_value = False

    def add(self, tid=CHILD, *, status="idle", quiet=60, caller=SUPERVISOR, active=600, **columns):
        """A terminal that reached ``status`` ``quiet`` minutes ago (None: no status row)."""
        with database.SessionLocal() as db:
            db.add(
                database.TerminalModel(
                    id=tid,
                    tmux_session="cao-s",
                    tmux_window=f"w-{tid}",
                    provider="claude_code",
                    caller_id=caller,
                    last_active=_ago(active),
                    **columns,
                )
            )
            db.commit()
        if quiet is not None:
            database.record_launch_status_event(tid, status, _ago(quiet))
        status_monitor._last_status[tid] = TerminalStatus(status)
        self.native[tid] = TerminalStatus(status)

    def sweep(self):
        return cleanup_service.sweep_idle_terminals()


_REAL_IDLE_TIMEOUT_SETTINGS = cleanup_service._idle_timeout_settings


@pytest.fixture
def world(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False}
    )
    database.Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(status_monitor, "_last_status", {})
    monkeypatch.setattr(
        cleanup_service, "_idle_timeout_settings", lambda: IdleTimeoutSettings(True, WINDOW)
    )
    w = _World(monkeypatch)
    monkeypatch.setattr(registry, "get_backend", lambda: w.backend)
    monkeypatch.setattr(
        provider_manager,
        "get_provider",
        lambda tid: SimpleNamespace(
            has_pending_native_swarm=tid in w.swarm, get_status=lambda buffer: w.native[tid]
        ),
    )

    def delete(tid, registry=None, *, end_reason):
        # No delivery may start between the decision and the kill: its message would be
        # marked DELIVERED and typed into a terminal that is about to go.
        with inbox_service.hold_delivery_if_idle(tid) as free:
            w.delivery_blocked.append(not free)
        w.deleted.append((tid, end_reason))
        return w.delete_result

    monkeypatch.setattr(terminal_service, "delete_terminal", delete)
    yield w
    engine.dispose()


@pytest.fixture(params=["tmux", "herdr"])
def any_backend(world, request):
    world.backend.supports_event_inbox.return_value = request.param == "herdr"
    return world


def test_off_does_nothing(world, monkeypatch):
    world.add()
    monkeypatch.setattr(cleanup_service, "_idle_timeout_settings", lambda: None)
    assert world.sweep() == {}
    assert world.deleted == []


@pytest.mark.parametrize(
    "saved, outcome",
    [
        ({}, {}),
        ({"terminal": {"idle_timeout": {"enabled": False}}}, {}),
        ({"terminal": {"idle_timeout": {"enabled": True}}}, {"closed": 1}),
    ],
    ids=["no block", "enabled false", "enabled true"],
)
def test_only_an_enabled_setting_closes_anything(world, monkeypatch, tmp_path, saved, outcome):
    """The real setting, read from settings.json, on a child the sweep would close."""
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(saved))
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", path)
    monkeypatch.setattr(cleanup_service, "_idle_timeout_settings", _REAL_IDLE_TIMEOUT_SETTINGS)
    world.add(quiet=61)
    assert world.sweep() == outcome
    assert len(world.deleted) == outcome.get("closed", 0)


@pytest.mark.parametrize("status", ["idle", "completed"])
def test_a_quiet_child_past_the_window_is_closed(any_backend, status):
    any_backend.add(status=status, quiet=WINDOW + 1)
    assert any_backend.sweep() == {"closed": 1}
    assert any_backend.deleted == [(CHILD, "idle_timeout")]


def test_just_under_the_window_is_left_open(any_backend):
    any_backend.add(quiet=WINDOW - 1)
    assert any_backend.sweep() == {"recent": 1}
    assert any_backend.deleted == []


@pytest.mark.parametrize(
    "status, reason",
    [
        ("processing", "busy"),
        ("waiting_user_answer", "busy"),
        ("error", "busy"),
        ("unknown", "unknown"),
    ],
)
def test_a_child_that_is_not_quiet_is_left_open(any_backend, status, reason):
    any_backend.add(status=status)
    assert any_backend.sweep() == {reason: 1}
    assert any_backend.deleted == []


def test_a_child_never_observed_is_unknown(world):
    world.add()
    status_monitor._last_status.clear()
    assert world.sweep() == {"unknown": 1}


def test_work_behind_an_idle_prompt_keeps_it_open(world):
    """The cached status reads idle while the provider's own sub-agents still run."""
    world.add()
    world.swarm.add(CHILD)
    assert status_monitor.cached_status(CHILD) == TerminalStatus.IDLE
    assert world.sweep() == {"busy": 1}
    assert world.deleted == []


def test_herdr_is_asked_again_before_the_close(world):
    """The newest status row can be older than what the pane shows now."""
    world.backend.supports_event_inbox.return_value = True
    world.add()
    world.native[CHILD] = TerminalStatus.PROCESSING
    assert world.sweep() == {"busy": 1}
    assert world.deleted == []


def test_a_child_that_starts_working_during_the_pass_is_left_open(world, monkeypatch):
    world.add()
    real = database.get_quiet_since

    def starts_working(*args):
        since = real(*args)
        world.swarm.add(CHILD)
        return since

    monkeypatch.setattr(database, "get_quiet_since", starts_working)
    assert world.sweep() == {"busy": 1}
    assert world.deleted == []


def test_a_supervisor_waiting_for_its_worker_is_left_open_until_the_answer(any_backend):
    any_backend.add()
    database.create_delegation_edge(CHILD, "cccc0001", EdgeSource.ASSIGN)
    assert any_backend.sweep() == {"waiting": 1}
    assert any_backend.deleted == []
    database.close_open_edges_for_terminal("cccc0001", EdgeState.WORKER_ENDED)
    assert any_backend.sweep() == {"closed": 1}


def test_a_worker_its_supervisor_waits_for_can_still_be_closed(world):
    """The link counts only for the terminal that waits; the delete tells the caller."""
    world.add()
    database.create_delegation_edge(SUPERVISOR, CHILD, EdgeSource.ASSIGN)
    assert world.sweep() == {"closed": 1}


def test_a_pending_inbox_message_keeps_it_open(world):
    world.add()
    with database.SessionLocal() as db:
        db.add(
            database.InboxModel(
                sender_id=SUPERVISOR, receiver_id=CHILD, message="more", status="pending"
            )
        )
        db.commit()
    assert world.sweep() == {"pending_inbox": 1}
    assert world.deleted == []


def test_a_message_being_delivered_keeps_it_open(world):
    """A delivery marks its message DELIVERED before the status can show the new turn."""
    world.add()
    with inbox_service.hold_delivery_if_idle(CHILD) as held:
        assert held
        assert world.sweep() == {"busy": 1}
    assert world.deleted == []


def test_no_delivery_can_start_while_the_terminal_is_closed(any_backend):
    any_backend.add()
    assert any_backend.sweep() == {"closed": 1}
    assert any_backend.delivery_blocked == [True]
    with inbox_service.hold_delivery_if_idle(CHILD) as free:
        assert free


def test_a_kept_child_belongs_to_the_keep_reaper(world):
    world.add()
    database.mark_terminal_kept(CHILD, "cao-s", kept_until=_ago(-5), reason="handoff", evict=[])
    assert world.sweep() == {"kept": 1}
    assert world.deleted == []


def test_a_root_terminal_is_never_closed(world):
    world.add(caller=None)
    assert world.sweep() == {"not_eligible": 1}
    assert world.deleted == []


@pytest.mark.parametrize(
    "columns",
    [
        {"deferred_init_failure_json": json.dumps({"reason": "x"})},
        {"deferred_init_external_owner": True},
        {"deferred_init_runtime_reclaimed": True},
    ],
)
def test_a_deferred_init_row_is_never_closed(world, columns):
    world.add(**columns)
    assert world.sweep() == {"not_eligible": 1}
    assert world.deleted == []


def test_no_status_row_leaves_nothing_to_measure_from(world):
    world.add(quiet=None)
    assert world.sweep() == {"no_record": 1}
    assert world.deleted == []


def test_input_after_the_quiet_row_restarts_the_clock(world):
    world.add(quiet=120, active=WINDOW - 1)
    assert world.sweep() == {"recent": 1}
    assert world.deleted == []


def test_a_deferred_teardown_is_not_reported_as_closed(world):
    world.add()
    world.delete_result = False
    assert world.sweep() == {"deferred": 1}


def test_one_failing_terminal_does_not_stop_the_pass(world, monkeypatch):
    world.add("dddd0001")
    world.add()
    real = database.get_terminal_metadata

    def metadata(tid):
        if tid == "dddd0001":
            raise RuntimeError("boom")
        return real(tid)

    monkeypatch.setattr(database, "get_terminal_metadata", metadata)
    assert world.sweep() == {"errors": 1, "closed": 1}
    assert world.deleted == [(CHILD, "idle_timeout")]


def test_a_failing_pass_never_raises(world, monkeypatch):
    def broken():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(database, "list_all_terminals", broken)
    assert world.sweep() == {"errors": 1}


@pytest.mark.asyncio
async def test_a_real_launch_is_torn_down_with_its_snapshot_and_end_reason(
    release_runtime, monkeypatch  # noqa: F811
):
    env, _, backend, _ = release_runtime
    backend.supports_event_inbox.return_value = False
    backend.get_history.return_value = "the work it did"
    tid = (await launch_runtime(release_runtime)).id
    monkeypatch.setattr(status_monitor, "_last_status", {tid: TerminalStatus.IDLE})
    monkeypatch.setattr(
        cleanup_service, "_idle_timeout_settings", lambda: IdleTimeoutSettings(True, WINDOW)
    )
    # Status rows and last_active count from this launch, so move the pass, not the rows.
    database.record_launch_status_event(tid, "idle")
    later = datetime.now(timezone.utc) + timedelta(minutes=WINDOW + 1)
    monkeypatch.setattr(
        cleanup_service, "datetime", SimpleNamespace(now=lambda tz: max(later, database._utcnow()))
    )

    # "unknown" is the fixture's supervisor, which nothing has observed.
    assert cleanup_service.sweep_idle_terminals() == {"closed": 1, "unknown": 1}

    assert database.get_terminal_metadata(tid) is None
    backend.kill_window.assert_called_once()
    assert "the work it did" in (env[2] / "logs" / f"{tid}.scrollback").read_text()
    record = database.get_launch_record(tid)
    assert record["end_reason"] == "idle_timeout" and record["ended_at"] is not None
