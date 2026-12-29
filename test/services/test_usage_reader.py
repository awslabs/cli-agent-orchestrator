"""Token usage read from Claude Code transcripts into ``agent_usage``.

The transcripts are made up here, in the line structure Claude Code 2.1.x writes.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import event

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import data_foundation
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.services.usage_reader.base import TokenCounts
from cli_agent_orchestrator.services.usage_reader.service import UsagePoller, usage_poll_daemon

SESSION = "11111111-2222-4333-8444-555555555555"
SECRET = "do-not-store-this"
START = datetime.now(timezone.utc) - timedelta(hours=2)


@pytest.fixture
def projects(tmp_path, monkeypatch, isolated_memory_db):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    folder = tmp_path / "claude" / "projects" / "-work-repo"
    folder.mkdir(parents=True)
    return folder


def _launch(terminal_id="aaaa0001", provider="claude_code", session=SESSION, at=START):
    record_id = database.create_launch_record(
        terminal_id=terminal_id,
        session_name="s",
        provider=provider,
        target_name="dev",
        target_kind="installed",
        launched_model=None,
        model_honored=None,
        provider_session_id=session,
    )
    _stamp(record_id, created_at=at)
    return record_id


def _stamp(record_id, **values):
    with database.SessionLocal() as db:
        db.query(database.LaunchRecordModel).filter_by(id=record_id).update(values)
        db.commit()


def _line(key="msg_1", tools=(), minutes=1.0, model="claude-test", usage=None, **tokens):
    counts = {
        "input_tokens": 10,
        "output_tokens": 20,
        "cache_read_input_tokens": 300,
        "cache_creation_input_tokens": 40,
        "output_tokens_details": {"thinking_tokens": 5},
        **tokens,
    }
    content = [{"type": "text", "text": SECRET}]
    content += [{"type": "tool_use", "id": t, "name": t, "input": {"x": SECRET}} for t in tools]
    entry = {
        "type": "assistant",
        "timestamp": (START + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z"),
        "requestId": f"req_{key}",
        "message": {"id": key, "model": model, "content": content, "usage": usage or counts},
    }
    return json.dumps(entry) + "\n"


def _append(path: Path, *lines: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.writelines(lines)


def _sum(rows, column):
    return sum(row[column] for row in rows)


class TestCounting:
    def test_exact_sums_and_no_content(self, projects, isolated_memory_db):
        launch = _launch()
        user = json.dumps({"type": "user", "message": {"content": SECRET}}) + "\n"
        _append(
            projects / f"{SESSION}.jsonl",
            user,
            _line("msg_1", tools=["Read"]),
            _line("msg_1", tools=["Bash", "Bash"]),
            user,
            _line("msg_1", tools=["Edit"]),
            _line("msg_2", output_tokens=7),
        )
        UsagePoller().run_once()
        rows = database.list_agent_usage(launch)
        assert [r["request_key"] for r in rows] == ["msg_1", "msg_2"]
        assert _sum(rows, "input_tokens") == 20
        assert _sum(rows, "output_tokens") == 27
        assert _sum(rows, "cache_read_input_tokens") == 600
        assert _sum(rows, "cache_creation_input_tokens") == 80
        assert _sum(rows, "reasoning_output_tokens") == 10
        assert rows[0]["tool_call_count"] == 4
        assert json.loads(rows[0]["tool_names_json"]) == ["Read", "Bash", "Bash", "Edit"]
        assert rows[1]["tool_call_count"] == 0
        assert (rows[0]["model"], rows[0]["cost_usd"]) == ("claude-test", None)
        assert SECRET not in json.dumps(rows, default=str)

    @pytest.mark.parametrize("restart", [False, True])
    def test_a_response_split_over_two_reads(self, projects, restart):
        launch = _launch()
        path = projects / f"{SESSION}.jsonl"
        poller = UsagePoller()
        _append(path, _line(tools=["Read"]))
        poller.run_once()
        _append(path, _line(tools=["Bash"]))
        for _ in range(2):
            poller = UsagePoller() if restart else poller
            poller.run_once()
        (row,) = database.list_agent_usage(launch)
        assert (row["output_tokens"], row["tool_call_count"]) == (20, 2)

    def test_a_reread_from_the_start_adds_nothing(self, projects, monkeypatch):
        launch = _launch()
        _append(projects / f"{SESSION}.jsonl", _line(tools=["Read"]), _line(tools=["Bash"]))
        UsagePoller().run_once()
        before = database.list_agent_usage(launch)
        monkeypatch.setattr(database, "get_usage_offsets", lambda launch_id: {})
        UsagePoller().run_once()
        assert database.list_agent_usage(launch) == before

    def test_a_failed_write_is_read_again(self, projects, monkeypatch):
        launch = _launch()
        _append(projects / f"{SESSION}.jsonl", _line())
        poller = UsagePoller()
        with monkeypatch.context() as patch:
            patch.setattr(database, "record_agent_usage", lambda *a: 1 / 0)
            poller.run_once()
        assert database.list_agent_usage(launch) == []
        poller.run_once()
        assert len(database.list_agent_usage(launch)) == 1

    def test_partial_and_malformed_lines(self, projects, caplog):
        launch = _launch()
        path = projects / f"{SESSION}.jsonl"
        last = _line("msg_9")
        _append(
            path,
            '{"type": "assistant", "usage" broken\n',
            _line("bad_1", input_tokens="10"),
            _line("bad_2", output_tokens=-1),
            _line("bad_3", output_tokens=2**70),
            _line("bad_4", usage=["x"]),
            '["usage"]\n',
            _line("msg_1"),
            last[:50],
        )
        poller = UsagePoller()
        poller.run_once()
        assert [r["request_key"] for r in database.list_agent_usage(launch)] == ["msg_1"]
        assert "Skipped 5 unreadable usage lines" in caplog.text
        _append(path, last[50:])
        poller.run_once()
        assert [r["request_key"] for r in database.list_agent_usage(launch)] == ["msg_1", "msg_9"]

    @pytest.mark.parametrize("two_reads", [False, True])
    def test_growing_counts_keep_the_largest_value(self, projects, two_reads):
        launch = _launch()
        path = projects / f"{SESSION}.jsonl"
        poller = UsagePoller()
        _append(path, _line(usage={"input_tokens": 1, "output_tokens": 5}))
        if two_reads:
            poller.run_once()
        _append(path, _line(input_tokens=3, output_tokens=900))
        _append(path, _line(usage={"input_tokens": 1, "output_tokens": 5}))
        poller.run_once()
        (row,) = database.list_agent_usage(launch)
        assert (row["input_tokens"], row["output_tokens"]) == (3, 900)
        assert (row["cache_read_input_tokens"], row["cache_creation_input_tokens"]) == (300, 40)
        assert row["reasoning_output_tokens"] == 5

    def test_missing_optional_counts_are_null_and_synthetic_is_skipped(self, projects):
        launch = _launch()
        _append(
            projects / f"{SESSION}.jsonl",
            _line("msg_0", model="<synthetic>"),
            _line("msg_1", usage={"input_tokens": 1, "output_tokens": 2}),
        )
        UsagePoller().run_once()
        (row,) = database.list_agent_usage(launch)
        assert row["request_key"] == "msg_1"
        assert row["cache_read_input_tokens"] is None
        assert row["reasoning_output_tokens"] is None

    @pytest.mark.parametrize("bad", [-1, True, 1.0, "1", 2**60])
    def test_token_counts_cannot_hold_an_invalid_count(self, bad):
        for name in ("input_tokens", "reasoning_output_tokens"):
            with pytest.raises(ValueError):
                TokenCounts(**{"input_tokens": 1, "output_tokens": 1, name: bad})
        with pytest.raises(ValueError):
            TokenCounts(input_tokens=1, output_tokens=None)

    def test_the_token_fields_are_columns(self):
        names = set(TokenCounts.__dataclass_fields__)
        assert names <= set(database.AgentUsageModel.__table__.columns.keys())


class TestWhichLaunch:
    def test_a_resumed_launch_counts_only_its_own_lines(self, projects):
        first = _launch("aaaa0001")
        _stamp(first, ended_at=START + timedelta(minutes=10))
        second = _launch("aaaa0002", at=START + timedelta(minutes=20))
        _append(
            projects / f"{SESSION}.jsonl",
            _line("msg_1", minutes=5),
            _line("msg_2", minutes=25),
        )
        UsagePoller().run_once()
        assert [r["request_key"] for r in database.list_agent_usage(first)] == ["msg_1"]
        assert [r["request_key"] for r in database.list_agent_usage(second)] == ["msg_2"]

    def test_an_unclosed_launch_stops_where_the_next_one_starts(self, projects):
        first = _launch("aaaa0001")
        second = _launch("aaaa0002", at=START + timedelta(minutes=20))
        _append(projects / f"{SESSION}.jsonl", _line("msg_2", minutes=25))
        UsagePoller().run_once()
        assert database.list_agent_usage(first) == []
        assert len(database.list_agent_usage(second)) == 1

    def test_a_live_launch_counts_again_after_a_later_one_ends(self, projects):
        first = _launch("aaaa0001")
        second = _launch("aaaa0002", at=START + timedelta(minutes=10))
        _stamp(second, ended_at=START + timedelta(minutes=20))
        _append(
            projects / f"{SESSION}.jsonl",
            _line("msg_1", minutes=5),
            _line("msg_2", minutes=15),
            _line("msg_3", minutes=25),
        )
        UsagePoller().run_once()
        assert [r["request_key"] for r in database.list_agent_usage(first)] == ["msg_1", "msg_3"]
        assert [r["request_key"] for r in database.list_agent_usage(second)] == ["msg_2"]

    def test_a_session_resumed_during_a_pass_counts_once(self, projects, monkeypatch):
        from cli_agent_orchestrator.services.usage_reader import claude_code

        def minutes_from_start(at):
            return (at - START).total_seconds() / 60

        first = _launch("aaaa0001")
        path = projects / f"{SESSION}.jsonl"
        _append(path, _line("msg_1", minutes=5))
        real = claude_code.index_transcripts
        resumed = []

        def index():
            # Runs after the pass has listed the launches.
            if not resumed:
                database.finalize_launch_records(["aaaa0001"], "deleted")
                now = datetime.now(timezone.utc)
                resumed.append(_launch("aaaa0002", at=now))
                _append(path, _line("msg_2", minutes=minutes_from_start(now)))
            return real()

        monkeypatch.setattr(claude_code, "index_transcripts", index)
        poller = UsagePoller()
        for _ in range(2):
            poller.run_once()
        assert [r["request_key"] for r in database.list_agent_usage(first)] == ["msg_1"]
        assert [r["request_key"] for r in database.list_agent_usage(resumed[0])] == ["msg_2"]

    def test_subagents_count_and_a_copied_request_counts_once(self, projects):
        launch = _launch()
        folder = projects / SESSION / "subagents"
        _append(projects / f"{SESSION}.jsonl", _line("msg_1", tools=["Task"]))
        _append(folder / "agent-a.jsonl", _line("msg_1", tools=["Task"]), _line("msg_2"))
        _append(folder / "nested" / "agent-b.jsonl", _line("msg_3"))
        for _ in range(2):
            UsagePoller().run_once()
        rows = database.list_agent_usage(launch)
        assert sorted(r["request_key"] for r in rows) == ["msg_1", "msg_2", "msg_3"]
        assert _sum(rows, "tool_call_count") == 1

    def test_lines_written_just_before_teardown_are_read_after_it(self, projects):
        launch = _launch()
        path = projects / f"{SESSION}.jsonl"
        poller = UsagePoller()
        _append(path, _line("msg_1"))
        poller.run_once()
        _append(path, _line("msg_2"))
        database.finalize_launch_records(["aaaa0001"], "deleted")
        poller.run_once()
        assert len(database.list_agent_usage(launch)) == 2

    @pytest.mark.parametrize("known_last_pass", [False, True])
    def test_a_launch_that_ended_during_a_long_pause_is_read(self, projects, known_last_pass):
        now = datetime.now(timezone.utc)
        launch = _launch(at=START - timedelta(days=2))
        _stamp(launch, ended_at=now - timedelta(days=2) + timedelta(minutes=1))
        _append(projects / f"{SESSION}.jsonl", _line(minutes=-2 * 24 * 60 + 1))
        poller = UsagePoller()
        if known_last_pass:
            poller._last_pass = now - timedelta(days=2)
        poller.run_once()
        assert len(database.list_agent_usage(launch)) == 1

    def test_the_main_transcript_replaces_a_subagent_copy(self, projects):
        launch = _launch()
        main = projects / f"{SESSION}.jsonl"
        copy = projects / SESSION / "subagents" / "agent-a.jsonl"
        _append(main, "{}\n")
        _append(copy, _line("msg_0"), _line("msg_1", tools=["Read"]))
        poller = UsagePoller()
        poller.run_once()
        _append(main, _line("msg_1", tools=["Read"]), _line("msg_1", tools=["Bash"]))
        poller.run_once()
        _append(main, _line("msg_1", tools=["Edit"]))
        for reader in (poller, UsagePoller()):
            reader.run_once()
            rows = {r["request_key"]: r for r in database.list_agent_usage(launch)}
            assert set(rows) == {"msg_0", "msg_1"}
            assert json.loads(rows["msg_1"]["tool_names_json"]) == ["Read", "Bash", "Edit"]
            assert rows["msg_1"]["source_path"] == str(main)

    def test_other_providers_and_unknown_sessions_get_no_rows(self, projects):
        _launch("aaaa0001", provider="codex")
        _launch("aaaa0002", session=None)
        _launch("aaaa0003", session="../*")
        _append(projects / f"{SESSION}.jsonl", _line())
        UsagePoller().run_once()
        assert database.list_agent_usage() == []

    def test_one_unreadable_transcript_does_not_stop_the_others(self, projects, monkeypatch):
        from cli_agent_orchestrator.services.usage_reader import claude_code

        _launch("aaaa0001", session="bad")
        good = _launch("aaaa0002")
        _append(projects / "bad.jsonl", _line())
        _append(projects / f"{SESSION}.jsonl", _line())
        real = claude_code.read

        def read(path, *args):
            if path.stem == "bad":
                raise PermissionError(path)
            return real(path, *args)

        monkeypatch.setattr(claude_code, "read", read)
        UsagePoller().run_once()
        assert [r["launch_id"] for r in database.list_agent_usage()] == [good]

    def test_an_unreadable_file_is_retried_alone_and_logged_once(
        self, projects, monkeypatch, caplog
    ):
        from cli_agent_orchestrator.services.usage_reader import claude_code

        now = datetime.now(timezone.utc)
        ended = _launch("aaaa0001")
        _stamp(ended, ended_at=now - timedelta(minutes=30))
        folder = projects / SESSION / "subagents"
        _append(projects / f"{SESSION}.jsonl", _line("msg_1"))
        _append(folder / "agent-a.jsonl", _line("msg_2"))
        _append(folder / "agent-b.jsonl", _line("msg_3"))
        other = _launch("aaaa0002", session="other")
        _stamp(other, ended_at=now - timedelta(minutes=30))
        _append(projects / "other.jsonl", _line("msg_4"))
        real_read, real_files = claude_code.read, claude_code.session_files
        blocked, looked_at = [True], []

        def read(path, *args):
            if blocked and path.stem == "agent-a":
                raise PermissionError(path)
            return real_read(path, *args)

        def session_files(transcript):
            looked_at.append(transcript.stem)
            return real_files(transcript)

        monkeypatch.setattr(claude_code, "read", read)
        monkeypatch.setattr(claude_code, "session_files", session_files)
        poller = UsagePoller()
        for _ in range(2):
            poller.run_once()
        keys = [r["request_key"] for r in database.list_agent_usage(ended)]
        assert keys == ["msg_1", "msg_3"]
        assert looked_at == [SESSION, "other", SESSION]
        assert caplog.text.count("Usage read failed") == 1

        blocked.clear()
        for _ in range(2):
            poller.run_once()
        assert len(database.list_agent_usage(ended)) == 3
        assert looked_at == [SESSION, "other", SESSION, SESSION]

    def test_cancelling_the_daemon_stops_the_pass_and_waits_for_it(self, projects, monkeypatch):
        from cli_agent_orchestrator.services.usage_reader import claude_code

        _launch()
        _append(projects / f"{SESSION}.jsonl", _line("msg_1"))
        _append(projects / SESSION / "subagents" / "agent-a.jsonl", _line("msg_2"))
        reading, release = threading.Event(), threading.Event()
        real = claude_code.read

        def read(*args):
            reading.set()
            assert release.wait(10)
            return real(*args)

        monkeypatch.setattr(claude_code, "read", read)

        async def scenario():
            task = asyncio.create_task(usage_poll_daemon())
            assert await asyncio.to_thread(reading.wait, 10)
            task.cancel()
            await asyncio.sleep(0.05)
            waited = not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            return waited, [r["request_key"] for r in database.list_agent_usage()]

        assert asyncio.run(scenario()) == (True, ["msg_1"])


class TestSettingsAndStore:
    def test_settings_default_and_validate(self, monkeypatch):
        assert data_foundation.usage_retention_days() == 90
        assert data_foundation.usage_poll_seconds() == 30
        ConfigService.set("data_foundation.usage.poll_seconds", 0)
        ConfigService.set("data_foundation.usage.retention_days", 7)
        usage = ConfigService.get_config().data_foundation.usage
        assert (usage.poll_seconds, usage.retention_days) == (0, 7)
        for key in ("poll_seconds", "retention_days"):
            for bad in (-1, True, "5"):
                with pytest.raises(ValueError):
                    ConfigService.set(f"data_foundation.usage.{key}", bad)
        monkeypatch.setenv("CAO_USAGE_POLL_SECONDS", "-5")
        assert data_foundation.usage_poll_seconds() == 30

    def test_an_invalid_setting_is_logged_once_until_it_changes(self, monkeypatch, caplog):
        def read(value):
            monkeypatch.setenv("CAO_USAGE_POLL_SECONDS", value)
            for _ in range(3):
                data_foundation.usage_poll_seconds()
            return caplog.text.count("Ignoring invalid data_foundation.usage.poll_seconds")

        monkeypatch.setattr(data_foundation, "_logged_invalid", {})
        assert [read(value) for value in ("-5", "-6", "10", "-6")] == [1, 2, 2, 3]

    def test_retention_counts_from_the_end_of_the_launch(self, projects, monkeypatch):
        now = datetime.now(timezone.utc)
        begun = now - timedelta(days=200)
        sessions = {"old": now - timedelta(days=91), "new": now - timedelta(minutes=5)}
        sessions["live"] = None
        ids = {}
        for n, (session, ended) in enumerate(sessions.items()):
            ids[session] = _launch(f"aaaa000{n}", session=session, at=begun)
            _stamp(ids[session], ended_at=ended)
            minutes = (begun - START).total_seconds() / 60 + 1
            _append(projects / f"{session}.jsonl", _line(minutes=minutes))
        monkeypatch.setenv("CAO_USAGE_RETENTION_DAYS", "0")
        UsagePoller().run_once()
        with database.SessionLocal() as db:
            db.query(database.AgentUsageModel).update({"created_at": begun})
            db.commit()
        assert data_foundation.prune_expired_usage() == 0
        monkeypatch.delenv("CAO_USAGE_RETENTION_DAYS")
        assert data_foundation.prune_expired_usage() == 1
        # The transcript is still there, but a new server must not bring the rows back.
        UsagePoller().run_once()
        kept = [r["launch_id"] for r in database.list_agent_usage()]
        assert kept == [ids["new"], ids["live"]]

    def test_the_session_index_exists_and_is_used(self, tmp_path, monkeypatch, isolated_memory_db):
        path = tmp_path / "old.db"
        columns = "provider TEXT, provider_session_id TEXT, created_at TEXT"
        conn = sqlite3.connect(path)
        conn.execute(f"CREATE TABLE launch_records (id INTEGER PRIMARY KEY, {columns})")
        conn.commit()
        conn.close()
        monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
        for _ in range(2):
            database._migrate_launch_records_session_index()
        conn = sqlite3.connect(path)
        old = [r[1] for r in conn.execute("PRAGMA index_list(launch_records)")]
        conn.close()
        assert old == ["ix_launch_records_provider_session"]

        statements = []

        def capture(conn, cursor, statement, parameters, context, many):
            statements.append((statement, parameters))

        event.listen(isolated_memory_db, "before_cursor_execute", capture)
        database.list_usage_launches("claude_code", START)
        event.remove(isolated_memory_db, "before_cursor_execute", capture)
        ((statement, parameters),) = statements
        with isolated_memory_db.connect() as db:
            plan = db.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters).fetchall()
        assert any(
            "ix_launch_records_provider_session (provider=? AND provider_session_id=?" in str(row)
            for row in plan
        ), plan

    def test_migration_matches_the_model_and_runs_twice(self, tmp_path, monkeypatch):
        path = tmp_path / "old.db"
        monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
        for _ in range(2):
            database._migrate_add_agent_usage()
        table = database.AgentUsageModel.__table__
        conn = sqlite3.connect(path)
        try:
            columns = {
                r[1]: bool(r[3] or r[5]) for r in conn.execute("PRAGMA table_info(agent_usage)")
            }
            indexes = {r[1]: bool(r[2]) for r in conn.execute("PRAGMA index_list(agent_usage)")}
        finally:
            conn.close()
        assert columns == {c.name: not c.nullable for c in table.columns}
        assert indexes == {i.name: bool(i.unique) for i in table.indexes}
