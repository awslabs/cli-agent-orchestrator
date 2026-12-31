"""Usage receipts: the store, "opened", "served", limits and forgetting (#1329, P14)."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib.util
import itertools
import json
import logging
import re
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from test.fixtures.usage_receipt_parity import CONTEXT
from test.fixtures.usage_receipt_parity import NOTES as PARITY_NOTES
from test.fixtures.usage_receipt_parity import build_store, collect, fast_engine
from test.fixtures.vault_factory import build_vault_fixture
from types import SimpleNamespace
from typing import Iterator

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import cli_agent_orchestrator
from cli_agent_orchestrator import constants
from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.cli.commands import memory as memory_command
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.services import (
    cleanup_service,
    memory_gateway,
    memory_relationship_service,
    memory_service,
    settings_service,
)
from cli_agent_orchestrator.services.memory_archive.okf import OkfArchiveBackend
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

TERMINAL = CONTEXT["terminal_id"]
OTHER_TERMINAL = "12345678"
EVENTS = "memory_usage_events"
NOTES = "memory_usage_notes"


def _receipts():
    """The module under test, imported late so a missing one fails its own test only."""
    from cli_agent_orchestrator.services import memory_usage_receipt

    return memory_usage_receipt


def _switch(value) -> None:
    path = settings_service.SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"memory": {"usage_receipt": {"enabled": value}}}))


class Home:
    """A memory folder and a database under ``tmp_path``, used by every surface."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = tmp_path / "memory"
        self.db = tmp_path / "state.db"
        # A short wait for CAO's own counters, so a locked-database test measures the receipt.
        self.engine = fast_engine(self.db, timeout=0.05)
        database.Base.metadata.create_all(bind=self.engine)
        factory = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        monkeypatch.setenv("CAO_PROJECT_ID", "parity-project")
        monkeypatch.delenv("CAO_MEMORY_API_URL", raising=False)
        monkeypatch.setattr(constants, "DATABASE_FILE", self.db)
        monkeypatch.setattr(database, "SessionLocal", factory)
        monkeypatch.setattr(memory_relationship_service, "SessionLocal", factory)
        monkeypatch.setattr(memory_service, "MEMORY_BASE_DIR", self.base)
        monkeypatch.setattr(cleanup_service, "MEMORY_BASE_DIR", self.base)
        monkeypatch.setattr(main, "_get_memory_service", MemoryService)
        monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: dict(CONTEXT))
        build_store(self.base, self.engine)
        self.client = TestClient(main.app, base_url="http://localhost")

    def rows(self, table: str) -> list[dict]:
        with closing_transaction(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            known = connection.execute("select 1 from sqlite_master where name = ?", (table,))
            if known.fetchone() is None:
                return []
            order = "id" if table == EVENTS else "event_id, position"
            return [dict(r) for r in connection.execute(f"select * from {table} order by {order}")]

    def events(self) -> list[dict]:
        return self.rows(EVENTS)

    def notes(self) -> list[dict]:
        return self.rows(NOTES)

    def kinds(self) -> list[str]:
        return [row["kind"] for row in self.events()]

    def open(self, key: str = "cobalt-rule", scope: str | None = None) -> dict:
        return asyncio.run(
            server.memory_get(key=key, scope=scope, include_history=False, max_chars=8000)
        )

    def open_remote(self, key: str = "cobalt-rule", **body):
        context = {**CONTEXT, **body.pop("context", {})}
        return self.client.post(
            "/internal/memory/get", json={"key": key, "terminal_context": context, **body}
        )

    def recall(self, query: str | None = "cobalt", **changes) -> dict:
        asked = {"scope": None, "memory_type": None, "limit": 10, "search_mode": None}
        asked.update(sort_by=None, include_related=False, detail="full")
        return asyncio.run(server.memory_recall(query=query, **{**asked, **changes}))

    def recall_remote(self, query: str | None = "cobalt", **body):
        context = {**CONTEXT, **body.pop("context", {})}
        return self.client.post(
            "/internal/memory/recall", json={"query": query, "terminal_context": context, **body}
        )

    def sql(self, statement: str, *params) -> None:
        with closing_transaction(sqlite3.connect(self.db)) as connection:
            connection.execute(statement, params)

    def digest(self) -> dict[str, str]:
        return {
            str(path.relative_to(self.base)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(self.base.rglob("*"))
            if path.is_file()
        }


@pytest.fixture
def home(tmp_path, monkeypatch):
    built = Home(tmp_path, monkeypatch)
    _switch(True)
    try:
        monkeypatch.setattr(_receipts(), "_lost", 0)
    except ImportError:
        pass
    yield built
    built.engine.dispose()


def _lock_waits(monkeypatch, on_busy=None) -> list[dict]:
    """Each connection a receipt opens from now on, with the lock waits it asks SQLite for.

    SQLite waits for a lock no longer than a connection asks, so a test counts the asks
    instead of timing them: a busy machine makes the waits slower, never longer asked.
    ``on_busy`` runs once, when a ``BEGIN`` first finds the database locked.
    """
    opened: list[dict] = []

    class Recording(sqlite3.Connection):
        asked: dict

        def execute(self, sql, *args):
            statement = sql.strip()
            wait = re.fullmatch(r"PRAGMA\s+busy_timeout\s*=\s*(\d+)", statement, re.IGNORECASE)
            if wait:
                self.asked["waits"].append(int(wait.group(1)) / 1000)
            if statement.upper().startswith("BEGIN"):
                self.asked["begins"].append(statement)
            try:
                return super().execute(sql, *args)
            except sqlite3.OperationalError:
                nonlocal on_busy
                if statement.upper().startswith("BEGIN"):
                    self.asked["refused"] = True
                    if on_busy is not None:
                        release, on_busy = on_busy, None
                        release()
                raise

    def connect(*args, **kwargs):
        asked = {
            "waits": [kwargs.get("timeout", 5.0)],  # 5 s is what sqlite3 asks by default
            "begins": [],
            "refused": False,
            "on_loop": threading.current_thread() is threading.main_thread(),
        }
        opened.append(asked)
        connection = sqlite3.connect(*args, factory=Recording, **kwargs)
        connection.asked = asked
        return connection

    module = SimpleNamespace(**{**vars(sqlite3), "connect": connect})
    monkeypatch.setattr(_receipts(), "sqlite3", module)
    return opened


# -- what one receipt holds ----------------------------------------------------


def test_a_successful_open_writes_one_receipt(home):
    before = datetime.now(timezone.utc).replace(tzinfo=None)
    reply = home.open("project-fact")

    assert reply["success"] is True
    [event] = home.events()
    created = datetime.fromisoformat(event.pop("created_at"))
    assert before - timedelta(seconds=1) <= created <= before + timedelta(seconds=60)
    assert event == {
        "id": 1,
        "kind": "opened",
        "terminal_id": TERMINAL,
        "origin": "local",
        "channel": None,
        "mode": None,
        "detail": None,
        "query_mark": None,
        "result_count": 1,
        "result_bytes": len(
            json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ),
        "outcome": "ok",
    }
    assert home.notes() == [
        {
            "event_id": 1,
            "position": 1,
            "key": "project-fact",
            "scope": "project",
            "scope_id": "parity-project",
            "source_kind": "native",
            "section": None,
        }
    ]


def test_every_open_is_a_receipt_of_its_own(home):
    for _ in range(3):
        home.open()

    assert home.kinds() == ["opened"] * 3
    assert [note["event_id"] for note in home.notes()] == [1, 2, 3]


def test_an_operator_shell_is_recorded_without_a_terminal(home, monkeypatch):
    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: None)

    assert home.open()["success"] is True

    assert [(e["terminal_id"], e["origin"]) for e in home.events()] == [(None, "local")]


def test_reads_that_open_nothing_write_nothing(home, monkeypatch):
    from cli_agent_orchestrator.cli.commands.memory import memory as cli

    assert home.open("no-such-note")["error_kind"] == "not_found"
    assert home.open("shared-name")["error_kind"] == "ambiguous_scope"
    assert home.open(scope="nowhere")["error_kind"] == "invalid_argument"
    assert home.open_remote("no-such-note").status_code == 404
    assert home.open_remote("shared-name").status_code == 409
    assert home.open_remote(record_access=False).status_code == 200
    shown = CliRunner().invoke(cli, ["show", "cobalt-rule", "--scope", "global"])
    assert shown.exit_code == 0, shown.output
    assert home.client.get("/memory/cobalt-rule", params={"scope": "global"}).status_code == 200
    with monkeypatch.context() as patch:
        patch.setattr(settings_service, "is_memory_enabled", lambda: False)
        assert home.open()["disabled"] is True
    assert home.events() == []

    # The control: the same setup does record a real open.
    home.open()
    assert home.kinds() == ["opened"]


def test_no_text_path_session_or_profile_is_stored(home):
    for key in ("session-fact", "agent-fact", "project-fact", "cobalt-rule"):
        assert home.open(key)["success"] is True
        assert home.open_remote(key).status_code == 200

    stored = json.dumps([home.events(), home.notes()])
    assert stored.count('"opened"') == 8
    for private in (
        "parity-session",
        "parity-agent",
        "/parity/project",
        "claude_code",
        "cobalt valve",
        "pump",
        "tonight",
        "levels",
        "feedback",
        str(home.base),
        ".md",
    ):
        assert private not in stored, private
    # Session and agent notes keep a stable digest, so two of them stay distinct.
    by_key = {note["key"]: note["scope_id"] for note in home.notes()}
    assert by_key["session-fact"] and by_key["agent-fact"]
    assert by_key["session-fact"] != by_key["agent-fact"]
    assert by_key["cobalt-rule"] is None


def test_the_tables_have_only_the_agreed_columns(home):
    def columns(table):
        with closing_transaction(sqlite3.connect(home.db)) as connection:
            return [row[1] for row in connection.execute(f"pragma table_info({table})")]

    assert columns(EVENTS) == [
        "id",
        "kind",
        "terminal_id",
        "origin",
        "channel",
        "mode",
        "detail",
        "query_mark",
        "result_count",
        "result_bytes",
        "outcome",
        "created_at",
    ]
    assert columns(NOTES) == [
        "event_id",
        "position",
        "key",
        "scope",
        "scope_id",
        "source_kind",
        "section",
    ]


def test_the_size_is_the_replys_bytes_not_its_characters(home):
    path = MemoryService().get_wiki_path("global", None, "cobalt-rule")
    path.write_text(path.read_text(encoding="utf-8") + "Kühlung: 冷却\n", encoding="utf-8")

    response = home.open_remote()

    assert "冷却" in response.text
    assert [e["result_bytes"] for e in home.events()] == [len(response.content)]


# -- remote owners ---------------------------------------------------------------


def test_a_remote_claim_is_stored_as_remote(home):
    response = home.open_remote("project-fact")

    assert response.status_code == 200
    [event] = home.events()
    assert (event["kind"], event["origin"], event["terminal_id"]) == ("opened", "remote", TERMINAL)
    assert event["result_bytes"] == len(response.content)
    assert [note["key"] for note in home.notes()] == ["project-fact"]


@pytest.mark.parametrize("claim", ["", "ABCDEF12", "abcdef1", "abcdef12\n", "x" * 500, None])
def test_a_claim_that_is_no_terminal_id_is_dropped(home, claim):
    assert home.open_remote(context={"terminal_id": claim}).status_code == 200

    assert [(e["terminal_id"], e["origin"]) for e in home.events()] == [(None, "remote")]


def test_a_node_with_a_remote_owner_writes_nothing_itself(home, monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://owner.invalid")
    note = {"key": "cobalt-rule", "scope": "global", "content": "from the owner"}
    monkeypatch.setattr(memory_gateway, "_post", lambda path, body: {"memory": note})

    assert home.open() == {"success": True, "memory": note}
    assert home.events() == []

    monkeypatch.delenv("CAO_MEMORY_API_URL")
    home.open()
    assert home.kinds() == ["opened"]


# -- a receipt never blocks or changes a read --------------------------------------


def test_a_locked_database_still_returns_the_note_and_leaves_a_gap(home, monkeypatch):
    expected = home.open()
    home.sql(f"delete from {NOTES}")
    home.sql(f"delete from {EVENTS}")
    blocker = sqlite3.connect(home.db, isolation_level=None)
    try:
        blocker.execute("begin immediate")
        opened = _lock_waits(monkeypatch)
        replies = [home.open(), home.open()]
    finally:
        blocker.rollback()
        blocker.close()

    assert replies == [expected, expected]
    # One 250 ms wait for each, far from SQLite's 5 s default, and no second try.
    assert [asked["waits"] for asked in opened] == [[0.25], [0.25]]
    assert [asked["begins"] for asked in opened] == [["BEGIN IMMEDIATE"]] * 2
    assert home.events() == []

    assert home.open() == expected
    gap, opened = home.events()
    assert (gap["kind"], gap["result_count"], gap["outcome"]) == ("gap", 2, "write_failed")
    assert gap["terminal_id"] is None
    assert opened["kind"] == "opened"

    home.open()
    assert home.kinds() == ["gap", "opened", "opened"]  # a gap is reported once


def test_the_receipt_is_written_off_the_event_loop(home, monkeypatch):
    threads = []
    original = _receipts().record

    def record(*args, **kwargs):
        threads.append(threading.current_thread())
        original(*args, **kwargs)

    monkeypatch.setattr(_receipts(), "record", record)
    home.open()  # ``asyncio.run`` keeps the loop in this thread

    assert len(threads) == 1 and threads[0] is not threading.current_thread()
    assert home.kinds() == ["opened"]


@pytest.mark.parametrize("read", ["recall", "open"])
def test_a_reply_does_not_wait_for_a_busy_thread_pool(home, monkeypatch, read):
    """No receipt is better than a late reply."""
    expected = getattr(home, read)()
    release, written = threading.Event(), []
    pool = ThreadPoolExecutor(1)
    original = memory_gateway._write_receipt

    async def write_with_a_busy_pool(*args, **kwargs):
        loop = asyncio.get_running_loop()
        loop.set_default_executor(pool)
        busy = loop.run_in_executor(None, release.wait, 30)
        started = time.monotonic()
        await original(*args, **kwargs)
        written.append(time.monotonic() - started)
        release.set()
        await busy

    monkeypatch.setattr(memory_gateway, "_write_receipt", write_with_a_busy_pool)
    waits = []
    real_asyncio = memory_gateway.asyncio

    async def wait(jobs, *, timeout=None, **kwargs):
        waits.append(timeout)
        return await real_asyncio.wait(jobs, timeout=timeout, **kwargs)

    class Asyncio:
        def __getattr__(self, name):
            return wait if name == "wait" else getattr(real_asyncio, name)

    monkeypatch.setattr(memory_gateway, "asyncio", Asyncio())
    # The end of ``asyncio.run`` lets the pool finish, so a late receipt would be there.
    assert getattr(home, read)() == expected

    assert waits == [0.25]  # one wait of 250 ms for a free thread; a busy machine can't change it
    assert written[0] >= 0.2  # it did wait
    assert len(home.events()) == 1
    assert _receipts()._lost == 1


def test_a_write_that_has_started_is_waited_for(home, monkeypatch):
    """Otherwise the check for forgotten notes would run on after the reply."""
    _after_the_receipt(monkeypatch, lambda: time.sleep(0.6))
    checked = []
    monkeypatch.setattr(
        MemoryService, "_blank_usage_receipts", lambda self, *notes, **_kw: checked.append(notes)
    )
    original = memory_gateway._write_receipt

    async def write(*args, **kwargs):
        await original(*args, **kwargs)
        checked.append("reply")

    monkeypatch.setattr(memory_gateway, "_write_receipt", write)
    home.open()

    assert checked == [(("cobalt-rule", "global", None, "native"),), "reply"]
    assert _receipts()._lost == 0


def test_the_lock_wait_is_a_quarter_of_a_second(home, monkeypatch):
    receipts = _receipts()
    blocker = sqlite3.connect(home.db, isolation_level=None)
    try:
        blocker.execute("begin immediate")
        opened = _lock_waits(monkeypatch)
        started = time.monotonic()
        receipts.record("opened", terminal_id=TERMINAL, origin="local", notes=[])
        elapsed = time.monotonic() - started
    finally:
        blocker.rollback()
        blocker.close()

    assert receipts.BUSY_TIMEOUT_MS == 250
    assert [asked["waits"] for asked in opened] == [[0.25]]
    assert elapsed >= 0.2  # it did wait; a busy machine only makes this longer


def test_the_whole_write_shares_one_lock_wait(home, monkeypatch):
    """A reader can hold up the commit too; that wait must not start the time again."""
    receipts = _receipts()
    monkeypatch.setattr(receipts, "BUSY_TIMEOUT_MS", 1000)
    # The commit comes 600 ms after the start, as if a writer had held it up that long.
    clock = itertools.chain([100.0], itertools.repeat(100.6))
    monkeypatch.setattr(receipts, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    reader = sqlite3.connect(home.db, isolation_level=None)
    reader.execute("begin")
    reader.execute(f"select count(*) from {EVENTS}").fetchone()
    opened = _lock_waits(monkeypatch)
    try:
        receipts.record("opened", terminal_id=TERMINAL, origin="local", notes=[])
    finally:
        reader.rollback()
        reader.close()

    assert [asked["waits"] for asked in opened] == [[1.0, 0.4]]  # the commit gets what is left
    assert home.events() == []  # and the reader held it up past that


@pytest.mark.parametrize("broken", ["identity", "record", "no_tables", "no_database"])
def test_any_receipt_failure_leaves_the_reply_unchanged(home, monkeypatch, broken, tmp_path):
    expected = home.open()

    def fail(*args, **kwargs):
        raise RuntimeError("broken receipt")

    if broken == "identity":
        monkeypatch.setattr(MemoryService, "_identity", fail)
        monkeypatch.setattr(MemoryService, "_increment_access_count", lambda *a: None)
    elif broken == "record":
        monkeypatch.setattr(_receipts(), "record", fail)
    elif broken == "no_tables":
        home.sql(f"drop table {NOTES}")
        home.sql(f"drop table {EVENTS}")
    else:
        monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "absent.db")

    assert home.open() == expected
    assert home.open_remote().status_code == 200
    assert _receipts()._lost == 2
    assert not (tmp_path / "absent.db").exists()


def test_a_failed_receipt_logs_no_receipt_data(home, caplog):
    home.sql(f"drop table {NOTES}")
    caplog.set_level(logging.DEBUG)

    assert home.open("project-fact")["success"] is True

    lines = [r.getMessage() for r in caplog.records if "usage receipt" in r.getMessage()]
    assert lines == ["Memory usage receipt not recorded: OperationalError"]
    assert all(r.exc_info is None for r in caplog.records if "usage receipt" in r.getMessage())


def test_a_loss_during_the_gap_write_is_kept(home):
    receipts = _receipts()
    home.sql(f"alter table {NOTES} rename to hidden")
    home.open()
    home.open()
    assert home.events() == []  # the event and its note rows are one transaction
    home.sql(f"alter table hidden rename to {NOTES}")
    home.open()

    assert [(e["kind"], e["result_count"]) for e in home.events()] == [("gap", 2), ("opened", 1)]
    assert receipts._lost == 0


# -- limits ------------------------------------------------------------------------


def test_an_event_keeps_fifty_notes_and_the_true_count(home):
    notes = [(f"note-{n}", "global", None, "native") for n in range(60)]

    _receipts().record("opened", terminal_id=TERMINAL, origin="local", notes=notes)

    assert [event["result_count"] for event in home.events()] == [60]
    assert [(n["position"], n["key"]) for n in home.notes()] == [
        (n + 1, f"note-{n}") for n in range(50)
    ]


def test_long_identity_values_are_cut(home):
    notes = [("k" * 200, "project", "p" * 200, "native")]

    _receipts().record("opened", terminal_id=TERMINAL, origin="local", notes=notes)
    [note] = home.notes()
    assert (len(note["key"]), len(note["scope_id"])) == (128, 128)

    _receipts().blank_notes(notes)
    assert [(n["key"], n["scope_id"]) for n in home.notes()] == [("", None)]


def test_a_terminal_over_its_limit_gets_one_gap_row(home, monkeypatch):
    assert _receipts().EVENTS_PER_TERMINAL == 2000
    monkeypatch.setattr(_receipts(), "EVENTS_PER_TERMINAL", 3)

    for _ in range(6):
        assert home.open()["success"] is True

    assert home.kinds() == ["opened"] * 3 + ["gap"]
    gap = home.events()[-1]
    assert (gap["terminal_id"], gap["result_count"], gap["outcome"]) == (TERMINAL, 3, "over_limit")
    assert len(home.notes()) == 3


def test_recalls_and_opens_have_a_limit_each(home, monkeypatch):
    """A terminal that recalls a lot must not make the notes it opens look unused."""
    monkeypatch.setattr(_receipts(), "EVENTS_PER_TERMINAL", 2)

    for _ in range(4):
        home.recall()
    for _ in range(3):
        home.open()

    assert home.kinds() == ["recall_served"] * 2 + ["gap"] + ["opened"] * 2
    gap = home.events()[2]
    assert (gap["terminal_id"], gap["result_count"], gap["outcome"]) == (TERMINAL, 3, "over_limit")


def test_remote_claims_cannot_use_up_a_local_terminals_limit(home, monkeypatch):
    monkeypatch.setattr(_receipts(), "EVENTS_PER_TERMINAL", 1)

    home.open_remote()
    home.open_remote()
    home.open()
    home.open_remote(context={"terminal_id": OTHER_TERMINAL})

    assert [(e["kind"], e["origin"], e["terminal_id"]) for e in home.events()] == [
        ("opened", "remote", TERMINAL),
        ("gap", "remote", TERMINAL),
        ("opened", "local", TERMINAL),
        ("opened", "remote", OTHER_TERMINAL),
    ]


def test_lost_receipts_do_not_use_up_an_operator_shells_limit(home, monkeypatch):
    """Both kinds of gap row can lack a terminal; they must not be mixed up."""
    monkeypatch.setattr(_receipts(), "EVENTS_PER_TERMINAL", 1)
    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: None)
    monkeypatch.setattr(_receipts(), "_lost", 7)

    for _ in range(3):
        home.open()

    assert [(e["kind"], e["outcome"], e["result_count"]) for e in home.events()] == [
        ("gap", "write_failed", 7),
        ("opened", "ok", 1),
        ("gap", "over_limit", 2),
    ]


# -- retention -----------------------------------------------------------------------


def _age(home: Home, event_id: int, **age) -> None:
    created = (datetime.now(timezone.utc) - timedelta(**age)).strftime("%Y-%m-%d %H:%M:%S.%f")
    home.sql(f"update {EVENTS} set created_at = ? where id = ?", created, event_id)


@pytest.mark.parametrize("enabled", [True, False])
def test_the_sweep_removes_receipts_after_ninety_days(home, enabled):
    for _ in range(3):
        home.open()
    _age(home, 1, days=90, minutes=5)
    _age(home, 2, days=89, hours=23)
    _switch(enabled)

    assert _receipts().sweep() == 1

    assert [event["id"] for event in home.events()] == [2, 3]
    assert [note["event_id"] for note in home.notes()] == [2, 3]


@contextmanager
def _reader_after_a_slow_start(home: Home, monkeypatch, *, lets_go: bool = True) -> Iterator[None]:
    """The first lock wait is used up, and a reader holds up the commit.

    With ``lets_go`` the reader ends after half a second; otherwise only at the end.
    """
    monkeypatch.setattr(_receipts(), "BUSY_TIMEOUT_MS", 30_000)  # far more than the reader needs
    clock = iter(range(0, 1_000_000, 60))  # each look at the clock is a minute later
    monkeypatch.setattr(_receipts(), "time", SimpleNamespace(monotonic=lambda: next(clock)))
    reader = sqlite3.connect(home.db, isolation_level=None, check_same_thread=False)
    reader.execute("begin")
    reader.execute(f"select count(*) from {EVENTS}").fetchone()
    release = threading.Timer(0.5, reader.rollback) if lets_go else None
    if release is not None:
        release.start()
    try:
        yield
    finally:
        if release is not None:
            release.join()
        else:
            reader.rollback()
        reader.close()


def test_a_slow_sweep_can_still_wait_for_a_reader(home, monkeypatch):
    """Deleting many rows can use up the lock wait, so its commit has a wait of its own."""
    home.open()
    _age(home, 1, days=91)
    monkeypatch.setattr(_receipts(), "LOCK_ATTEMPTS", 1)

    with _reader_after_a_slow_start(home, monkeypatch):
        assert _receipts().sweep() == 1

    assert home.events() == []


def test_blanking_has_no_second_wait_for_its_commit(home, monkeypatch):
    """An agent can be waiting for it, and it is told how long that takes at most."""
    home.open()

    # The reader stays: on a busy machine half a second can pass before the commit.
    with _reader_after_a_slow_start(home, monkeypatch, lets_go=False):
        opened = _lock_waits(monkeypatch)
        with pytest.raises(sqlite3.OperationalError):
            _receipts().blank_notes([("cobalt-rule", "global", None, "native")], attempts=1)

    # The look and the write: the first wait is used up, so the commit gets none.
    assert [asked["waits"] for asked in opened] == [[30.0, 0.0], [30.0, 0.0]]

    assert [n["key"] for n in home.notes()] == ["cobalt-rule"]


def test_the_sweep_drops_whole_oldest_events_over_the_row_cap(home, monkeypatch):
    receipts = _receipts()
    assert receipts.MAX_NOTE_ROWS == 300_000
    monkeypatch.setattr(receipts, "MAX_NOTE_ROWS", 5)
    for number in range(4):  # two notes each: eight rows
        notes = [(f"n{number}-{i}", "global", None, "native") for i in range(2)]
        receipts.record("opened", terminal_id=TERMINAL, origin="local", notes=notes)

    assert receipts.sweep() == 2
    assert [event["id"] for event in home.events()] == [3, 4]
    assert [note["event_id"] for note in home.notes()] == [3, 3, 4, 4]

    assert receipts.sweep() == 0  # at or under the cap nothing goes
    receipts.record("opened", terminal_id=TERMINAL, origin="local", notes=[])
    assert home.events()[-1]["id"] == 5  # ids are never used again


def test_remote_receipts_never_push_out_local_ones(home, monkeypatch):
    """A remote terminal ID is only a claim, so one node can make up any number of them."""
    receipts = _receipts()
    assert receipts.MAX_REMOTE_NOTE_ROWS == 50_000
    monkeypatch.setattr(receipts, "MAX_NOTE_ROWS", 3)
    monkeypatch.setattr(receipts, "MAX_REMOTE_NOTE_ROWS", 2)

    def add(origin, count=1):
        for _ in range(count):
            notes = [("cobalt-rule", "global", None, "native")]
            receipts.record("opened", terminal_id=TERMINAL, origin=origin, notes=notes)

    def held():
        assert [note["event_id"] for note in home.notes()] == [e["id"] for e in home.events()]
        return [(event["id"], event["origin"]) for event in home.events()]

    add("local", 2)
    add("remote", 4)
    add("local")
    assert receipts.sweep() == 2
    assert held() == [(1, "local"), (2, "local"), (5, "remote"), (6, "remote"), (7, "local")]

    add("local")
    assert receipts.sweep() == 1
    assert held() == [(2, "local"), (5, "remote"), (6, "remote"), (7, "local"), (8, "local")]


def test_old_remote_receipts_age_out_too(home):
    home.open_remote()
    home.open_remote()
    _age(home, 1, days=91)

    assert _receipts().sweep() == 1
    assert [event["id"] for event in home.events()] == [2]


def _run_daily_loop_once(monkeypatch) -> None:
    async def stop(_seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr(main.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main.sweep_events_daily())


def test_the_daily_loop_sweeps_with_the_switch_off(home, monkeypatch):
    home.open()
    _age(home, 1, days=91)
    _switch(False)

    _run_daily_loop_once(monkeypatch)

    assert home.events() == []


def test_the_daily_sweep_runs_off_the_event_loop(home, monkeypatch):
    threads = []
    monkeypatch.setattr(_receipts(), "sweep", lambda: threads.append(threading.current_thread()))

    _run_daily_loop_once(monkeypatch)

    assert len(threads) == 1 and threads[0] is not threading.current_thread()


def test_the_two_daily_sweeps_fail_apart(home, monkeypatch, caplog):
    from cli_agent_orchestrator.services import event_store

    home.open()
    _age(home, 1, days=91)
    journal = []

    def fail(**_kwargs):
        raise RuntimeError("journal")

    monkeypatch.setattr(event_store, "sweep", fail)
    with monkeypatch.context() as patch:
        _run_daily_loop_once(patch)
    assert home.events() == []

    monkeypatch.setattr(event_store, "sweep", lambda **kwargs: journal.append(kwargs))
    monkeypatch.setattr(_receipts(), "sweep", fail)
    with monkeypatch.context() as patch:
        _run_daily_loop_once(patch)
    assert len(journal) == 1
    assert "Memory usage receipt sweep failed: RuntimeError" in caplog.messages


# -- forgetting -----------------------------------------------------------------------


def _forget(key: str, scope: str, **kwargs):
    return asyncio.run(MemoryService().forget(key, scope=scope, **kwargs))


@pytest.mark.parametrize("enabled", [True, False])
def test_forgetting_a_note_blanks_its_name_and_keeps_the_counts(home, enabled):
    home.open("shared-name", "project")
    home.open_remote("shared-name", scope="project")
    home.open("shared-name", "global")
    before = home.events()
    _switch(enabled)

    assert _forget("shared-name", "project", scope_id="parity-project").action == "deleted"

    assert home.events() == before
    assert [(n["key"], n["scope"], n["scope_id"], n["source_kind"]) for n in home.notes()] == [
        ("", "project", None, "native"),
        ("", "project", None, "native"),
        ("shared-name", "global", None, "native"),
    ]


@pytest.mark.parametrize(
    "key,scope", [("session-fact", "session"), ("agent-fact", "agent"), ("cobalt-rule", "global")]
)
def test_forgetting_works_for_every_kind_of_scope(home, key, scope):
    home.open(key)
    asyncio.run(server.memory_forget(key=key, scope=scope))

    assert [(n["key"], n["scope_id"]) for n in home.notes()] == [("", None)]


@pytest.mark.parametrize("scope,made_up", [("federated", "federated"), ("global", "anything")])
def test_a_scope_id_the_scope_does_not_have_is_ignored(home, scope, made_up):
    """The REST delete demands a scope id for a federated note, which has none."""
    asyncio.run(
        MemoryService().store(
            content="A shared rule.",
            scope=scope,
            memory_type="reference",
            key="shared-rule",
            terminal_context=dict(CONTEXT),
        )
    )
    home.open("shared-rule", scope)
    assert [(n["key"], n["scope_id"]) for n in home.notes()] == [("shared-rule", None)]

    response = home.client.delete(
        "/memory/shared-rule", params={"scope": scope, "scope_id": made_up}
    )

    assert (response.status_code, response.json()["action"]) == (200, "deleted")
    assert [n["key"] for n in home.notes()] == [""]


def test_another_sessions_note_with_the_same_key_keeps_its_receipts(home):
    home.open("session-fact")
    assert _forget("session-fact", "session", scope_id="another-session").action == "absent"

    assert [n["key"] for n in home.notes()] == ["session-fact"]


def test_the_same_key_in_another_shared_scope_keeps_its_receipts(home):
    """Global and federated notes both have no scope id, so only the scope tells them apart."""
    notes = [("cobalt-rule", "federated", None, "native")]
    _receipts().record("opened", terminal_id=TERMINAL, origin="local", notes=notes)
    home.open("cobalt-rule", "global")

    _forget("cobalt-rule", "global")

    assert [(n["key"], n["scope"]) for n in home.notes()] == [
        ("cobalt-rule", "federated"),
        ("", "global"),
    ]


def test_only_a_busy_database_is_asked_again(home, monkeypatch, caplog):
    receipts = _receipts()
    home.sql(f"alter table {NOTES} rename column scope_id to renamed")
    original, attempts = receipts._transaction, []

    def counted(database_file, *args, **kwargs):
        attempts.append(database_file)
        return original(database_file, *args, **kwargs)

    monkeypatch.setattr(receipts, "_transaction", counted)

    assert _forget("cobalt-rule", "global").action == "deleted"
    assert len(attempts) == 1
    assert len([m for m in caplog.messages if "usage receipt" in m]) == 1


def test_a_note_whose_file_is_already_gone_can_still_be_forgotten(home):
    home.open()
    MemoryService().get_wiki_path("global", None, "cobalt-rule").unlink()
    assert [n["key"] for n in home.notes()] == ["cobalt-rule"]

    assert _forget("cobalt-rule", "global").action == "absent"
    assert [n["key"] for n in home.notes()] == [""]


def test_a_recreated_key_starts_without_history(home):
    home.open()
    _forget("cobalt-rule", "global")
    asyncio.run(
        MemoryService().store(
            content="A new cobalt rule.",
            scope="global",
            memory_type="reference",
            key="cobalt-rule",
            terminal_context=dict(CONTEXT),
        )
    )
    home.open()

    assert [n["key"] for n in home.notes()] == ["", "cobalt-rule"]


def test_an_import_that_replaces_a_note_blanks_its_name(home, tmp_path):
    home.open("cobalt-rule")
    before = home.events()
    (tmp_path / "bundle").mkdir()
    (tmp_path / "bundle" / "cobalt-rule.md").write_text("---\ntype: reference\n---\nNew rule.\n")
    OkfArchiveBackend(MemoryService()).import_bundle(
        tmp_path / "bundle", "global", "replace", False
    )
    assert home.events() == before
    assert [(n["key"], n["scope"]) for n in home.notes()] == [("", "global")]


def test_expiry_blanks_the_name_too(home):
    home.open("session-fact")
    home.open("agent-fact")

    asyncio.run(cleanup_service.cleanup_expired_memories())  # the session note is months old

    assert not MemoryService().get_wiki_path("session", "parity-session", "session-fact").exists()
    assert [n["key"] for n in home.notes()] == ["", "agent-fact"]


def test_a_replaced_entry_keeps_the_notes_receipts(home):
    home.open()
    asyncio.run(
        MemoryService().store(
            content="Use the amber valve first.",
            scope="global",
            memory_type="feedback",
            key="cobalt-rule",
            terminal_context=dict(CONTEXT),
        )
    )

    assert [n["key"] for n in home.notes()] == ["cobalt-rule"]


def test_blanking_asks_for_a_held_lock_twenty_times(home, monkeypatch):
    """With 250 ms each, a forget outlasts a lock of about 5 s."""
    home.open()
    monkeypatch.setattr(_receipts(), "BUSY_TIMEOUT_MS", 1)
    blocker = sqlite3.connect(home.db, isolation_level=None)
    blocker.execute("begin immediate")
    opened = _lock_waits(monkeypatch)
    try:
        with pytest.raises(sqlite3.OperationalError):
            _receipts().blank_notes([("cobalt-rule", "global", None, "native")])
    finally:
        blocker.rollback()
        blocker.close()

    assert [asked["refused"] for asked in opened] == [False] + [True] * 20


def test_forgetting_outlasts_a_short_lock(home, monkeypatch):
    home.open()
    blocker = sqlite3.connect(home.db, isolation_level=None, check_same_thread=False)
    blocker.execute("begin immediate")
    # The lock ends when the blanking is first refused, however slow the machine is.
    opened = _lock_waits(monkeypatch, on_busy=blocker.rollback)
    try:
        assert _forget("cobalt-rule", "global").action == "deleted"
    finally:
        blocker.close()

    # A look, a refused try at the write lock, and a second try once the lock is gone.
    assert [(asked["begins"], asked["refused"]) for asked in opened] == [
        (["BEGIN"], False),
        (["BEGIN IMMEDIATE"], True),
        (["BEGIN IMMEDIATE"], False),
    ]
    assert [n["key"] for n in home.notes()] == [""]


def test_a_failed_blank_never_fails_the_forget_and_says_so(home, monkeypatch, caplog):
    monkeypatch.setattr(_receipts(), "LOCK_ATTEMPTS", 2)
    home.open()
    blocker = sqlite3.connect(home.db, isolation_level=None)
    try:
        blocker.execute("begin immediate")
        assert _forget("cobalt-rule", "global").action == "deleted"
    finally:
        blocker.rollback()
        blocker.close()

    [line] = [m for m in caplog.messages if "usage receipt" in m]
    assert line == (
        "A forgotten note's name may still be in the memory usage receipts: OperationalError"
    )


def test_forgetting_needs_no_receipt_tables_and_creates_no_database(
    home, monkeypatch, tmp_path, caplog
):
    home.sql(f"drop table {NOTES}")
    home.sql(f"drop table {EVENTS}")
    assert _forget("cobalt-rule", "global").action == "deleted"
    assert _receipts().sweep() == 0
    assert not [m for m in caplog.messages if "usage receipt" in m]

    absent = tmp_path / "absent.db"
    monkeypatch.setattr(constants, "DATABASE_FILE", absent)
    assert _forget("agent-fact", "agent", scope_id="parity-agent").action == "deleted"
    assert _receipts().sweep() == 0
    assert not absent.exists()


def test_a_service_with_its_own_database_blanks_that_one(home, tmp_path):
    """An evaluation store must never touch the receipts of the installed CAO."""
    engine = fast_engine(tmp_path / "copy.db")
    database.Base.metadata.create_all(bind=engine)
    home.open()
    service = MemoryService(base_dir=tmp_path / "copy", db_engine=engine)

    asyncio.run(service.forget("cobalt-rule", scope="global"))
    engine.dispose()

    assert [n["key"] for n in home.notes()] == ["cobalt-rule"]


@pytest.fixture
def vault_home(home, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.vault import reader
    from cli_agent_orchestrator.services.vault import reconcile as reconcile_module
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    monkeypatch.setattr(reconcile_module, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(reader, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(reconcile_module, "_replace_vault_edges", lambda _notes, **_kwargs: None)
    monkeypatch.setattr(reconcile_module, "_clear_stale_vault_edges", lambda *_args: None)
    monkeypatch.setattr(reconcile_module, "_emit_audit_events", lambda *_args: None)
    # The calling terminal has no row here, so state the policy an ordinary agent gets.
    for module in (reader, memory_service):
        monkeypatch.setattr(
            module,
            "_resolve_injection_policy",
            lambda require_injectable, **_kwargs: reader.VaultInjectionPolicy(
                require_injectable, "test", False
            ),
        )
    fixture = build_vault_fixture(tmp_path)
    config = VaultConfig(enabled=True, vaults=[fixture.vault])
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
    asyncio.run(
        MemoryService().store(
            content="A vault body.", scope="global", memory_type="reference", key="vault-topic"
        )
    )
    home.vault = fixture.vault
    home.vault_file = fixture.root / "CAO" / "vault-topic.md"
    return home


@pytest.mark.parametrize("enabled", [True, False])
def test_forgetting_a_vault_note_blanks_its_name_and_keeps_its_file(vault_home, enabled):
    vault_home.open("vault-topic")
    assert [(n["key"], n["source_kind"]) for n in vault_home.notes()] == [("vault-topic", "vault")]
    body = vault_home.vault_file.read_bytes()
    _switch(enabled)

    assert _forget("vault-topic", "global").action == "deindexed"

    assert [(n["key"], n["scope_id"]) for n in vault_home.notes()] == [("", None)]
    assert len(vault_home.events()) == 1
    assert vault_home.vault_file.read_bytes() == body


def test_a_vault_note_already_gone_can_still_be_forgotten(vault_home):
    vault_home.open("vault-topic")
    vault_home.sql("delete from vault_note")

    assert _forget("vault-topic", "global").action == "absent"

    assert [n["key"] for n in vault_home.notes()] == [""]


def test_a_vault_forget_that_rolls_back_keeps_the_name(vault_home, monkeypatch):
    vault_home.open("vault-topic")

    def fail(*args, **kwargs):
        raise RuntimeError("purge failed")

    monkeypatch.setattr(
        memory_relationship_service.MemoryRelationshipService, "purge_for_key", fail
    )
    with pytest.raises(RuntimeError, match="purge failed"):
        _forget("vault-topic", "global")

    assert [n["key"] for n in vault_home.notes()] == ["vault-topic"]


def test_a_native_only_forget_keeps_the_vault_notes_receipts(vault_home):
    vault_home.open("vault-topic")

    _forget("vault-topic", "global", target="native")

    assert [n["key"] for n in vault_home.notes()] == ["vault-topic"]


@pytest.fixture
def scoped_vault_home(vault_home, monkeypatch):
    """The vault also holds this project's and this agent's notes, which have scope ids."""
    from cli_agent_orchestrator.services.vault import reconcile as reconcile_module
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    ours = {"fixture-project": "parity-project", "fixture-agent": "parity-agent"}
    mappings = [
        mapping.model_copy(update={"scope_id": ours.get(mapping.scope_id, mapping.scope_id)})
        for mapping in vault_home.vault.mappings
    ]
    vault = vault_home.vault.model_copy(update={"mappings": mappings})
    config = VaultConfig(enabled=True, vaults=[vault])
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
    # The same files under other scopes are other notes, so project them afresh.
    vault_home.sql("delete from vault_note")
    vault_home.sql("delete from memory_metadata where source_kind = 'vault'")
    reconcile_module.reconcile(vault, apply=True)
    return vault_home


@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize(
    "key,scope,scope_id",
    [("design", "project", "parity-project"), ("team-handbook-3168c864", "agent", "parity-agent")],
)
def test_a_vault_note_with_a_scope_id_is_blanked_too(scoped_vault_home, key, scope, scope_id, gone):
    home = scoped_vault_home
    assert home.open(key, scope)["success"] is True
    [note] = home.notes()
    assert (note["key"], note["source_kind"]) == (key, "vault") and note["scope_id"]
    other = [(key, scope, "another", "vault")]
    _receipts().record("opened", terminal_id=TERMINAL, origin="local", notes=other)
    if gone:
        home.sql("delete from vault_note")

    action = _forget(key, scope, scope_id=scope_id).action

    assert action == ("absent" if gone else "deindexed")
    assert [n["key"] for n in home.notes()] == ["", key]


@pytest.mark.parametrize("after", ["reconcile", "repair", "nothing"])
@pytest.mark.parametrize("move", ["new_id", "new_folder"])
def test_the_rows_of_a_vault_no_longer_used_do_not_keep_a_name(
    vault_home, tmp_path, monkeypatch, move, after
):
    """They stay ``indexed`` for good, because a reconcile only touches its own vault's rows."""
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService
    from cli_agent_orchestrator.services.vault import reconcile as reconcile_module
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    vault_home.open("vault-topic")
    changed = {"id": "renamed"}
    if move == "new_folder":
        copy = tmp_path / "other-vault"
        shutil.copytree(vault_home.vault.root, copy)
        changed["root"] = str(copy)
    vault = vault_home.vault.model_copy(update=changed)
    config = VaultConfig(enabled=True, vaults=[vault])
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
    if after != "nothing":
        reconcile_module.reconcile(vault, apply=True)
        assert vault_home.open("vault-topic")["success"] is True
    if after == "repair":  # what ``cao memory repair --apply`` runs
        MemoryReconciliationService(
            base_dir=vault_home.base, db_engine=vault_home.engine
        ).reconcile(apply=True)
    # An ordinary open keeps its receipt.
    opened = 1 if after == "nothing" else 2
    assert [n["key"] for n in vault_home.notes()] == ["vault-topic"] * opened

    action = _forget("vault-topic", "global").action

    assert action == ("absent" if after == "nothing" else "deindexed")
    assert [n["key"] for n in vault_home.notes()] == [""] * opened


def test_a_note_of_a_vault_that_is_switched_off_counts_as_gone(vault_home, monkeypatch):
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    vault_home.open("vault-topic")
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: VaultConfig(enabled=False))

    MemoryService()._blank_usage_receipts(("vault-topic", "global", None, "vault"))

    assert [n["key"] for n in vault_home.notes()] == [""]


@pytest.mark.parametrize(
    "scope,scope_id", [("agent", "parity-project"), ("project", "another-project")]
)
def test_the_same_key_elsewhere_in_the_vault_does_not_keep_a_name(
    scoped_vault_home, scope, scope_id
):
    home = scoped_vault_home
    home.open("design", "project")
    for table, uid in (("vault_note", "note_uid"), ("memory_metadata", "id")):
        copied = {uid: "'elsewhere'", "scope": f"'{scope}'", "scope_id": f"'{scope_id}'"}
        copied["vault_relpath"] = "'Elsewhere/Design.md'"
        with closing_transaction(sqlite3.connect(home.db)) as connection:
            columns = [row[1] for row in connection.execute(f"pragma table_info({table})")]
        key = "cao_key" if table == "vault_note" else "key"
        home.sql(
            f"insert into {table} ({', '.join(columns)}) "
            f"select {', '.join(copied.get(name, name) for name in columns)} "
            f"from {table} where {key} = 'design'"
        )

    assert _forget("design", "project", scope_id="parity-project").action == "deindexed"

    assert [n["key"] for n in home.notes()] == [""]


# -- forgetting: only once the note is gone, and never on the event loop -------------------


def test_the_name_goes_after_the_file(home, monkeypatch):
    path = MemoryService().get_wiki_path("global", None, "cobalt-rule")
    there = []
    monkeypatch.setattr(_receipts(), "blank_notes", lambda *a, **k: there.append(path.exists()))

    _forget("cobalt-rule", "global")

    assert there == [False]


def test_a_forget_that_fails_blanks_only_when_the_file_is_gone(home, monkeypatch):
    home.open()
    home.open("project-fact")

    def fail(*args, **kwargs):
        raise PermissionError("refused")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail)
        with pytest.raises(PermissionError):
            _forget("cobalt-rule", "global")
    assert [n["key"] for n in home.notes()] == ["cobalt-rule", "project-fact"]

    with monkeypatch.context() as patch:
        patch.setattr(MemoryService, "_update_index", fail)
        with pytest.raises(PermissionError):
            _forget("cobalt-rule", "global")
    assert [n["key"] for n in home.notes()] == ["", "project-fact"]


def test_a_cancelled_forget_still_blanks_the_name(home):
    """The caller gives up while forget waits for a busy note; the note goes later.

    The name must go with it, not stay in the receipts until they age out.
    """
    import fcntl

    home.open()
    path = MemoryService().get_wiki_path("global", None, "cobalt-rule")
    holder = open(path.parent / f".{path.stem}.lock", "w")
    fcntl.flock(holder, fcntl.LOCK_EX)  # another writer holds the note

    async def scenario() -> None:
        task = asyncio.create_task(MemoryService().forget("cobalt-rule", scope="global"))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (path.exists() or home.notes()[0]["key"]):
            await asyncio.sleep(0.05)

    asyncio.run(scenario())

    assert not path.exists()
    assert [n["key"] for n in home.notes()] == [""]


def test_a_forget_during_a_save_waits_and_still_blanks_the_name(home, monkeypatch):
    """#1970 and #1971 at once: the delete waits for the save, then the note and its name go."""
    home.open()
    assert [n["key"] for n in home.notes()] == ["cobalt-rule"]
    monkeypatch.setattr(memory_service, "MEMORY_FORGET_LOCK_TIMEOUT_SECONDS", 30.0)
    service = MemoryService()
    path = service.get_wiki_path("global", None, "cobalt-rule")
    saving, go_on = threading.Event(), threading.Event()
    original = MemoryService._update_index

    def paused_update_index(self, *args, **kwargs):
        if args[-1] != "remove" and not saving.is_set():
            saving.set()  # the save holds the note's lock and has written the file
            assert go_on.wait(20)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(MemoryService, "_update_index", paused_update_index)
    save = threading.Thread(
        target=lambda: asyncio.run(
            service.store(
                content="Text saved while the note was being deleted.",
                scope="global",
                memory_type="feedback",
                key="cobalt-rule",
            )
        )
    )
    save.start()
    assert saving.wait(20)
    result = {}
    forget = threading.Thread(target=lambda: result.update(forgot=_forget("cobalt-rule", "global")))
    forget.start()
    forget.join(0.5)
    waited = forget.is_alive()
    names_while_waiting = [n["key"] for n in home.notes()]
    go_on.set()
    save.join(20)
    forget.join(20)

    assert waited and names_while_waiting == ["cobalt-rule"]  # nothing went before the save ended
    assert result["forgot"].action == "deleted"
    assert not path.exists()  # the text saved meanwhile went with the note
    index = service.get_index_path("global", None).read_text(encoding="utf-8")
    assert "[cobalt-rule](" not in index
    assert [n["key"] for n in home.notes()] == [""]


UNLUCKY = pytest.mark.parametrize(
    "key,scope,scope_id", [("agent-fact", "agent", "parity-agent"), ("vault-topic", "global", None)]
)


@UNLUCKY
def test_a_long_lock_delays_the_forget_but_not_the_event_loop(
    vault_home, monkeypatch, key, scope, scope_id
):
    vault_home.open(key, scope)
    vault_home.sql("delete from vault_note")  # so that nothing but the receipts needs the lock
    blocker = sqlite3.connect(vault_home.db, isolation_level=None, check_same_thread=False)
    blocker.execute("begin immediate")
    loops, loop_ran = [], []

    def release():
        # The loop must answer while the forget waits; a slow machine only answers later.
        answered = threading.Event()
        loops[0].call_soon_threadsafe(answered.set)
        loop_ran.append(answered.wait(10))
        blocker.rollback()

    async def forget():
        loops.append(asyncio.get_running_loop())
        await MemoryService().forget(key, scope=scope, scope_id=scope_id)

    # The lock ends when the blanking is first refused, however slow the machine is.
    opened = _lock_waits(monkeypatch, on_busy=release)
    try:
        asyncio.run(forget())
        # The name is gone by the time the forget returns.
        assert [n["key"] for n in vault_home.notes()] == [""]
    finally:
        blocker.close()

    assert any(asked["refused"] for asked in opened)  # the forget did meet the lock
    assert [asked for asked in opened if asked["on_loop"]] == []  # every wait is off the loop
    assert loop_ran == [True]


@UNLUCKY
def test_a_forget_without_receipts_never_waits_for_the_lock(
    vault_home, caplog, monkeypatch, key, scope, scope_id
):
    vault_home.sql("delete from vault_note")
    assert vault_home.notes() == []
    blocker = sqlite3.connect(vault_home.db, isolation_level=None)
    try:
        blocker.execute("begin immediate")
        opened = _lock_waits(monkeypatch)
        _forget(key, scope, scope_id=scope_id)
    finally:
        blocker.rollback()
        blocker.close()

    assert opened  # it looked
    # It only looks, so the lock never holds it up; asking for it would take about 5 s.
    assert {statement for asked in opened for statement in asked["begins"]} == {"BEGIN"}
    assert not [m for m in caplog.messages if "usage receipt" in m]


def test_a_vault_forget_blanks_off_the_loop_and_after_the_vault_lock(vault_home, monkeypatch):
    from cli_agent_orchestrator.services.vault.vault_lock import holds_projection_lock

    calls = []

    def blank(notes, **_kwargs):
        on_loop = threading.current_thread() is threading.main_thread()
        [(_key, _scope, _scope_id, source_kind)] = notes
        calls.append((source_kind, on_loop, holds_projection_lock(vault_home.vault)))

    monkeypatch.setattr(_receipts(), "blank_notes", blank)
    assert _forget("vault-topic", "global").action == "deindexed"

    assert sorted(calls) == [("native", False, False), ("vault", False, False)]


def test_a_vault_forget_blanks_the_native_copy_too(vault_home):
    """A native note with the same key goes with the vault note, so its name goes too."""
    path = MemoryService().get_wiki_path("global", None, "vault-topic")
    path.write_text("# vault-topic\n", encoding="utf-8")
    notes = [("vault-topic", "global", None, "native"), ("vault-topic", "global", None, "vault")]
    _receipts().record("opened", terminal_id=TERMINAL, origin="local", notes=notes)

    assert _forget("vault-topic", "global").action == "deleted_and_deindexed"

    assert not path.exists()
    assert [n["key"] for n in vault_home.notes()] == ["", ""]


# -- forgetting: a note opened while it is forgotten -----------------------------------------


def _during_the_open(monkeypatch, action) -> None:
    """Run ``action`` after the note was read and before its receipt is written."""

    def count(self, memories):
        thread = threading.Thread(target=action)
        thread.start()
        thread.join()

    monkeypatch.setattr(MemoryService, "_increment_access_count", count)


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("key,scope", [("session-fact", "session"), ("vault-topic", "global")])
def test_a_note_forgotten_during_its_open_leaves_no_name(
    vault_home, monkeypatch, key, scope, remote
):
    def read():
        if remote:
            response = vault_home.open_remote(key, scope=scope)
            return response.status_code, response.json()
        return vault_home.open(key, scope)

    monkeypatch.setattr(MemoryService, "_increment_access_count", lambda *a: None)
    expected = read()
    scope_id = "parity-session" if scope == "session" else None
    actions = []
    _during_the_open(
        monkeypatch, lambda: actions.append(_forget(key, scope, scope_id=scope_id).action)
    )

    assert read() == expected
    assert actions in (["deleted"], ["deindexed"])
    assert vault_home.kinds() == ["opened", "opened"]
    assert [(n["key"], n["scope_id"]) for n in vault_home.notes()] == [("", None)] * 2


def _after_the_receipt(monkeypatch, action) -> None:
    original = _receipts().record

    def record(*args, **kwargs):
        original(*args, **kwargs)
        action()

    monkeypatch.setattr(_receipts(), "record", record)


def test_blanking_after_an_open_waits_for_one_lock_only(home, monkeypatch, caplog):
    expected = home.open()
    blocker = sqlite3.connect(home.db, isolation_level=None, check_same_thread=False)

    def forget_and_lock():
        MemoryService().get_wiki_path("global", None, "cobalt-rule").unlink()
        blocker.execute("begin immediate")

    _after_the_receipt(monkeypatch, forget_and_lock)
    opened = _lock_waits(monkeypatch)
    try:
        assert home.open() == expected
    finally:
        blocker.rollback()
        blocker.close()

    # The receipt, a look, and one try at the write lock; a forget would try for about 5 s.
    assert [asked["begins"] for asked in opened] == [
        ["BEGIN IMMEDIATE"],
        ["BEGIN"],
        ["BEGIN IMMEDIATE"],
    ]
    # Each asks 250 ms for its start, and its commit gets no more than what is left of it.
    assert all(asked["waits"][0] == 0.25 and sum(asked["waits"]) <= 0.5 for asked in opened)
    assert [m for m in caplog.messages if "usage receipt" in m] == [
        "A forgotten note's name may still be in the memory usage receipts: OperationalError"
    ]


def test_a_check_that_fails_leaves_the_reply_and_the_receipt(home, monkeypatch, caplog):
    expected = home.open()

    def fail(*args, **kwargs):
        raise RuntimeError("no path")

    _after_the_receipt(
        monkeypatch, lambda: monkeypatch.setattr(MemoryService, "get_wiki_path", fail)
    )

    assert home.open() == expected
    assert [n["key"] for n in home.notes()] == ["cobalt-rule"] * 2
    assert _receipts()._lost == 0
    assert [m for m in caplog.messages if "usage receipt" in m] == [
        "Could not check whether every note in the memory usage receipts still exists: RuntimeError"
    ]


# -- forgetting: the healer deletes note files itself ------------------------------------------


def _heal(issue_type: str, key: str, related_key: str | None = None):
    from cli_agent_orchestrator.services import wiki_healer
    from cli_agent_orchestrator.services.wiki_lint import _make_issue

    issue = _make_issue(
        issue_type=issue_type, key=key, related_key=related_key, scope_id="parity-project"
    )
    report = asyncio.run(
        wiki_healer.heal(
            [issue], scope="project", scope_id="parity-project", apply=True, svc=MemoryService()
        )
    )
    [action] = report.actions
    return action


@pytest.fixture
def heal_home(home, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import audit_log

    monkeypatch.setattr(audit_log, "MEMORY_BASE_DIR", tmp_path / "audit")
    home.open("project-fact")
    home.open("shared-name", "project")
    home.open("shared-name", "global")
    return home


def _orphan(key: str) -> Path:
    service = MemoryService()
    service._update_index("project", "parity-project", key, "", "", "", "", "remove")
    service._delete_metadata(key, "project", "parity-project")
    return service.get_wiki_path("project", "parity-project", key)


@pytest.mark.parametrize("gone", [False, True])
def test_healing_an_orphan_blanks_its_name(heal_home, gone):
    path = _orphan("project-fact")
    if gone:
        path.unlink()

    assert _heal("orphan_page", "project-fact").status == ("skipped" if gone else "applied")

    assert not path.exists()
    assert [n["key"] for n in heal_home.notes()] == ["", "shared-name", "shared-name"]


def test_healing_a_contradiction_blanks_only_the_loser(heal_home):
    heal_home.sql("update memory_metadata set updated_at = '2026-01-01' where key = 'shared-name'")

    action = _heal("contradiction", "shared-name", "project-fact")

    assert (action.status, action.key, action.related_key) == (
        "applied",
        "project-fact",
        "shared-name",
    )
    assert [(n["key"], n["scope"]) for n in heal_home.notes()] == [
        ("project-fact", "project"),
        ("", "project"),
        ("shared-name", "global"),
    ]


@pytest.mark.parametrize("broken", ["commit", "index", "unlink"])
def test_a_heal_that_fails_blanks_only_when_the_file_is_gone(heal_home, monkeypatch, broken):
    path = _orphan("project-fact")

    def fail(*args, **kwargs):
        raise RuntimeError("refused")

    if broken == "commit":
        original = MemoryService._get_db_session

        def session(self):
            opened = original(self)
            monkeypatch.setattr(opened, "commit", fail)
            return opened

        monkeypatch.setattr(MemoryService, "_get_db_session", session)
    elif broken == "index":
        monkeypatch.setattr(MemoryService, "_update_index", fail)
    else:
        monkeypatch.setattr(Path, "unlink", fail)

    assert _heal("orphan_page", "project-fact").status == "error"

    kept = broken == "unlink"
    assert path.exists() is kept
    assert heal_home.notes()[0]["key"] == ("project-fact" if kept else "")


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize(
    "scope,scope_id", [("global", None), ("project", "parity-project"), ("agent", "transformer")]
)
def test_quarantining_a_fixture_note_blanks_its_name(
    home, tmp_path, monkeypatch, enabled, scope, scope_id
):
    monkeypatch.setattr(memory_command, "MEMORY_BASE_DIR", home.base)
    topic = MemoryService(base_dir=home.base).get_wiki_path(scope, scope_id, "topic-x")
    topic.parent.mkdir(parents=True, exist_ok=True)
    topic.write_text("# topic-x\n\n## 2026-01-02T00:00:00Z\nalpha\n\nbeta\n", encoding="utf-8")
    for note in [("topic-x", scope, scope_id, "native"), ("topic-x", scope, scope_id, "vault")]:
        _receipts().record("opened", terminal_id=TERMINAL, origin="local", notes=[note])
    home.open()
    before = home.events()
    _switch(enabled)
    doctor = ["doctor", "--fixtures"]

    assert CliRunner().invoke(memory_command.memory, doctor).exit_code == 0
    assert [n["key"] for n in home.notes()] == ["topic-x", "topic-x", "cobalt-rule"]

    apply = [*doctor, "--apply", "--backup", str(tmp_path / "backup")]
    result = CliRunner().invoke(memory_command.memory, apply)
    assert result.exit_code == 0 and "moved=1" in result.output

    names = [(n["key"], n["scope_id"]) for n in home.notes()]
    assert names[0] == ("", None)
    assert [key for key, _scope_id in names[1:]] == ["topic-x", "cobalt-rule"]
    assert home.events() == before


def test_a_quarantine_that_fails_later_has_blanked_the_name(home, tmp_path, monkeypatch):
    monkeypatch.setattr(memory_command, "MEMORY_BASE_DIR", home.base)
    topic = MemoryService(base_dir=home.base).get_wiki_path("global", None, "topic-x")
    topic.write_text("# topic-x\n\n## 2026-01-02T00:00:00Z\nalpha\n\nbeta\n", encoding="utf-8")
    note = ("topic-x", "global", None, "native")
    _receipts().record("opened", terminal_id=TERMINAL, origin="local", notes=[note])

    def fail(*args, **kwargs):
        raise OSError("no space")

    monkeypatch.setattr(MemoryService, "_update_index", fail)
    apply = ["doctor", "--fixtures", "--apply", "--backup", str(tmp_path / "backup")]
    result = CliRunner().invoke(memory_command.memory, apply)

    assert isinstance(result.exception, OSError) and not topic.exists()
    assert [n["key"] for n in home.notes()] == [""]


# -- served: what a recall returned ------------------------------------------------------------


def _returned(reply: dict) -> list[tuple[str, str]]:
    return [(memory["key"], memory["scope"]) for memory in reply["memories"]]


def _named(home: Home) -> list[tuple[str, str]]:
    return [(note["key"], note["scope"]) for note in home.notes()]


def test_a_recall_writes_one_receipt_of_what_it_returned(home):
    reply = home.recall()

    assert reply["success"] is True and len(reply["memories"]) == 6
    [event] = home.events()
    mark = event.pop("query_mark")
    assert len(mark) == 16 and set(mark) <= set("0123456789abcdef")
    assert datetime.fromisoformat(event.pop("created_at"))
    assert event == {
        "id": 1,
        "kind": "recall_served",
        "terminal_id": TERMINAL,
        "origin": "local",
        "channel": None,
        "mode": "default",
        "detail": "full",
        "result_count": 6,
        "result_bytes": len(
            json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ),
        "outcome": "ok",
    }
    assert _named(home) == _returned(reply)
    assert [note["position"] for note in home.notes()] == [1, 2, 3, 4, 5, 6]
    assert {n["scope_id"] for n in home.notes() if n["scope"] == "project"} == {"parity-project"}


def test_a_recall_that_finds_nothing_is_recorded_too(home):
    reply = home.recall("zeppelin")
    response = home.recall_remote("zeppelin")

    assert reply == {"success": True, "memories": []} and response.json() == {"memories": []}
    assert [
        (e["kind"], e["origin"], e["result_count"], e["result_bytes"]) for e in home.events()
    ] == [
        ("recall_served", "local", 0, len('{"success":true,"memories":[]}')),
        ("recall_served", "remote", 0, len(response.content)),
    ]
    assert home.notes() == []


def test_a_remote_recall_is_stored_as_remote(home):
    response = home.recall_remote(limit=2, detail="snippet", search_mode="metadata")

    assert response.status_code == 200
    [event] = home.events()
    assert (event["kind"], event["origin"], event["terminal_id"]) == (
        "recall_served",
        "remote",
        TERMINAL,
    )
    assert (event["mode"], event["detail"], event["result_count"]) == ("metadata", "snippet", 2)
    assert event["result_bytes"] == len(response.content)
    assert _named(home) == _returned(response.json())


@pytest.mark.parametrize("detail,stored", [("full", "full"), ("snippet", "snippet"), ("?", "full")])
def test_the_receipt_names_the_detail_that_was_returned(home, detail, stored):
    home.recall(detail=detail)

    assert [event["detail"] for event in home.events()] == [stored]


@pytest.mark.parametrize("mode", [None, "metadata", "bm25", "hybrid"])
def test_the_receipt_names_the_search_mode_that_was_asked_for(home, mode):
    home.recall(search_mode=mode)

    assert [event["mode"] for event in home.events()] == [mode or "default"]


def test_a_later_detail_value_needs_no_schema_change(home):
    reply = {"success": True, "cards": []}
    asyncio.run(
        memory_gateway.record_served(
            MemoryService(),
            [],
            reply,
            dict(CONTEXT),
            origin="local",
            query="cobalt",
            mode=None,
            detail="card",
        )
    )

    assert [(e["kind"], e["detail"]) for e in home.events()] == [("recall_served", "card")]


def test_the_memory_managers_filtered_notes_are_not_in_the_receipt(home, monkeypatch):
    """The tool filters once more after the service, so the receipt must come after that."""
    from cli_agent_orchestrator.services.vault.reader import MEMORY_MANAGER_PROFILE

    original = MemoryService.recall

    async def unfiltered(self, **kwargs):
        return await original(self, **{**kwargs, "terminal_context": dict(CONTEXT)})

    monkeypatch.setattr(MemoryService, "recall", unfiltered)
    manager = {**CONTEXT, "agent_profile": MEMORY_MANAGER_PROFILE}
    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: dict(manager))

    reply = home.recall()

    assert len(reply["memories"]) == 5  # the agent note is gone
    assert [event["result_count"] for event in home.events()] == [5]
    assert _named(home) == _returned(reply)


def _marks(home: Home) -> list[str | None]:
    return [event["query_mark"] for event in home.events()]


def test_the_mark_repeats_for_one_terminal_only(home):
    for query in ("cobalt valve", "  Cobalt\n VALVE ", "cobalt pump"):
        home.recall_remote(query)
    home.recall_remote("cobalt valve", context={"terminal_id": OTHER_TERMINAL})
    home.recall("cobalt valve")

    first, same, another_query, another_terminal, local = _marks(home)
    assert first and first == same == local
    assert len({first, another_query, another_terminal}) == 3


@pytest.mark.parametrize("query", [None, "", " \n "])
def test_a_recall_without_a_query_has_no_mark(home, query):
    home.recall(query)

    assert home.kinds() == ["recall_served"] and _marks(home) == [None]


def test_without_a_terminal_there_is_no_mark(home, monkeypatch):
    """Nothing says that two such recalls came from the same caller."""
    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: None)
    home.recall()
    home.recall_remote(context={"terminal_id": "not-a-terminal"})

    assert [(e["terminal_id"], e["query_mark"]) for e in home.events()] == [(None, None)] * 2


def test_another_process_marks_the_same_query_differently(home):
    """The salt is made in memory by each process, so a saved mark can't be tested later."""

    def fresh_process():
        spec = importlib.util.spec_from_file_location("fresh_receipts", _receipts().__file__)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    for module in (fresh_process(), fresh_process(), _receipts()):
        for _ in range(2):
            module.record(
                "recall_served", terminal_id=TERMINAL, origin="local", notes=[], query="cobalt"
            )

    marks = _marks(home)
    assert all(marks) and marks[::2] == marks[1::2]
    assert len(set(marks)) == 3


@pytest.mark.parametrize("broken", [False, True])
def test_no_query_or_note_text_is_stored_or_logged(home, caplog, broken):
    planted = "Quokkamarker"
    path = MemoryService().get_wiki_path("global", None, "cobalt-rule")
    text = path.read_text(encoding="utf-8").replace("# cobalt-rule", "# Wombatmarker", 1)
    path.write_text(text + f"{planted} lives here.\n", encoding="utf-8")
    if broken:
        home.sql(f"drop table {NOTES}")
    caplog.set_level(logging.DEBUG)

    for detail in ("full", "snippet"):
        reply = home.recall(planted, detail=detail)
        assert "cobalt-rule" in [key for key, _scope in _returned(reply)]
        assert home.recall_remote(planted, detail=detail).status_code == 200

    assert home.kinds() == ([] if broken else ["recall_served"] * 4)
    written = json.dumps([home.events(), home.notes()]).lower()
    logged = [r.getMessage().lower() for r in caplog.records]
    private = ("wombat", "lives here", "parity-session", "parity-agent", str(home.base).lower())
    for word in (planted.lower(), "levels", "pump", *private):
        assert word not in written, word
    assert not [line for line in logged if planted.lower() in line or "wombat" in line]
    lines = [line for line in logged if "usage receipt" in line]
    assert lines == ["memory usage receipt not recorded: operationalerror"] * (4 if broken else 0)


def test_recalls_that_return_nothing_to_an_agent_write_nothing(home, monkeypatch):
    assert home.recall(search_mode="no-such-mode")["success"] is False
    assert home.recall_remote(record_access=False).status_code == 200
    with monkeypatch.context() as patch:
        patch.setattr(settings_service, "is_memory_enabled", lambda: False)
        assert home.recall()["disabled"] is True
        assert home.recall_remote().status_code == 404
    with monkeypatch.context() as patch:
        patch.setenv("CAO_MEMORY_API_URL", "http://owner.invalid")
        patch.setattr(memory_gateway, "_post", lambda path, body: {"memories": []})
        assert home.recall() == {"success": True, "memories": []}  # the owner writes it
    assert home.events() == []

    # The control: the same setup does record a real recall.
    home.recall()
    assert home.kinds() == ["recall_served"]


def test_a_locked_database_still_returns_the_recall_and_leaves_a_gap(home, monkeypatch):
    expected = home.recall()
    home.sql(f"delete from {NOTES}")
    home.sql(f"delete from {EVENTS}")
    blocker = sqlite3.connect(home.db, isolation_level=None)
    try:
        blocker.execute("begin immediate")
        opened = _lock_waits(monkeypatch)
        replies = [home.recall(), home.recall()]
    finally:
        blocker.rollback()
        blocker.close()

    assert replies == [expected, expected]
    # One 250 ms wait for each, far from SQLite's 5 s default, and no second try.
    assert [asked["waits"] for asked in opened] == [[0.25], [0.25]]
    assert [asked["begins"] for asked in opened] == [["BEGIN IMMEDIATE"]] * 2
    assert home.events() == []

    assert home.recall() == expected
    assert [(e["kind"], e["result_count"]) for e in home.events()] == [
        ("gap", 2),
        ("recall_served", 6),
    ]


@pytest.mark.parametrize("broken", ["_identity", "record"])
def test_a_broken_receipt_leaves_the_recall_unchanged(home, monkeypatch, broken):
    expected = home.recall()

    async def recall(self, **_kwargs):
        return found

    def fail(*args, **kwargs):
        raise RuntimeError("broken receipt")

    # The service uses ``_identity`` too, so give the tool a finished result.
    found = asyncio.run(MemoryService().recall(query="cobalt", terminal_context=dict(CONTEXT)))
    monkeypatch.setattr(MemoryService, "recall", recall)
    monkeypatch.setattr(_receipts() if broken == "record" else MemoryService, broken, fail)

    assert home.recall() == expected
    assert _receipts()._lost == 1


def _forget_during_the_recall(monkeypatch, action) -> None:
    """Run ``action`` after the notes were read and before the receipt is written."""
    original = MemoryService.recall

    async def recall(self, **kwargs):
        found = await original(self, **kwargs)
        action()
        return found

    monkeypatch.setattr(MemoryService, "recall", recall)


def test_a_note_forgotten_during_a_recall_leaves_no_name(home, monkeypatch):
    path = MemoryService().get_wiki_path("global", None, "cobalt-rule")
    _forget_during_the_recall(monkeypatch, path.unlink)
    reply = home.recall()

    returned = _returned(reply)
    assert ("cobalt-rule", "global") in returned
    assert _named(home) == [("" if key == "cobalt-rule" else key, scope) for key, scope in returned]
    assert [event["result_count"] for event in home.events()] == [6]


def _unlink_parity_notes() -> None:
    for key, scope, scope_id, *_rest in PARITY_NOTES:
        MemoryService().get_wiki_path(scope, scope_id, key).unlink()


def test_a_name_that_cannot_be_checked_does_not_keep_forgotten_names(home, monkeypatch, caplog):
    """CAO never makes a file name with a space, but a person can."""
    service = MemoryService()
    plain = service.get_wiki_path("global", None, "cobalt-rule")
    plain.with_name("with space.md").write_text(
        plain.read_text().replace("cobalt-rule", "with space")
    )
    service._update_index(
        "global",
        None,
        "with space",
        "feedback",
        "parity",
        "cobalt",
        "2026-03-01T00:00:00Z",
        "update",
    )
    _forget_during_the_recall(monkeypatch, _unlink_parity_notes)

    returned = _returned(home.recall())

    assert len(returned) == 7
    assert returned.index(("with space", "global")) < 6  # some notes come after it
    assert _named(home) == [("with space" if k == "with space" else "", s) for k, s in returned]
    assert [m for m in caplog.messages if "usage receipt" in m] == [
        "Could not check whether every note in the memory usage receipts still exists: ValueError"
    ]


def test_a_gone_note_without_a_receipt_does_not_hide_the_next_one(home):
    home.open()
    notes = [("no-such-note", "global", None, "native"), ("cobalt-rule", "global", None, "native")]

    assert _receipts().blank_notes(notes) == 1

    assert [n["key"] for n in home.notes()] == [""]


def test_several_failed_checks_log_one_line(home, caplog):
    bad = [(f"with space {n}", "global", None, "native") for n in range(3)]

    MemoryService()._blank_usage_receipts(*bad)

    assert [m for m in caplog.messages if "usage receipt" in m] == [
        "Could not check whether every note in the memory usage receipts still exists: ValueError"
    ]


def test_a_vault_check_that_fails_leaves_out_only_the_other_vault_notes(
    vault_home, monkeypatch, caplog
):
    """Each check of a vault note can wait about five seconds for the same lock."""
    original, asked = MemoryService._usage_note_exists, []

    def exists(self, key, scope, scope_id, source_kind):
        asked.append(key)
        if source_kind == "vault":
            raise sqlite3.OperationalError("database is locked")
        return original(self, key, scope, scope_id, source_kind)

    monkeypatch.setattr(MemoryService, "_usage_note_exists", exists)
    _unlink_parity_notes()
    notes = [
        ("with space", "global", None, "native"),  # fails too, but doesn't stop a vault check
        ("vault-topic", "global", None, "vault"),
        ("cobalt-rule", "global", None, "native"),
        ("vault-other", "global", None, "vault"),
        ("project-fact", "project", "parity-project", "native"),
    ]
    _receipts().record("recall_served", terminal_id=TERMINAL, origin="local", notes=notes)

    MemoryService()._blank_usage_receipts(*notes, attempts=1)

    assert asked == ["with space", "vault-topic", "cobalt-rule", "project-fact"]
    assert [n["key"] for n in vault_home.notes()] == [
        "with space",
        "vault-topic",
        "",
        "vault-other",
        "",
    ]
    [line] = [m for m in caplog.messages if "usage receipt" in m]
    assert line.endswith("still exists: ValueError, OperationalError")


def test_fifty_notes_forgotten_during_a_recall_go_in_one_write(home, monkeypatch):
    receipts = _receipts()
    service = MemoryService()
    path = service.get_wiki_path("global", None, "cobalt-rule")
    keys = [f"cobalt-{n:02}" for n in range(50)]
    found = asyncio.run(service.recall(query=None, scope="global", terminal_context=dict(CONTEXT)))
    [note] = [memory for memory in found if memory.key == "cobalt-rule"]
    for key in keys:
        path.with_name(f"{key}.md").write_text("# a note\n")
    many = [note.model_copy(update={"key": key}) for key in keys]

    async def recall(self, **_kwargs):
        for key in keys[:49]:
            path.with_name(f"{key}.md").unlink()
        return many

    transaction, writes = receipts._transaction, []

    def counted(*args, write=True, **kwargs):
        writes.append(write)
        return transaction(*args, write=write, **kwargs)

    monkeypatch.setattr(MemoryService, "recall", recall)
    monkeypatch.setattr(receipts, "_transaction", counted)
    home.recall(limit=50)

    assert [n["key"] for n in home.notes()] == [""] * 49 + ["cobalt-49"]
    assert writes == [True, False, True]  # the receipt, one look, one write for all names


def test_a_recall_checks_only_the_notes_its_receipt_names(home, monkeypatch):
    """A receipt names at most NOTES_PER_EVENT notes; checking the rest would only add time."""
    service = MemoryService()
    path = service.get_wiki_path("global", None, "cobalt-rule")
    keys = [f"cobalt-{n:02}" for n in range(60)]
    found = asyncio.run(service.recall(query=None, scope="global", terminal_context=dict(CONTEXT)))
    [note] = [memory for memory in found if memory.key == "cobalt-rule"]
    for key in keys:
        path.with_name(f"{key}.md").write_text("# a note\n")
    many = [note.model_copy(update={"key": key}) for key in keys]

    async def recall(self, **_kwargs):
        return many

    checked = []
    exists = MemoryService._usage_note_exists

    def counted(self, key, *args, **kwargs):
        checked.append(key)
        return exists(self, key, *args, **kwargs)

    monkeypatch.setattr(MemoryService, "recall", recall)
    monkeypatch.setattr(MemoryService, "_usage_note_exists", counted)
    home.recall(limit=60)

    assert _receipts().NOTES_PER_EVENT == 50
    assert checked == keys[:50]
    assert [n["key"] for n in home.notes()] == keys[:50]


def test_blanking_after_a_recall_asks_for_the_lock_once(home, monkeypatch, caplog):
    """Each forgotten note could ask for the lock, so a busy database is asked only once."""
    expected = home.recall()
    blocker = sqlite3.connect(home.db, isolation_level=None, check_same_thread=False)

    def forget_all_and_lock():
        _unlink_parity_notes()
        blocker.execute("begin immediate")

    _after_the_receipt(monkeypatch, forget_all_and_lock)
    opened = _lock_waits(monkeypatch)
    try:
        assert home.recall() == expected
    finally:
        blocker.rollback()
        blocker.close()

    # The receipt, one look and one try at the write lock for all names; six tries for six
    # notes would be 1.5 s.
    assert [asked["begins"] for asked in opened] == [
        ["BEGIN IMMEDIATE"],
        ["BEGIN"],
        ["BEGIN IMMEDIATE"],
    ]
    assert all(asked["waits"][0] == 0.25 and sum(asked["waits"]) <= 0.5 for asked in opened)
    assert [m for m in caplog.messages if "usage receipt" in m] == [
        "A forgotten note's name may still be in the memory usage receipts: OperationalError"
    ]


@pytest.mark.parametrize(
    "origin,limit", [("local", "MAX_NOTE_ROWS"), ("remote", "MAX_REMOTE_NOTE_ROWS")]
)
def test_the_sweep_also_limits_receipts_that_name_no_note(home, monkeypatch, origin, limit):
    """Empty recalls have no note rows, so the note total alone would let them pile up."""
    receipts = _receipts()
    monkeypatch.setattr(receipts, limit, 3)
    other = "remote" if origin == "local" else "local"
    for where in (other, origin, origin, origin, origin, origin, other):
        receipts.record("recall_served", terminal_id=TERMINAL, origin=where, notes=[])

    assert receipts.sweep() == 2
    assert [event["id"] for event in home.events()] == [1, 4, 5, 6, 7]
    assert receipts.sweep() == 0


@pytest.mark.parametrize("named,kept", [([2, 2, 0, 0, 0], [3, 4, 5]), ([0, 0, 2, 2, 0], [4, 5])])
def test_the_sweep_keeps_to_both_totals(home, monkeypatch, named, kept):
    """Receipts and note names can each be the one that is further over."""
    receipts = _receipts()
    monkeypatch.setattr(receipts, "MAX_NOTE_ROWS", 3)
    for count in named:
        notes = [(f"note-{n}", "global", None, "native") for n in range(count)]
        receipts.record("recall_served", terminal_id=TERMINAL, origin="local", notes=notes)

    receipts.sweep()

    assert [event["id"] for event in home.events()] == kept


def test_a_recall_receipt_changes_no_note_and_no_counter(home):
    def counters():
        with closing_transaction(sqlite3.connect(home.db)) as connection:
            return connection.execute(
                "select key, scope, access_count from memory_metadata order by key, scope"
            ).fetchall()

    before = home.digest()
    _switch(False)
    home.recall()
    off = counters()
    home.sql("update memory_metadata set access_count = 0, last_accessed_at = null")
    _switch(True)
    home.recall()

    assert home.kinds() == ["recall_served"]
    assert counters() == off
    assert home.digest() == before


# -- the notes themselves ----------------------------------------------------------------


def test_the_memory_folder_is_byte_identical_after_open_gap_and_sweep(home, monkeypatch):
    before = home.digest()
    assert len(before) >= 7

    home.open()
    home.open_remote("project-fact")
    home.sql(f"alter table {NOTES} rename to hidden")
    home.open("agent-fact")
    home.sql(f"alter table hidden rename to {NOTES}")
    home.open("session-fact")
    assert home.kinds() == ["opened", "opened", "gap", "opened"]
    _age(home, 1, days=91)
    assert _receipts().sweep() == 1
    monkeypatch.setattr(_receipts(), "MAX_REMOTE_NOTE_ROWS", 0)
    assert _receipts().sweep() == 1
    assert home.kinds() == ["gap", "opened"]

    assert home.digest() == before


def test_a_receipt_adds_no_access_count_and_no_journal_event(home):
    def counts():
        with closing_transaction(sqlite3.connect(home.db)) as connection:
            journal = connection.execute(
                "select count(*) from sqlite_master where name = 'cao_events'"
            ).fetchone()[0]
            return (
                connection.execute(
                    "select access_count from memory_metadata where key = 'cobalt-rule'"
                ).fetchone()[0],
                journal,
            )

    _switch(False)
    home.open()
    off = counts()
    home.sql("update memory_metadata set access_count = 0, last_accessed_at = null")
    _switch(True)
    home.open()

    assert counts() == off == (1, 0)
    assert home.kinds() == ["opened"]


#: Every place that may use the receipt module. Recall, injection, ranking, expiry and the
#: dream are absent on purpose: what an agent opened must not change what it is given.
IMPORTERS = {
    ("services/memory_gateway.py", "_write_receipt"),
    ("services/memory_service.py", "_blank_usage_receipts"),
    ("services/memory_doctor.py", "_opened_notes"),
    ("api/main.py", "sweep_events_daily"),
}


def test_only_the_listed_functions_import_the_receipt_module():
    root = Path(cli_agent_orchestrator.__file__).parent
    found = set()

    def walk(node, module, function):
        for child in ast.iter_child_nodes(node):
            inside = function
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inside = child.name
            names = []
            if isinstance(child, ast.Import):
                names = [alias.name for alias in child.names]
            elif isinstance(child, ast.ImportFrom):
                names = [f"{child.module}.{alias.name}" for alias in child.names]
                names.append(str(child.module))
            if any("memory_usage_receipt" in name.split(".") for name in names):
                found.add((module, inside))
            walk(child, module, inside)

    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "memory_usage_receipt" in source:
            walk(ast.parse(source), path.relative_to(root).as_posix(), "<module>")

    assert found == IMPORTERS


def test_the_receipt_module_names_only_its_own_tables():
    source = Path(_receipts().__file__).read_text(encoding="utf-8")
    tables = {table.name for table in database.Base.metadata.sorted_tables}

    assert {name for name in tables if name in source} == {EVENTS, NOTES}
    for forbidden in ("MemoryService", "MEMORY_BASE_DIR", "unlink", "open("):
        assert forbidden not in source


# -- the switch is off by default ------------------------------------------------------------


@pytest.mark.parametrize("value", [None, False, "true", 1, "on"])
def test_switched_off_output_and_connections_match_the_commit_before_receipts(
    tmp_path, monkeypatch, value
):
    """Byte for byte, against output captured on 71cbf2f4 before this feature existed."""
    if value is not None:
        _switch(value)
    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "state.db")

    def refuse(*args, **kwargs):
        raise AssertionError("a receipt was attempted with the switch off")

    receipts = _receipts()
    monkeypatch.setattr(receipts, "record", refuse)
    monkeypatch.setattr(receipts, "count_lost", refuse)
    monkeypatch.setattr(memory_gateway, "record_opened", refuse)
    expected = json.loads(
        (Path(__file__).parents[1] / "fixtures" / "usage_receipt_parity_base.json").read_text()
    )

    assert collect(tmp_path) == expected

    with closing_transaction(sqlite3.connect(tmp_path / "state.db")) as connection:
        for table in (EVENTS, NOTES):
            assert connection.execute(f"select count(*) from {table}").fetchone() == (0,)


def test_switched_on_the_output_is_the_same_and_only_receipts_connect_once_more(
    tmp_path, monkeypatch
):
    _switch(True)
    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "state.db")
    expected = json.loads(
        (Path(__file__).parents[1] / "fixtures" / "usage_receipt_parity_base.json").read_text()
    )

    found = collect(tmp_path)

    assert {k: v["output"] for k, v in found.items()} == {
        k: v["output"] for k, v in expected.items()
    }
    assert {k for k in found if found[k]["connections"] != expected[k]["connections"]} == {
        "get",
        "get_history",
        "get_clipped",
        "recall",
        "recall_snippet",
        "route_get",
        "route_recall",
    }
    with closing_transaction(sqlite3.connect(tmp_path / "state.db")) as connection:
        assert connection.execute(
            f"select kind, count(*) from {EVENTS} group by kind order by kind"
        ).fetchall() == [("opened", 4), ("recall_served", 3)]
