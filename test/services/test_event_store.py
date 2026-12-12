"""Data Foundation P0: the opt-in durable event store and the lineage/event retention.

``data_foundation.events.enabled`` (env ``CAO_EVENT_STORE_ENABLED``) is off by
default. Off: nothing is written and the ring starts empty, as before. On: every
``EventLog`` row is mirrored to the ``events`` table, a restarted process refills
its ring from it, an AG-UI Last-Event-ID taken before the restart replays exactly
the later rows, and retention prunes old rows.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from test._support.agui_stream_harness import LegacyFramingClient
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import EventModel, SpawnEdgeInput
from cli_agent_orchestrator.services import data_foundation, event_log_service
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.services.event_log_service import get_event_log, reset_event_log


@pytest.fixture
def store_on(monkeypatch, isolated_memory_db):
    monkeypatch.setenv("CAO_EVENT_STORE_ENABLED", "true")
    reset_event_log()
    get_event_log().attach_store()  # what the cao-server lifespan does
    yield
    data_foundation.flush_event_sink()
    reset_event_log()


@pytest.fixture
def store_off(monkeypatch, isolated_memory_db):
    monkeypatch.delenv("CAO_EVENT_STORE_ENABLED", raising=False)
    reset_event_log()
    yield
    data_foundation.flush_event_sink()
    reset_event_log()


def _stored() -> list:
    data_foundation.flush_event_sink()
    with database.SessionLocal() as db:
        return [
            (row.seq, row.id, row.kind, row.terminal_id)
            for row in db.query(EventModel).order_by(EventModel.seq)
        ]


def _restart() -> None:
    """A new cao-server process: the singleton is rebuilt and the lifespan attaches it."""
    reset_event_log()
    get_event_log().attach_store()


def _launch(terminal_id: str, trace_id: str, span_id: str) -> None:
    database.create_launch_record(
        terminal_id=terminal_id,
        session_name="s",
        provider="kiro_cli",
        target_name="dev",
        target_kind="installed",
        launched_model=None,
        model_honored=None,
        spawn_edge=SpawnEdgeInput(
            "operator_launch", "root", None, None, "operator", None, trace_id, span_id, None
        ),
    )


def _append(n: int) -> list:
    log = get_event_log()
    return [
        log.append("launch", f"term-{i}", "sess", {"event_type": "post_create_terminal", "i": i})
        for i in range(n)
    ]


class TestSetting:
    def test_off_by_default(self, monkeypatch):
        monkeypatch.delenv("CAO_EVENT_STORE_ENABLED", raising=False)
        assert data_foundation.event_store_enabled() is False
        assert ConfigService.get_config().data_foundation.events.enabled is False

    def test_env_var_turns_it_on(self, monkeypatch):
        monkeypatch.setenv("CAO_EVENT_STORE_ENABLED", "1")
        assert data_foundation.event_store_enabled() is True

    def test_settings_file_turns_it_on_and_validates(self, monkeypatch):
        monkeypatch.delenv("CAO_EVENT_STORE_ENABLED", raising=False)
        ConfigService.set("data_foundation.events.enabled", True)
        assert data_foundation.event_store_enabled() is True
        ConfigService.set("data_foundation.events.retention_days", 3)
        assert data_foundation.event_store_retention_days() == 3
        ConfigService.set("data_foundation.spawn_edges.retention_days", 0)
        assert data_foundation.spawn_edges_retention_days() == 0
        with pytest.raises(ValueError):
            ConfigService.set("data_foundation.events.enabled", "yes")
        with pytest.raises(ValueError):
            ConfigService.set("data_foundation.events.retention_days", -1)
        with pytest.raises(ValueError):
            ConfigService.set("data_foundation.events.retention_days", True)
        with pytest.raises(ValueError):
            ConfigService.set("data_foundation.nope", 1)
        ConfigService.set("data_foundation.events.enabled", False)
        assert data_foundation.event_store_enabled() is False

    def test_the_setting_is_read_once_while_the_file_is_unchanged(self, monkeypatch):
        """PR #1654: many events cause at most one settings read; a changed file is seen."""
        monkeypatch.delenv("CAO_EVENT_STORE_ENABLED", raising=False)
        ConfigService.set("data_foundation.events.enabled", True)
        monkeypatch.setattr(data_foundation, "_enabled_cache", None)
        real_get = ConfigService.get
        reads: list = []

        def counting_get(path, *args, **kwargs):
            if path == data_foundation.EVENTS_ENABLED_KEY:
                reads.append(path)
            return real_get(path, *args, **kwargs)

        monkeypatch.setattr(ConfigService, "get", staticmethod(counting_get))
        assert all(data_foundation.event_store_enabled() for _ in range(200))
        assert len(reads) == 1
        ConfigService.set("data_foundation.events.enabled", False)
        assert data_foundation.event_store_enabled() is False
        assert len(reads) == 2
        monkeypatch.setenv("CAO_EVENT_STORE_ENABLED", "true")
        assert data_foundation.event_store_enabled() is True
        assert len(reads) == 3

    def test_publisher_events_with_the_store_off_read_the_setting_once(self, monkeypatch):
        """With both surfaces off, N publisher events read the store setting at most once."""
        from cli_agent_orchestrator.plugins.builtin import event_log_publisher

        monkeypatch.delenv("CAO_EVENT_STORE_ENABLED", raising=False)
        monkeypatch.setattr(data_foundation, "_enabled_cache", None)
        monkeypatch.setattr(event_log_publisher, "agui_surface_enabled", lambda: False)
        real_get = ConfigService.get
        reads: list = []

        def counting_get(path, *args, **kwargs):
            if path == data_foundation.EVENTS_ENABLED_KEY:
                reads.append(path)
            return real_get(path, *args, **kwargs)

        monkeypatch.setattr(ConfigService, "get", staticmethod(counting_get))
        log = get_event_log()
        before = len(log)
        publisher = event_log_publisher.EventLogPublisher()
        for i in range(50):
            publisher._emit("post_kill_terminal", f"t-{i}", "s", {"event_type": "x"})
        assert len(reads) == 1
        assert len(log) == before

    def test_invalid_retention_reads_as_default(self, monkeypatch):
        monkeypatch.setenv("CAO_EVENT_STORE_RETENTION_DAYS", "-5")
        assert data_foundation.event_store_retention_days() == 14


class TestOff:
    def test_nothing_is_written_and_the_ring_starts_empty(self, store_off):
        _append(3)
        assert len(get_event_log()) == 3
        assert _stored() == []
        reset_event_log()
        assert len(get_event_log()) == 0

    @pytest.mark.asyncio
    async def test_publisher_still_noops_without_agui(self, store_off, monkeypatch):
        from cli_agent_orchestrator.plugins.builtin import event_log_publisher as pub

        monkeypatch.setattr(pub, "agui_surface_enabled", lambda: False)
        bus = MagicMock()
        monkeypatch.setattr(pub, "get_bus", lambda: bus)
        pub.EventLogPublisher()._emit("post_create_terminal", "t1", "s", {"event_type": "x"})
        assert len(get_event_log()) == 0
        assert _stored() == []
        bus.publish.assert_not_called()


class TestOn:
    def test_rows_are_written_in_order_with_the_same_ids(self, store_on):
        events = _append(5)
        rows = _stored()
        assert [r[1] for r in rows] == [e["id"] for e in events]
        assert [r[0] for r in rows] == sorted(r[0] for r in rows)
        assert {r[3] for r in rows} == {f"term-{i}" for i in range(5)}

    def test_a_restart_refills_the_ring_from_disk(self, store_on):
        events = _append(4)
        data_foundation.flush_event_sink()
        _restart()
        refilled = get_event_log().history()
        assert [e["id"] for e in refilled] == [e["id"] for e in events]
        assert refilled[0]["detail"] == events[0]["detail"]
        assert get_event_log().after_id(events[1]["id"]) == refilled[2:]
        # Refilled rows are not written again.
        assert len(_stored()) == 4

    def test_refill_keeps_only_the_ring_capacity_newest(self, store_on):
        rows = [
            {
                "id": f"id-{i}",
                "kind": "other",
                "terminal_id": None,
                "session_name": None,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "detail": {},
            }
            for i in range(event_log_service.RING_CAPACITY + 5)
        ]
        database.insert_events(rows)
        _restart()
        history = get_event_log().history()
        assert len(history) == event_log_service.RING_CAPACITY
        assert history[-1]["id"] == rows[-1]["id"]
        assert history[0]["id"] == rows[5]["id"]

    def test_events_carry_their_terminals_trace_ids(self, store_on):
        record_id = database.create_launch_record(
            terminal_id="aaaa0001",
            session_name="s",
            provider="kiro_cli",
            target_name="dev",
            target_kind="installed",
            launched_model=None,
            model_honored=None,
            spawn_edge=SpawnEdgeInput(
                primitive="operator_launch",
                parent_source="root",
                parent_terminal_id=None,
                parent_launch_id=None,
                root_reason="operator",
                run_id=None,
                trace_id="a" * 32,
                span_id="b" * 16,
                parent_span_id=None,
            ),
        )
        assert record_id is not None
        get_event_log().append("launch", "aaaa0001", "s", {})
        data_foundation.flush_event_sink()
        with database.SessionLocal() as db:
            row = db.query(EventModel).one()
        assert (row.trace_id, row.span_id) == ("a" * 32, "b" * 16)

    @pytest.mark.parametrize("b_row_live", [True, False])
    def test_events_keep_their_incarnation_however_late_the_writer_runs(
        self, store_on, monkeypatch, b_row_live
    ):
        """A's teardown event and B's events (B reused A's id; B's record failed)
        are both queued before the writer drains. B's terminal row is still live, or
        B was already torn down: either way each event keeps the trace ids of the
        incarnation it happened in, as stamped by ``EventLog.append``."""
        queued: list = []
        monkeypatch.setattr(data_foundation.get_event_sink(), "submit", queued.append)
        tid = "reuse002"
        _launch(tid, "a" * 32, "b" * 16)
        data_foundation.note_launch_trace(tid, "a" * 32, "b" * 16)
        a_kill = get_event_log().append("other", tid, "s", {"event_type": "post_kill_terminal"})
        data_foundation.note_launch_trace(tid, None, None)  # B allocated the id; no record
        b_event = get_event_log().append("other", tid, "s", {})
        if b_row_live:
            database.create_terminal(tid, "cao-s", "w", "kiro_cli")
        database.insert_events(queued)
        with database.SessionLocal() as db:
            rows = {r.id: (r.trace_id, r.span_id) for r in db.query(EventModel)}
        assert rows[a_kill["id"]] == ("a" * 32, "b" * 16)
        assert rows[b_event["id"]] == (None, None)

    def test_a_queued_event_keeps_its_launch_trace_across_terminal_id_reuse(self, store_on):
        """The writer resolves trace ids by event time, not the newest edge at write time."""
        _launch("reuse001", "a" * 32, "b" * 16)
        before = {
            "id": "ev-before",
            "kind": "launch",
            "terminal_id": "reuse001",
            "session_name": "s",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "detail": {},
        }
        # The id is reused by launch B while ``before`` still waits for the writer.
        _launch("reuse001", "c" * 32, "d" * 16)
        after = {**before, "id": "ev-after", "timestamp": datetime.now(timezone.utc).isoformat()}
        database.insert_events([before, after])
        with database.SessionLocal() as db:
            rows = {r.id: (r.trace_id, r.span_id) for r in db.query(EventModel)}
        assert rows["ev-before"] == ("a" * 32, "b" * 16)
        assert rows["ev-after"] == ("c" * 32, "d" * 16)

    def test_ui_props_stay_live_but_never_reach_disk(self, store_on):
        secret = "approve deleting prod-db? token=hunter2"
        detail = {
            "event_type": "agent_ui",
            "ui": {"component": "approval_card", "props": {"text": secret}},
        }
        event = get_event_log().append("other", "t1", "s", detail)
        assert get_event_log().history()[-1]["detail"]["ui"]["props"] == {"text": secret}
        data_foundation.flush_event_sink()
        with database.SessionLocal() as db:
            stored = db.query(EventModel).filter(EventModel.id == event["id"]).one().detail_json
        assert secret not in stored
        assert json.loads(stored)["ui"] == {"component": "approval_card", "props_stored": False}

    def test_a_refilled_ui_intent_replays_marked_as_stripped(self, store_on):
        from cli_agent_orchestrator.services.agui_stream import to_agui_event

        detail = {"event_type": "agent_ui", "ui": {"component": "approval_card", "props": {"t": 1}}}
        event = get_event_log().append("other", "t1", "s", detail)
        _, live = to_agui_event(event)
        assert "props_stored" not in live["value"]
        data_foundation.flush_event_sink()
        reset_event_log()
        get_event_log().attach_store()  # a restarted cao-server
        refilled = [e for e in get_event_log().history() if e["id"] == event["id"]]
        _, frame = to_agui_event(refilled[0])
        assert frame["value"]["component"] == "approval_card"
        assert frame["value"]["props"] == {}
        assert frame["value"]["props_stored"] is False

    def _stored_detail(self, event_id: str) -> dict:
        data_foundation.flush_event_sink()
        with database.SessionLocal() as db:
            row = db.query(EventModel).filter(EventModel.id == event_id).one()
        return json.loads(row.detail_json)

    def test_emit_ui_route_props_never_reach_disk(self, store_on, monkeypatch):
        from fastapi.testclient import TestClient

        import cli_agent_orchestrator.api.main as main

        monkeypatch.setenv("CAO_AGUI_ENABLED", "true")
        monkeypatch.setattr(main, "is_auth_enabled", lambda: False)
        secret = "ship it? the key is hunter2"
        resp = TestClient(main.app, base_url="http://localhost").post(
            "/agui/v1/emit_ui",
            json={"component": "approval_card", "props": {"title": secret}, "terminal_id": "t1"},
        )
        assert resp.status_code == 200, resp.text
        event_id = resp.json()["event_id"]
        live = [e for e in get_event_log().history() if e["id"] == event_id]
        assert live[0]["detail"]["ui"]["props"] == {"title": secret}
        stored = self._stored_detail(event_id)
        assert secret not in json.dumps(stored)
        assert stored["ui"] == {"component": "approval_card", "props_stored": False}

    def test_in_process_emitter_props_never_reach_disk(self, store_on, monkeypatch):
        from cli_agent_orchestrator.services.agui.base import InProcessUiEmitter

        monkeypatch.setenv("CAO_AGUI_ENABLED", "true")
        monkeypatch.setattr("cli_agent_orchestrator.services.sse_bus.get_bus", MagicMock)
        secret = "approve the payroll export, signed by the owner"
        InProcessUiEmitter().emit_intent("choice_prompt", {"question": secret}, terminal_id="t2")
        event = get_event_log().history()[-1]
        assert event["detail"]["ui"]["props"] == {"question": secret}
        stored = self._stored_detail(event["id"])
        assert secret not in json.dumps(stored)
        assert stored["ui"] == {"component": "choice_prompt", "props_stored": False}

    @pytest.mark.parametrize(
        "more, kept",
        [(3, 3), (0, None), (-2, None), (True, None), ("5", None), (2.0, None)],
    )
    def test_a_refusal_keeps_only_a_positive_integer_fold_count(self, more, kept):
        event = {"id": "r", "detail": {"ui": {"component": "x.1234abcd", "more_refused": more}}}
        ui = data_foundation.disk_projection(event)["detail"]["ui"]
        assert ui.get("more_refused") == kept
        assert ui["component"] == "x.1234abcd"

    def test_agent_supplied_ids_are_bounded_on_disk(self, store_on):
        """``/agui/v1/emit_ui`` takes terminal_id/session_name unbounded; disk does not."""
        long = "x" * 10_000
        detail = {"ui": {"component": long, "props": {"a": 1}}}
        event = get_event_log().append("other", long, long, detail)
        assert get_event_log().history()[-1]["terminal_id"] == long  # live ring unchanged
        data_foundation.flush_event_sink()
        with database.SessionLocal() as db:
            row = db.query(EventModel).filter(EventModel.id == event["id"]).one()
            stored = (row.terminal_id, row.session_name, json.loads(row.detail_json))
        assert stored[0] == "x" * data_foundation.MAX_STORED_TERMINAL_ID
        assert stored[1] == "x" * data_foundation.MAX_STORED_LABEL
        assert stored[2]["ui"]["component"] == "x" * data_foundation.MAX_STORED_LABEL

    def test_a_refusal_record_round_trips_its_fold_count(self, store_on):
        from cli_agent_orchestrator.services.agui.refusal import refusal_detail

        event = get_event_log().append("other", None, None, refusal_detail("x.1234abcd", 4))
        assert self._stored_detail(event["id"])["ui"]["more_refused"] == 4
        _restart()
        assert get_event_log().history()[-1]["detail"]["ui"]["more_refused"] == 4

    def test_a_process_that_never_attaches_never_touches_the_store(self, store_on, monkeypatch):
        """The MCP server builds its own ring: no refill read and no disk write."""
        _append(2)
        data_foundation.flush_event_sink()
        reset_event_log()  # a non-server process: nothing calls attach_store
        load = MagicMock(side_effect=AssertionError("read the events table"))
        monkeypatch.setattr(data_foundation, "load_recent_events", load)
        assert get_event_log().history() == []
        get_event_log().append("launch", "t9", "s", {})
        assert len(_stored()) == 2
        load.assert_not_called()

    def test_only_the_server_lifespan_attaches_the_store(self):
        from pathlib import Path

        src = Path(data_foundation.__file__).resolve().parents[1]
        callers = sorted(
            p.relative_to(src).as_posix()
            for p in src.rglob("*.py")
            if "attach_store)" in p.read_text(encoding="utf-8")
            or ".attach_store()" in p.read_text(encoding="utf-8")
        )
        assert callers == ["api/main.py"]

    def test_a_full_backlog_drops_disk_writes_only(self, store_on, monkeypatch):
        sink = data_foundation.EventSink(capacity=0)
        monkeypatch.setattr(data_foundation, "_sink", sink)
        _append(2)
        assert len(get_event_log()) == 2
        assert sink.dropped == 2
        assert _stored() == []

    @pytest.mark.asyncio
    async def test_publisher_records_without_agui_but_never_publishes(self, store_on, monkeypatch):
        from cli_agent_orchestrator.plugins.builtin import event_log_publisher as pub

        monkeypatch.setattr(pub, "agui_surface_enabled", lambda: False)
        bus = MagicMock()
        monkeypatch.setattr(pub, "get_bus", lambda: bus)
        pub.EventLogPublisher()._emit("post_create_terminal", "t1", "s", {"event_type": "x"})
        assert len(get_event_log()) == 1
        assert len(_stored()) == 1
        bus.publish.assert_not_called()

    def test_agui_last_event_id_replay_survives_a_restart(self, store_on, monkeypatch):
        import cli_agent_orchestrator.api.main as main

        events = _append(3)
        data_foundation.flush_event_sink()
        _restart()

        class _EmptyBus:
            def register(self, overflow_close: bool = False):
                return object()

            def unregister(self, sub):
                pass

            async def drain(self, sub):
                for _ in ():
                    yield _

        monkeypatch.setenv("CAO_AGUI_ENABLED", "true")
        monkeypatch.setattr(main, "is_auth_enabled", lambda: False)
        monkeypatch.setattr("cli_agent_orchestrator.services.sse_bus.get_bus", lambda: _EmptyBus())
        client = LegacyFramingClient(main.app, base_url="http://localhost")
        with client.stream(
            "GET", "/agui/v1/stream", headers={"Last-Event-ID": events[0]["id"]}
        ) as resp:
            assert resp.status_code == 200
            body = "".join(resp.iter_text())
        assert f"id: {events[0]['id']}" not in body
        assert body.count(f"id: {events[1]['id']}") == 1
        assert body.count(f"id: {events[2]['id']}") == 1


class TestRetention:
    def _age_rows(self, days: int) -> None:
        old = datetime.now(timezone.utc) - timedelta(days=days)
        with database.SessionLocal() as db:
            db.query(EventModel).update({"created_at": old})
            db.query(database.SpawnEdgeModel).update({"created_at": old})
            db.commit()

    def test_old_events_are_pruned_and_zero_keeps_all(self, store_on, monkeypatch):
        _append(3)
        data_foundation.flush_event_sink()
        self._age_rows(30)
        _append(1)
        monkeypatch.setenv("CAO_EVENT_STORE_RETENTION_DAYS", "0")
        assert data_foundation.prune_expired_events() == 0
        assert len(_stored()) == 4
        monkeypatch.setenv("CAO_EVENT_STORE_RETENTION_DAYS", "14")
        assert data_foundation.prune_expired_events() == 3
        assert len(_stored()) == 1

    def test_ended_edges_are_pruned_but_a_live_launch_keeps_its_edge(self, isolated_memory_db):
        def launch(terminal_id: str) -> None:
            database.create_launch_record(
                terminal_id=terminal_id,
                session_name="s",
                provider="kiro_cli",
                target_name="dev",
                target_kind="installed",
                launched_model=None,
                model_honored=None,
                spawn_edge=SpawnEdgeInput(
                    "operator_launch",
                    "root",
                    None,
                    None,
                    "operator",
                    None,
                    "a" * 32,
                    "b" * 16,
                    None,
                ),
            )

        launch("live0001")
        launch("done0001")
        database.finalize_launch_records(["done0001"], "deleted")
        self._age_rows(120)
        assert data_foundation.prune_expired_spawn_edges() == 1
        assert [e["terminal_id"] for e in database.list_spawn_edges()] == ["live0001"]
        # The launch record itself is never deleted.
        assert database.get_launch_record("done0001") is not None

    @pytest.mark.asyncio
    async def test_the_prune_daemon_expires_rows_while_idle_and_after_turn_off(
        self, store_on, monkeypatch
    ):
        """No writes and the store turned off: the hourly pass still deletes old rows."""
        _append(2)
        data_foundation.flush_event_sink()
        self._age_rows(30)
        monkeypatch.setenv("CAO_EVENT_STORE_ENABLED", "false")
        sleeps: list = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 3:
                raise asyncio.CancelledError

        monkeypatch.setattr(data_foundation.asyncio, "sleep", fake_sleep)
        prune = MagicMock(wraps=data_foundation.prune_expired_events)
        monkeypatch.setattr(data_foundation, "prune_expired_events", prune)
        with pytest.raises(asyncio.CancelledError):
            await data_foundation.event_store_prune_daemon()
        assert sleeps == [data_foundation.PRUNE_INTERVAL_S] * 3
        assert prune.call_count == 2
        assert _stored() == []

    @pytest.mark.asyncio
    async def test_the_prune_daemon_survives_a_failed_pass(self, monkeypatch):
        calls: list = []

        async def fake_sleep(seconds):
            if len(calls) == 2:
                raise asyncio.CancelledError

        def boom():
            calls.append(1)
            raise RuntimeError("db locked")

        monkeypatch.setattr(data_foundation.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(data_foundation, "prune_expired_events", boom)
        with pytest.raises(asyncio.CancelledError):
            await data_foundation.event_store_prune_daemon()
        assert len(calls) == 2

    def test_startup_cleanup_runs_both_sweeps(self, isolated_memory_db):
        from cli_agent_orchestrator.services import cleanup_service

        with (
            patch.object(data_foundation, "prune_expired_spawn_edges", return_value=0) as edges,
            patch.object(data_foundation, "prune_expired_events", return_value=0) as events,
        ):
            cleanup_service.cleanup_old_data()
        edges.assert_called_once()
        events.assert_called_once()

    def test_startup_cleanup_prunes_even_when_an_earlier_sweep_fails(self, isolated_memory_db):
        """spawn_edges has no other pruner: a failed terminal/inbox sweep must not skip it."""
        from cli_agent_orchestrator.services import cleanup_service

        with (
            patch.object(cleanup_service, "SessionLocal", side_effect=RuntimeError("db locked")),
            patch.object(data_foundation, "prune_expired_spawn_edges", return_value=0) as edges,
            patch.object(data_foundation, "prune_expired_events", return_value=0) as events,
        ):
            cleanup_service.cleanup_old_data()
        edges.assert_called_once()
        events.assert_called_once()

    def test_a_huge_retention_saturates_instead_of_raising(self, store_on, monkeypatch):
        _append(1)
        data_foundation.flush_event_sink()
        self._age_rows(30)
        monkeypatch.setenv("CAO_EVENT_STORE_RETENTION_DAYS", "10000000")
        monkeypatch.setenv("CAO_SPAWN_EDGES_RETENTION_DAYS", "10000000")
        assert data_foundation._cutoff(10_000_000) == datetime.min.replace(tzinfo=timezone.utc)
        assert data_foundation.prune_expired_events() == 0
        assert data_foundation.prune_expired_spawn_edges() == 0
        assert len(_stored()) == 1

    def test_startup_cleanup_survives_a_huge_retention(self, isolated_memory_db, monkeypatch):
        from cli_agent_orchestrator.services import cleanup_service

        monkeypatch.setenv("CAO_EVENT_STORE_RETENTION_DAYS", "10000000")
        monkeypatch.setenv("CAO_SPAWN_EDGES_RETENTION_DAYS", "10000000")
        cleanup_service.cleanup_old_data()  # raised OverflowError before


class TestSinkWriteFailures:
    def test_a_db_fault_logs_once_per_minute_with_a_count(
        self, isolated_memory_db, monkeypatch, caplog
    ):
        def broken(rows):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(database, "insert_events", broken)
        sink = data_foundation.EventSink()
        try:
            for i in range(5):
                sink.submit({"id": f"e{i}"})
            sink.flush()
        finally:
            sink.shutdown(timeout=5)
        assert sink.write_failures == 5
        warnings = [r for r in caplog.records if "Event store write failed" in r.getMessage()]
        assert len(warnings) == 1


class TestSinkShutdown:
    def test_shutdown_is_bounded_and_cancels_the_backlog(self, isolated_memory_db, monkeypatch):
        import threading

        gate = threading.Event()
        started = threading.Event()

        def slow_insert(rows):
            started.set()
            gate.wait(60)

        monkeypatch.setattr(database, "insert_events", slow_insert)
        sink = data_foundation.EventSink()
        try:
            for i in range(5):
                sink.submit({"id": f"e{i}"})
            assert started.wait(30)
            # Bounded: shutdown returns while the first write is still blocked on
            # ``gate`` (an unbounded one would never return before ``gate.set()``).
            cancelled = sink.shutdown(timeout=0.2)
            assert not gate.is_set()
            assert cancelled == 4  # the one running write is left to finish
            sink.submit({"id": "late"})
            assert sink.dropped == 1
        finally:
            gate.set()

    def test_shutdown_waits_for_the_running_write_before_returning(
        self, isolated_memory_db, monkeypatch
    ):
        """The lock is released only after the in-flight write has committed.

        Counted, not timed: the first write blocks until shutdown has cancelled
        the queue and starts waiting for the running write; only then is it let go.
        """
        import threading

        release = threading.Event()
        started = threading.Event()
        committed: list = []

        def blocking_insert(rows):
            started.set()
            assert release.wait(30)
            committed.extend(rows)

        real_wait = data_foundation.wait_futures

        def wait_then_release(futures, timeout=None):
            release.set()  # shutdown reached its wait for the running write
            return real_wait(futures, timeout=30)

        monkeypatch.setattr(database, "insert_events", blocking_insert)
        monkeypatch.setattr(data_foundation, "wait_futures", wait_then_release)
        sink = data_foundation.EventSink()
        for i in range(10):
            sink.submit({"id": f"e{i}"})
        assert started.wait(30)
        cancelled = sink.shutdown(timeout=0.2)
        assert [r["id"] for r in committed] == ["e0"]  # committed before shutdown returned
        assert cancelled == 9

    def test_submit_never_raises_while_shutdown_closes_the_executor(
        self, isolated_memory_db, monkeypatch
    ):
        import threading

        monkeypatch.setattr(database, "insert_events", lambda rows: None)
        for _ in range(20):
            sink = data_foundation.EventSink()
            errors: list = []
            start = threading.Barrier(5)

            def hammer() -> None:
                start.wait()
                try:
                    for i in range(200):
                        sink.submit({"id": str(i)})
                except Exception as e:  # noqa: BLE001 — the assertion below reports it
                    errors.append(e)

            threads = [threading.Thread(target=hammer) for _ in range(4)]
            for t in threads:
                t.start()
            start.wait()
            sink.shutdown(timeout=0.5)
            for t in threads:
                t.join(5)
            assert errors == []

    def test_shutdown_drains_a_short_queue(self, isolated_memory_db, monkeypatch):
        written: list = []
        monkeypatch.setattr(database, "insert_events", lambda rows: written.extend(rows))
        sink = data_foundation.EventSink()
        for i in range(3):
            sink.submit({"id": f"e{i}"})
        assert sink.shutdown(timeout=5) == 0
        assert [r["id"] for r in written] == ["e0", "e1", "e2"]

    def test_module_shutdown_keeps_a_closed_sink_until_reopened(self, isolated_memory_db):
        first = data_foundation.get_event_sink()
        assert data_foundation.shutdown_event_sink() == 0
        assert data_foundation.get_event_sink() is first and first.closed
        data_foundation.open_event_sink()
        reopened = data_foundation.get_event_sink()
        assert reopened is not first and not reopened.closed

    def test_append_after_shutdown_opens_no_writer(self, store_on, monkeypatch):
        """An event appended after the lifespan stops the sink never reaches disk."""
        written: list = []
        monkeypatch.setattr(database, "insert_events", lambda rows: written.extend(rows))
        data_foundation.shutdown_event_sink()
        get_event_log().append("other", None, None, {})
        sink = data_foundation.get_event_sink()
        assert sink.closed and sink.dropped == 1
        assert written == []
        data_foundation.open_event_sink()  # leave a usable sink for later tests

    def test_lifespan_starts_the_prune_task_and_stops_the_sink_before_the_lock(self):
        import inspect

        import cli_agent_orchestrator.api.main as main

        src = inspect.getsource(main.lifespan)
        assert "asyncio.create_task(data_foundation.event_store_prune_daemon())" in src
        assert "event_prune_task.cancel()" in src
        stop = src.index("data_foundation.shutdown_event_sink")
        assert stop < src.index("server_lock_handle.release()")
        assert stop > src.index("await registry.teardown()")


class TestMigrations:
    def test_existing_database_gains_both_tables_idempotently(self, tmp_path, monkeypatch):
        from cli_agent_orchestrator import constants

        db_file = tmp_path / "old.db"
        sqlite3.connect(db_file).close()
        monkeypatch.setattr(constants, "DATABASE_FILE", db_file)
        for _ in range(2):
            database._migrate_add_spawn_edges()
            database._migrate_add_events()
        conn = sqlite3.connect(db_file)
        try:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            indexes = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }
        finally:
            conn.close()
        assert {"spawn_edges", "events"} <= tables
        assert {
            "ux_spawn_edges_launch_id",
            "ix_spawn_edges_terminal_id",
            "ix_spawn_edges_parent_terminal_id",
            "ix_spawn_edges_run_id",
            "ix_spawn_edges_created_at",
            "ux_events_id",
            "ix_events_terminal_seq",
            "ix_events_created_at",
        } <= indexes

    def test_one_launch_one_edge_is_a_database_fact(self, isolated_memory_db):
        from sqlalchemy.exc import IntegrityError

        with database.SessionLocal() as db:
            for _ in range(2):
                db.add(
                    database.SpawnEdgeModel(
                        launch_id=1,
                        terminal_id="t",
                        primitive="unknown",
                        parent_source="root",
                        session_name="s",
                        trace_id="a",
                        span_id="b",
                    )
                )
            with pytest.raises(IntegrityError):
                db.commit()
