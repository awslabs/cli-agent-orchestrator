"""Read real SQLite rows and check the metadata in the actual output file."""

import asyncio
import json
import os
import shutil
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.telemetry import history, intake, receiver

TERMINAL = f"{1:08x}"
CALLER = f"{2:08x}"
RESTORED_TERMINAL = f"{3:08x}"
SECRET = "DO NOT EXPORT /example/private-path private-key private message"


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "source.db"
    folder = tmp_path / "telemetry"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE launch_records (
              id INTEGER PRIMARY KEY, terminal_id, provider, caller_id, created_at, ended_at,
              end_reason, outcome, outcome_recorded_at, outcome_reporter_id, session_name
            );
            CREATE TABLE launch_status_events (id INTEGER PRIMARY KEY, terminal_id, status, created_at);
            """)
        event_store.migrate(conn)
    return path, folder, datetime.now(timezone.utc) - timedelta(minutes=2)


def write(path, sql, values=()):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(sql, values)


def at(base, seconds=0):
    return (base + timedelta(seconds=seconds)).isoformat()


def launch(path, base, terminal=TERMINAL, caller=CALLER):
    write(
        path,
        """INSERT INTO launch_records
        (terminal_id, provider, caller_id, created_at, session_name)
        VALUES (?, 'kiro_cli', ?, ?, ?)""",
        (terminal, caller, at(base), SECRET),
    )


def journal(path, base, kind, payload, *, subject_type=None, subject_id=None, seconds=0):
    key = str(uuid.uuid4())
    write(
        path,
        """INSERT INTO cao_events
          (id, ts, kind, kind_version, subject_type, subject_id, actor_id, payload)
          VALUES (?, ?, ?, 1, ?, ?, ?, ?)""",
        (key, at(base, seconds), kind, subject_type, subject_id, SECRET, json.dumps(payload)),
    )
    return key


def records(folder):
    files = [*sorted(folder.glob("history-*.jsonl")), folder / history.OUTPUT]
    result = []
    for file in files:
        for line in file.read_text().splitlines():
            envelope = json.loads(line)
            assert list(envelope) == ["resourceLogs"]
            (resource,) = envelope["resourceLogs"]
            (scope,) = resource["scopeLogs"]
            assert scope["scope"]["name"] == "cao.history"
            (record,) = scope["logRecords"]
            assert isinstance(record["timeUnixNano"], str)
            fields = resource["resource"]["attributes"] + record["attributes"]
            attributes = {field["key"]: next(iter(field["value"].values())) for field in fields}
            assert record["body"] == {"stringValue": attributes["event.name"]}
            result.append(attributes)
    return result


def by_name(folder, kind):
    return [row for row in records(folder) if row["event.name"] == "cao." + kind]


def test_silent_cli_history_is_private_and_backfilled(store):
    path, folder, base = store
    launch(path, base)
    write(
        path,
        "INSERT INTO launch_status_events VALUES (1,?,?,?)",
        (TERMINAL, "processing", at(base, 1)),
    )
    queued_id = journal(
        path,
        base,
        "message.queued",
        {"inbox_id": 1, "sender_id": CALLER, "receiver_id": TERMINAL, "message": SECRET},
        subject_type="message",
        subject_id="1",
    )
    journal(path, base, "unknown.extra", {"message": SECRET})
    before = path.read_bytes()
    history.project(path, folder)
    assert path.read_bytes() == before
    assert SECRET not in (folder / history.OUTPUT).read_text()
    coverage, *rows = records(folder)
    assert coverage["cao.history.window"] == "retained"
    assert coverage["cao.history.tail"] == "unknown"
    assert all(row["cao.history.backfill"] and row["cao.history"] for row in rows)
    assert all("cao.launch.id" not in row for row in rows)
    (launch_row,) = by_name(folder, "launch.recorded")
    assert launch_row["cao.caller.id"] == CALLER
    assert launch_row["cao.provider"] == "kiro_cli"
    (status,) = by_name(folder, "status.observed")
    assert status["cao.status"] == "processing" and status["cao.terminal.id"] == TERMINAL
    (queued,) = by_name(folder, "message.queued")
    assert queued["cao.record.id"] == queued_id
    assert queued["cao.sender.id"] == CALLER and queued["cao.terminal.id"] == TERMINAL
    assert (folder / history.OUTPUT).stat().st_mode & 0o777 == 0o600
    assert (folder / "history-state.json").stat().st_mode & 0o777 == 0o600
    old = (folder / history.OUTPUT).read_bytes()
    history.project(path, folder)
    assert (folder / history.OUTPUT).read_bytes() == old


def test_optional_launch_uid_and_late_phases(store):
    path, folder, base = store
    write(path, "ALTER TABLE launch_records ADD COLUMN launch_uid")
    write(path, "ALTER TABLE launch_records ADD COLUMN start_confirmed_at")
    launch(path, base, CALLER, None)
    launch(path, base)
    uid = str(uuid.uuid4())
    write(path, "UPDATE launch_records SET launch_uid=? WHERE terminal_id=?", (uid, TERMINAL))
    history.project(path, folder)
    legacy, new = by_name(folder, "launch.recorded")
    assert new["cao.launch.id"] == uid and "cao.launch.legacy_id" not in new
    assert "cao.launch.id" not in legacy and legacy["cao.launch.legacy_id"]
    assert not by_name(folder, "launch.started")
    write(
        path,
        """UPDATE launch_records SET start_confirmed_at=?, ended_at=?, end_reason='deleted',
        outcome='failure', outcome_recorded_at=?, outcome_reporter_id=? WHERE terminal_id=?""",
        (at(base, 1), at(base, 5), at(base, 6), CALLER, TERMINAL),
    )
    history.project(path, folder)
    assert by_name(folder, "launch.started")[0]["cao.launch.id"] == uid
    assert by_name(folder, "launch.ended")[0]["cao.launch.end_reason"] == "deleted"
    assert by_name(folder, "launch.reported")[0]["cao.reporter.id"] == CALLER
    write(
        path,
        "UPDATE launch_records SET outcome='success',outcome_recorded_at=? WHERE terminal_id=?",
        (at(base, 7), TERMINAL),
    )
    history.project(path, folder)
    history.project(path, folder)
    old, new = by_name(folder, "launch.reported")
    assert (old["cao.launch.outcome"], new["cao.launch.outcome"]) == ("failure", "success")
    assert old["cao.record.id"] != new["cao.record.id"]


def test_retention_disabled_and_new_dispatch_are_visible(store, monkeypatch):
    path, folder, base = store
    enabled = True

    def settings():
        return {"retention_days": 30, "enabled": enabled}

    monkeypatch.setattr(history.settings_service, "get_event_settings", settings)
    journal(path, base, "store.gap", {"dropped": 2})
    history.project(path, folder)
    journal(path, base, "store.gap", {"dropped": 4})
    write(path, "DELETE FROM cao_events")
    journal(path, base, "store.pruned", {"deleted": 2, "first_seq": 1, "last_seq": 2})
    enabled = False
    history.project(path, folder)
    assert by_name(folder, "store.gap")[0]["cao.history.dropped"] == "2"
    pruned = by_name(folder, "store.pruned")[0]
    assert pruned["cao.history.last_seq"] == "2"
    assert pruned["cao.history.backfill"] is False
    gaps = {row["cao.history.reason"] for row in by_name(folder, "history.gap")}
    assert gaps == {"journal_disabled", "journal_before_retained_window"}


def test_append_and_checkpoint_failures_resume_with_stable_ids(store, monkeypatch):
    path, folder, base = store
    launch(path, base)
    commit = intake.write_json
    append = receiver.Output.append

    def bad_append(self, line):
        raise OSError("filesystem unavailable")

    monkeypatch.setattr(receiver.Output, "append", bad_append)
    with pytest.raises(OSError):
        history.project(path, folder)

    calls = 0

    def fail_checkpoint(path, data):
        nonlocal calls
        calls += 1
        if data["positions"]:
            raise OSError("checkpoint failed")
        commit(path, data)

    monkeypatch.setattr(receiver.Output, "append", append)
    monkeypatch.setattr(intake, "write_json", fail_checkpoint)
    with pytest.raises(OSError):
        history.project(path, folder)
    checkpoint = json.loads((folder / "history-state.json").read_bytes())
    assert checkpoint["positions"] == {}
    assert calls >= 1
    old_id = by_name(folder, "launch.recorded")[0]["cao.record.id"]
    monkeypatch.setattr(intake, "write_json", commit)
    history.project(path, folder)
    assert [r["cao.record.id"] for r in by_name(folder, "launch.recorded")] == [old_id, old_id]


def test_slow_output_and_checkpoint_hold_no_sqlite_reader_lock(store, monkeypatch):
    path, folder, base = store
    launch(path, base)
    output = receiver.Output.append
    checkpoint = intake.write_json
    writes = []

    def writable(destination):
        with closing(sqlite3.connect(path, timeout=0)) as conn, conn:
            conn.execute("UPDATE launch_records SET session_name=?", (f"{SECRET} {len(writes)}",))
        writes.append(destination)

    def checked_append(self, line):
        writable("output")
        output(self, line)

    def checked_checkpoint(state_path, data):
        writable("checkpoint")
        checkpoint(state_path, data)

    monkeypatch.setattr(receiver.Output, "append", checked_append)
    monkeypatch.setattr(intake, "write_json", checked_checkpoint)
    history.project(path, folder)
    assert writes == ["checkpoint", "output", "output", "checkpoint"]


def test_rotation_does_not_touch_native_output(store, monkeypatch):
    path, folder, base = store
    folder.mkdir(mode=0o700)
    native = folder / intake.OUTPUT
    native.write_text("native sentinel\n")
    monkeypatch.setattr(receiver, "MAX_FILE", 1)
    monkeypatch.setattr(receiver, "MAX_FILES", 3)
    for i in range(4):
        launch(path, base + timedelta(seconds=i))
    history.project(path, folder)
    assert native.read_text() == "native sentinel\n"
    assert len(records(folder)) == 3
    assert len(list(folder.glob("history-*.jsonl"))) == 2


@pytest.mark.asyncio
async def test_history_disabled_does_no_io(monkeypatch):
    checked = asyncio.Event()
    loop = asyncio.get_running_loop()

    def disabled(**kwargs):
        loop.call_soon_threadsafe(checked.set)
        return False

    monkeypatch.setattr(intake, "enabled", disabled)
    reader = MagicMock()
    monkeypatch.setattr(history, "project", reader)
    task = asyncio.create_task(history.daemon())
    try:
        await asyncio.wait_for(checked.wait(), 5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    reader.assert_not_called()


@pytest.mark.parametrize(
    ("replacement", "rollback"),
    [("overwrite", True), ("device", False), ("rename", False), ("rename", True)],
)
def test_database_continuity_uses_rows(store, monkeypatch, replacement, rollback):
    path, folder, base = store
    launch(path, base)
    journal(path, base, "store.gap", {"dropped": 1})
    snapshot = path.with_suffix(".snapshot")
    if rollback:
        shutil.copyfile(path, snapshot)
    launch(path, base + timedelta(seconds=1), CALLER)
    journal(path, base, "store.gap", {"dropped": 2})
    history.project(path, folder)
    before = (folder / history.OUTPUT).read_bytes()
    old_ids = {row["cao.launch.legacy_id"] for row in by_name(folder, "launch.recorded")}
    if not rollback:
        shutil.copyfile(path, snapshot)
    original = path.stat()
    if replacement == "overwrite":
        shutil.copyfile(snapshot, path)
        assert os.path.samestat(original, path.stat())
    elif replacement == "rename":
        path.rename(path.with_suffix(".previous"))
        shutil.copyfile(snapshot, path)
        assert not os.path.samestat(original, path.stat())
    else:
        stat = Path.stat

        def rebooted_stat(self, **kwargs):
            result = stat(self, **kwargs)
            if self == path:
                shifted = list(result)
                shifted[2] += 1  # st_dev, as remapped by a reboot
                return os.stat_result(shifted)
            return result

        monkeypatch.setattr(Path, "stat", rebooted_stat)
    history.project(path, folder)
    if not rollback:
        assert (folder / history.OUTPUT).read_bytes() == before
        return
    launch(path, base + timedelta(seconds=3), RESTORED_TERMINAL)
    journal(path, base, "store.gap", {"dropped": 3})
    history.project(path, folder)
    history.project(path, folder)
    (gap,) = by_name(folder, "history.gap")
    assert gap["cao.history.reason"] == "database_replaced"
    (new,) = [
        row
        for row in by_name(folder, "launch.recorded")
        if row["cao.terminal.id"] == RESTORED_TERMINAL
    ]
    assert new["cao.launch.legacy_id"] not in old_ids
    assert [row["cao.history.dropped"] for row in by_name(folder, "store.gap")][-1] == "3"


@pytest.mark.parametrize("source", ["launch", "journal", "status"])
def test_same_high_water_with_a_different_anchor_is_replacement(store, source):
    path, folder, base = store
    launch(path, base)
    journal(path, base, "store.gap", {"dropped": 1})
    write(path, "INSERT INTO launch_status_events VALUES (1,?,?,?)", (TERMINAL, "idle", at(base)))
    history.project(path, folder)
    if source == "launch":
        write(path, "UPDATE launch_records SET created_at=?", (at(base, 1),))
    elif source == "journal":
        write(path, "UPDATE cao_events SET payload=?", ('{"dropped":2}',))
    else:
        write(path, "UPDATE launch_status_events SET status='processing' WHERE id=1")
    history.project(path, folder)
    (gap,) = by_name(folder, "history.gap")
    assert gap["cao.history.reason"] == "database_replaced"


def test_replace_after_an_append_before_checkpoint_cannot_reuse_id(store, monkeypatch):
    path, folder, base = store
    launch(path, base)
    snapshot = path.with_suffix(".snapshot")
    shutil.copyfile(path, snapshot)
    history.project(path, folder)
    launch(path, base + timedelta(seconds=1), CALLER)
    save = intake.write_json

    def fail_final(destination, state):
        if state["positions"].get("launch") == 2:
            raise OSError("checkpoint interrupted")
        save(destination, state)

    with monkeypatch.context() as changes:
        changes.setattr(intake, "write_json", fail_final)
        with pytest.raises(OSError, match="checkpoint interrupted"):
            history.project(path, folder)

    _, interrupted = by_name(folder, "launch.recorded")
    shutil.copyfile(snapshot, path)
    launch(path, base + timedelta(seconds=2), RESTORED_TERMINAL)
    history.project(path, folder)
    new = by_name(folder, "launch.recorded")[-1]
    assert new["cao.terminal.id"] == RESTORED_TERMINAL
    assert new["cao.launch.legacy_id"] != interrupted["cao.launch.legacy_id"]
    assert new["cao.record.id"] != interrupted["cao.record.id"]
    assert [row["cao.history.reason"] for row in by_name(folder, "history.gap")] == [
        "database_replaced"
    ]


def test_ends_above_old_phase_limit_are_written(store, monkeypatch):
    path, folder, base = store
    total = 8193
    monkeypatch.setattr(receiver, "_sync", lambda _fd: None)
    monkeypatch.setattr(history, "PAGE", total)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO launch_records VALUES (NULL,?, 'kiro_cli',NULL,?,?,'deleted',NULL,NULL,NULL,NULL)",
            [(TERMINAL, at(base), at(base, 1))] * total,
        )
    history.project(path, folder)
    before = (folder / history.OUTPUT).read_bytes()
    history.project(path, folder)
    assert (folder / history.OUTPUT).read_bytes() == before
    assert len(by_name(folder, "launch.ended")) == total


def test_status_backfill_starts_in_age_window_and_catches_up(store, monkeypatch):
    path, folder, base = store
    monkeypatch.setattr(history, "PAGE", 2)
    old = at(base - timedelta(days=1000))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO launch_status_events VALUES (NULL,?,?,?)",
            [(TERMINAL, "idle", old)] * 30 + [(TERMINAL, "processing", at(base))] * 5,
        )
    history.project(path, folder)
    rows = by_name(folder, "status.observed")
    assert [row["cao.history.sequence"] for row in rows] == ["31", "32", "33", "34", "35"]
    assert all(row["cao.history.backfill"] for row in rows)


@pytest.mark.asyncio
async def test_resume_marks_rows_written_while_off_as_backfill(store, monkeypatch):
    path, folder, base = store
    launch(path, base)
    monkeypatch.setattr(history, "DATABASE_FILE", path)
    monkeypatch.setattr(intake, "TELEMETRY_DIR", folder)
    settings = iter((True, False, True, True))

    def enabled(**kwargs):
        try:
            return next(settings)
        except StopIteration:
            raise asyncio.CancelledError from None

    polls = iter(range(4))

    async def tick(_delay):
        poll = next(polls)
        if poll in (1, 2):
            launch(path, datetime.now(timezone.utc), f"aaaa000{poll + 4}")
            journal(path, base, "store.gap", {"dropped": poll})
        await real_sleep(0)

    real_sleep = asyncio.sleep
    monkeypatch.setattr(intake, "enabled", enabled)
    monkeypatch.setattr(history.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        await history.daemon()
    first, resumed, live = by_name(folder, "launch.recorded")
    assert first["cao.history.backfill"] and resumed["cao.history.backfill"]
    assert not live["cao.history.backfill"]
    assert [row["cao.history.backfill"] for row in by_name(folder, "store.gap")] == [True, False]


@pytest.mark.asyncio
async def test_bad_settings_warning_is_limited_and_off_does_no_io(tmp_path, monkeypatch, caplog):
    settings = tmp_path / "settings.json"
    settings.write_text("{broken")
    monkeypatch.setattr(history.settings_service, "SETTINGS_FILE", settings)
    project = MagicMock()
    monkeypatch.setattr(history, "project", project)
    now = 0
    monkeypatch.setattr(history, "time", SimpleNamespace(monotonic=lambda: now))
    real_sleep = asyncio.sleep

    async def tick(delay):
        nonlocal now
        now += delay
        if now >= 125:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(history.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        await history.daemon()
    warnings = [entry for entry in caplog.records if entry.levelname == "WARNING"]
    assert 1 <= len(warnings) <= 3
    project.assert_not_called()


def test_sweep_reaches_a_late_end_beyond_first_page(store, monkeypatch):
    path, folder, base = store
    monkeypatch.setattr(history, "PAGE", 2)
    for i in range(6):
        launch(path, base + timedelta(seconds=i))
    sweep = history.PhaseSweep()
    history.project(path, folder, sweep=sweep)
    write(
        path, "UPDATE launch_records SET ended_at=?,end_reason='deleted' WHERE id=6", (at(base, 8),)
    )
    for _ in range(4):
        history.project(path, folder, sweep=sweep)
    (end,) = by_name(folder, "launch.ended")
    assert (
        end["cao.launch.legacy_id"]
        == by_name(folder, "launch.recorded")[-1]["cao.launch.legacy_id"]
    )


@pytest.mark.parametrize("unsafe", ["permissions", "symlink"])
def test_existing_telemetry_folder_must_be_private(store, unsafe):
    path, folder, _ = store
    target = folder
    if unsafe == "symlink":
        target = folder.with_name("elsewhere")
    target.mkdir(mode=0o700)
    if unsafe == "symlink":
        folder.symlink_to(target, target_is_directory=True)
    else:
        target.chmod(0o755)
    with pytest.raises(OSError):
        history.project(path, folder)
    assert list(target.iterdir()) == []


@pytest.mark.asyncio
async def test_daemon_recovers_from_writer_error(monkeypatch):
    project = MagicMock(side_effect=[OSError("disk full"), None])
    monkeypatch.setattr(intake, "enabled", lambda **kwargs: True)
    monkeypatch.setattr(history, "project", project)
    real_sleep = asyncio.sleep

    async def tick(_delay):
        if project.call_count == 2:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(history.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        await history.daemon()
    assert project.call_count == 2


def test_projection_checks_all_read_text_fields(store):
    path, folder, base = store
    launch(path, base, CALLER)
    launch(path, base)
    write(path, "ALTER TABLE launch_records ADD COLUMN launch_uid")
    write(path, "ALTER TABLE launch_records ADD COLUMN start_confirmed_at")
    write(
        path,
        """UPDATE launch_records SET provider=?,caller_id=?,launch_uid=?,start_confirmed_at=?,
        end_reason=?,outcome=?,outcome_reporter_id=? WHERE id=2""",
        (SECRET,) * 7,
    )
    write(
        path,
        "UPDATE launch_records SET ended_at=?,outcome_recorded_at=? WHERE id=2",
        (at(base, 1), at(base, 2)),
    )
    write(
        path,
        "UPDATE launch_records SET terminal_id=?,created_at=?,ended_at=?,outcome_recorded_at=? WHERE id=1",
        (SECRET,) * 4,
    )
    for terminal, stamp in ((TERMINAL, at(base, 1)), (SECRET, SECRET)):
        write(
            path, "INSERT INTO launch_status_events VALUES (NULL,?,?,?)", (terminal, SECRET, stamp)
        )
    journal(
        path,
        base,
        "terminal.created",
        {"provider": SECRET, "caller_id": SECRET},
        subject_type=SECRET,
        subject_id=TERMINAL,
    )
    journal(path, base, SECRET, {}, subject_type=SECRET, subject_id=SECRET)
    journal(
        path,
        base,
        "assignment.closed",
        {key: SECRET for key in ("worker_id", "caller_id", "source", "state")},
        subject_type=SECRET,
        subject_id="1",
    )
    journal(
        path,
        base,
        "message.failed",
        {
            key: SECRET
            for key in ("inbox_id", "attempts", "final", "error_kind", "receiver_id", "sender_id")
        },
        subject_type=SECRET,
        subject_id=SECRET,
    )
    write(
        path, "UPDATE cao_events SET id=?,ts=?,kind_version=?,payload=? WHERE seq=2", (SECRET,) * 4
    )
    history.project(path, folder)
    (row,) = by_name(folder, "launch.recorded")
    assert row["cao.provider"] == "unknown"
    assert "cao.caller.id" not in row
    (created,) = by_name(folder, "terminal.created")
    assert created["cao.provider"] == "unknown" and "cao.caller.id" not in created
    assert SECRET not in (folder / history.OUTPUT).read_text()


def test_two_sweeps_keep_the_checkpoint_when_the_first_marker_is_pruned(store, monkeypatch):
    path, folder, base = store
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    monkeypatch.setattr(history, "PAGE", 2)
    monkeypatch.setattr(history, "CATCH_UP_PAGES", 1)
    old = base - timedelta(days=40)
    journal(path, old, "store.gap", {"dropped": 1})
    journal(path, old, "store.gap", {"dropped": 2})
    journal(path, base + timedelta(days=60), "store.gap", {"dropped": 3})
    launch(path, base)
    history.project(path, folder)
    assert event_store.sweep(retention_days=30, retention_max_rows=100) == 2

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return base + timedelta(days=31)

    monkeypatch.setattr(event_store, "datetime", Later)
    assert event_store.sweep(retention_days=30, retention_max_rows=100) == 1
    history.project(path, folder)
    history.project(path, folder)
    assert not by_name(folder, "history.gap")
    assert len(by_name(folder, "launch.recorded")) == 1
    assert [row["cao.history.dropped"] for row in by_name(folder, "store.gap")] == ["1", "2", "3"]


def test_a_full_status_page_preserves_the_following_rows(store, monkeypatch):
    path, folder, base = store
    monkeypatch.setattr(history, "PAGE", 2)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO launch_status_events VALUES (NULL,?,?,?)",
            [(TERMINAL, "idle", at(base))] * 21,
        )
    history.project(path, folder)
    assert len(by_name(folder, "status.observed")) == 20
    history.project(path, folder)
    assert [int(row["cao.history.sequence"]) for row in by_name(folder, "status.observed")] == list(
        range(1, 22)
    )


@pytest.mark.parametrize("source", ["launch", "journal"])
def test_source_catch_up_is_limited_to_ten_pages(store, monkeypatch, source):
    path, folder, base = store
    monkeypatch.setattr(history, "PAGE", 2)
    event = "launch.recorded" if source == "launch" else "store.gap"
    for i in range(21):
        if source == "launch":
            launch(path, base + timedelta(seconds=i))
        else:
            journal(path, base, "store.gap", {"dropped": i + 1})
    history.project(path, folder)
    assert len(by_name(folder, event)) == 20
    history.project(path, folder)
    assert [int(row["cao.history.sequence"]) for row in by_name(folder, event)] == list(
        range(1, 22)
    )


def test_history_syncs_once_before_advancing_the_checkpoint(store, monkeypatch):
    path, folder, base = store
    for i in range(4):
        launch(path, base + timedelta(seconds=i))
    operations = []
    write_json = intake.write_json

    def save(destination, data):
        operations.append(("checkpoint", data["positions"].get("launch")))
        write_json(destination, data)

    def sync(_fd):
        operations.append(("sync", len(by_name(folder, "launch.recorded"))))

    monkeypatch.setattr(intake, "write_json", save)
    monkeypatch.setattr(receiver, "_sync", sync)
    history.project(path, folder)
    assert operations == [("checkpoint", None), ("sync", 4), ("checkpoint", 4)]


def test_rotation_syncs_each_file_before_advancing_the_checkpoint(store, monkeypatch):
    path, folder, base = store
    monkeypatch.setattr(receiver, "MAX_FILE", 1)
    for i in range(2):
        launch(path, base + timedelta(seconds=i))
    synced = []
    monkeypatch.setattr(receiver, "_sync", lambda fd: synced.append(os.fstat(fd).st_ino))
    history.project(path, folder)
    files = [*sorted(folder.glob("history-*.jsonl")), folder / history.OUTPUT]
    assert len(files) == 3
    assert synced == [file.stat().st_ino for file in files]


def test_failed_history_sync_leaves_the_checkpoint_before_the_batch(store, monkeypatch):
    path, folder, base = store
    launch(path, base)
    with monkeypatch.context() as changes:
        changes.setattr(receiver, "_sync", MagicMock(side_effect=OSError("sync failed")))
        with pytest.raises(OSError, match="sync failed"):
            history.project(path, folder)
    state = json.loads((folder / "history-state.json").read_text())
    assert not state["positions"]
    history.project(path, folder)
    assert len({row["cao.record.id"] for row in by_name(folder, "launch.recorded")}) == 1


def test_idle_phase_sweep_does_not_rewrite_checkpoint(store, monkeypatch):
    path, folder, base = store
    monkeypatch.setattr(history, "PAGE", 2)
    for i in range(4):
        launch(path, base + timedelta(seconds=i))
    # Sweep progress is a reader-local position, even across idle polls.
    sweep = history.PhaseSweep()
    for _ in range(4):
        history.project(path, folder, sweep=sweep)
    save = MagicMock()
    monkeypatch.setattr(intake, "write_json", save)
    for _ in range(4):
        history.project(path, folder, sweep=sweep)
    save.assert_not_called()
