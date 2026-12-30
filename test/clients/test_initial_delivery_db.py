"""Durable ``initial_delivery`` outcome on the terminals table (PR #566, round 9)."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as db_mod
from cli_agent_orchestrator.services import terminal_service


@pytest.fixture
def real_db(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'terminals.db'}", connect_args={"check_same_thread": False}
    )
    db_mod.Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(
        db_mod, "SessionLocal", sessionmaker(autocommit=False, autoflush=False, bind=engine)
    )
    try:
        yield engine
    finally:
        engine.dispose()


def _create(terminal_id, **kwargs):
    return db_mod.create_terminal(terminal_id, "cao-s", f"w-{terminal_id}", "kiro_cli", **kwargs)


def _set_raw(terminal_id, raw):
    with db_mod.SessionLocal() as db:
        db.query(db_mod.TerminalModel).filter_by(id=terminal_id).update(
            {"initial_delivery_json": raw}
        )
        db.commit()


class TestInitialDeliveryColumn:
    def test_round_trips_through_create_and_metadata(self, real_db):
        created = _create("pend", initial_delivery={"state": "pending"})
        assert created["initial_delivery"] == {"state": "pending"}
        assert db_mod.get_terminal_metadata("pend")["initial_delivery"] == {"state": "pending"}

    def test_absent_by_default(self, real_db):
        created = _create("plain")
        assert created["initial_delivery"] is None
        assert db_mod.get_terminal_metadata("plain")["initial_delivery"] is None

    def test_update_settles_a_pending_row(self, real_db):
        _create("pend", initial_delivery={"state": "pending"})
        assert db_mod.update_terminal_initial_delivery(
            "pend", {"state": "delivered"}, only_if_pending=True
        )
        assert db_mod.get_terminal_metadata("pend")["initial_delivery"] == {"state": "delivered"}

    def test_conditional_update_does_not_rewrite_a_settled_or_absent_outcome(self, real_db):
        _create("done", initial_delivery={"state": "delivered"})
        _create("plain")
        failed = {"state": "failed", "kind": "interrupted"}
        assert (
            db_mod.update_terminal_initial_delivery("done", failed, only_if_pending=True) is False
        )
        assert (
            db_mod.update_terminal_initial_delivery("plain", failed, only_if_pending=True) is False
        )
        assert db_mod.update_terminal_initial_delivery("ghost", failed) is False
        assert db_mod.get_terminal_metadata("done")["initial_delivery"] == {"state": "delivered"}
        assert db_mod.get_terminal_metadata("plain")["initial_delivery"] is None

    @pytest.mark.parametrize("raw", ["{bad json", "", "null", '"text"', "[1]", "0"])
    def test_a_stored_record_that_is_not_an_object_reads_as_damaged(self, real_db, raw):
        """None is SQL NULL only: no initial message was accepted."""
        _create("bad", initial_delivery={"state": "pending"})
        _set_raw("bad", raw)
        assert (
            db_mod.get_terminal_metadata("bad")["initial_delivery"]
            == db_mod.DAMAGED_INITIAL_DELIVERY
        )

    def test_a_repair_keeps_an_outcome_stored_after_its_read(self, real_db, monkeypatch):
        _create("bad", initial_delivery={"state": "pending"})
        _set_raw("bad", "{bad json")
        decode = db_mod._decode_initial_delivery

        def another_writer_is_faster(raw):
            _set_raw("bad", '{"state": "delivered"}')
            return decode(raw)

        with monkeypatch.context() as patch:
            patch.setattr(db_mod, "_decode_initial_delivery", another_writer_is_faster)
            repaired = db_mod.repair_damaged_initial_delivery("bad", {"state": "failed"})
        assert db_mod.get_terminal_metadata("bad")["initial_delivery"] == {"state": "delivered"}
        assert repaired is False

    def test_a_repair_replaces_only_a_damaged_record(self, real_db):
        _create("bad", initial_delivery={"state": "pending"})
        _set_raw("bad", "null")
        _create("done", initial_delivery={"state": "delivered"})
        _create("plain")
        failed = {"state": "failed", "kind": "interrupted"}
        results = [
            db_mod.repair_damaged_initial_delivery(terminal_id, failed)
            for terminal_id in ("bad", "bad", "done", "plain", "ghost")
        ]
        assert results == [True, False, False, False, False]
        assert db_mod.get_terminal_metadata("bad")["initial_delivery"] == failed
        assert db_mod.get_terminal_metadata("done")["initial_delivery"] == {"state": "delivered"}
        assert db_mod.get_terminal_metadata("plain")["initial_delivery"] is None

    def test_lists_only_pending_rows(self, real_db):
        _create("a", initial_delivery={"state": "pending"})
        _create("b", initial_delivery={"state": "delivered"})
        _create("c", initial_delivery={"state": "failed", "kind": "task_not_started"})
        _create("d")
        assert db_mod.list_pending_initial_delivery_terminal_ids() == ["a"]


def _before_each_settling_write(engine, action):
    """Run ``action`` when a writer is about to send its UPDATE, after any read it made."""

    @event.listens_for(engine, "before_cursor_execute")
    def _hook(_conn, _cursor, statement, *_rest):
        if statement.startswith("UPDATE terminals"):
            action()


def _store(engine, terminal_id, record):
    """Store ``record`` as it is; bytes in a tuple become TEXT that may not be valid UTF-8."""
    value = "CAST(? AS TEXT)" if isinstance(record, tuple) else "?"
    params = (record[0] if isinstance(record, tuple) else record, terminal_id)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            f"UPDATE terminals SET initial_delivery = {value} WHERE id = ?", params
        )


LAST_KEY_PENDING = '{"state":"delivered","state":"pending"}'
LAST_KEY_DELIVERED = '{"state":"pending","state":"delivered"}'
PENDING_WITH_NAN = '{"state":"pending","x":NaN}'

STORED_RECORDS = [
    None,
    '{"state": "pending"}',
    '{"kind":null,"state":"pending"}',
    '{"\\u0073tate": "\\u0070ending"}',
    '{"state": "delivered"}',
    '{"state": "failed", "message": "{\\"state\\": \\"pending\\"}"}',
    '{"state": ["pending"]}',
    '{"state": null}',
    "{}",
    LAST_KEY_PENDING,
    LAST_KEY_DELIVERED,
    PENDING_WITH_NAN,
    '{"state": "pending", "x": Infinity}',
    '{"state": "delivered", "x": NaN}',
    '{"state": "pending", "x": ' + "9" * 5000 + "}",
    '{"state": "pending", "x": ' + "[" * 100_000 + "]" * 100_000 + "}",
    '{"state": "pending"}\0junk',
    '\ufeff{"state": "pending"}',
    "{'state': 'pending'}",
    '{"state": "pending"',
    '["pending"]',
    '"pending"',
    "null",
    "NaN",
    "0",
    "",
    b'{"state": "pending"}',
    b"",
    (b'{"state": "pending", "x": "\xff"}',),
]


def _stored(engine):
    with engine.connect() as conn:
        return conn.exec_driver_sql("SELECT initial_delivery FROM terminals").scalar_one()


class TestTheDecoderDecides:
    @pytest.mark.parametrize("record", [LAST_KEY_PENDING, PENDING_WITH_NAN])
    def test_a_record_that_sqlite_reads_otherwise_is_pending(self, real_db, caplog, record):
        _create("odd", initial_delivery={"state": "pending"})
        _store(real_db, "odd", record)

        assert db_mod.list_pending_initial_delivery_terminal_ids() == ["odd"]
        assert db_mod.update_terminal_initial_delivery(
            "odd", {"state": "delivered"}, only_if_pending=True
        )
        assert _stored(real_db) == '{"state": "delivered"}'
        assert caplog.messages == []

    def test_a_record_whose_last_state_is_settled_is_kept(self, real_db):
        _create("odd", initial_delivery={"state": "pending"})
        _store(real_db, "odd", LAST_KEY_DELIVERED)

        assert db_mod.list_pending_initial_delivery_terminal_ids() == []
        assert not db_mod.update_terminal_initial_delivery(
            "odd", {"state": "failed"}, only_if_pending=True
        )
        assert _stored(real_db) == LAST_KEY_DELIVERED

    def test_the_lists_and_the_update_agree_with_it_on_every_record(self, real_db):
        expected, actual = {}, {}
        for number, record in enumerate(STORED_RECORDS):
            terminal_id = f"t{number}"
            _create(terminal_id)
            _store(real_db, terminal_id, record)
            # Text that is not UTF-8 never becomes a str; its bytes are damaged as well.
            decoded = db_mod._decode_initial_delivery(
                record[0] if isinstance(record, tuple) else record
            )
            damaged = decoded == db_mod.DAMAGED_INITIAL_DELIVERY
            pending = isinstance(decoded, dict) and decoded.get("state") == "pending"
            expected[terminal_id] = (pending, damaged, pending or damaged)
        assert {(True, False, True), (False, True, True), (False, False, False)} == set(
            expected.values()
        )

        listed_pending = db_mod.list_pending_initial_delivery_terminal_ids()
        listed_damaged = db_mod.list_damaged_initial_delivery_terminal_ids()
        for terminal_id in expected:
            settled = db_mod.update_terminal_initial_delivery(
                terminal_id, {"state": "failed"}, only_if_pending=True
            )
            actual[terminal_id] = (
                terminal_id in listed_pending,
                terminal_id in listed_damaged,
                settled,
            )

        assert actual == expected


class TestUnserializableOutcome:
    @pytest.mark.parametrize(
        "terminal_id, only_if_pending", [("ghost", True), ("ghost", False), ("done", True)]
    )
    def test_it_raises_only_for_a_row_that_would_be_written(
        self, real_db, terminal_id, only_if_pending
    ):
        _create("done", initial_delivery={"state": "delivered"})
        _create("pend", initial_delivery={"state": "pending"})
        bad = {"state": object()}

        assert (
            db_mod.update_terminal_initial_delivery(
                terminal_id, bad, only_if_pending=only_if_pending
            )
            is False
        )
        with pytest.raises(TypeError):
            db_mod.update_terminal_initial_delivery("pend", bad, only_if_pending=only_if_pending)
        assert db_mod.get_terminal_metadata("pend")["initial_delivery"] == {"state": "pending"}


class TestUnreadableRecordIsLogged:
    @pytest.mark.parametrize("damaged_during_the_write", [False, True])
    @pytest.mark.parametrize(
        "record",
        [
            '{"state": "pending", "secret text',
            '["pending"]',
            "",
            (b"\xff",),
        ],
    )
    def test_one_warning_names_the_terminal(
        self, real_db, caplog, record, damaged_during_the_write
    ):
        """A record that is not an object is replaced (#2125), also when the damage came after the read."""
        _create("odd", initial_delivery={"state": "pending"})
        _create("done", initial_delivery={"state": "delivered"})
        _create("plain")
        settle = terminal_service._persist_initial_delivery
        for ordinary in ("done", "plain", "ghost"):
            assert settle(ordinary, "failed", kind="interrupted") is False
        assert caplog.messages == []

        if damaged_during_the_write:
            pending = [record]
            _before_each_settling_write(
                real_db, lambda: pending and _store(real_db, "odd", pending.pop())
            )
        else:
            _store(real_db, "odd", record)

        assert settle("odd", "failed", kind="interrupted") is True
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        assert "terminal odd " in caplog.text
        assert "secret text" not in caplog.text


class TestConditionalUpdateIsOneStep:
    @pytest.mark.parametrize(
        "stored",
        [
            '{"state": "pending"}',
            '{"kind":null,"state":"pending"}',
            LAST_KEY_PENDING,
            PENDING_WITH_NAN,
        ],
    )
    def test_two_writers_at_once_settle_the_row_once(self, real_db, stored):
        _create("pend", initial_delivery={"state": "pending"})
        _store(real_db, "pend", stored)
        _before_each_settling_write(real_db, threading.Barrier(2, timeout=10).wait)

        with ThreadPoolExecutor(2) as pool:
            settle = terminal_service._persist_initial_delivery
            results = {
                "delivered": pool.submit(settle, "pend", "delivered"),
                "failed": pool.submit(settle, "pend", "failed", kind="interrupted"),
            }
            won = [state for state, result in results.items() if result.result()]

        assert len(won) == 1
        assert db_mod.get_terminal_metadata("pend")["initial_delivery"]["state"] == won[0]

    @pytest.mark.parametrize("damage", ["{bad json", "null", b'{"state": "x"}', (b"\xff",)])
    def test_an_outcome_stored_over_a_damaged_record_is_kept(self, real_db, damage):
        """Both writers read the damage; the one that writes second must not overwrite."""
        _create("bad", initial_delivery={"state": "pending"})
        _store(real_db, "bad", damage)
        first = ['{"state": "delivered"}']
        _before_each_settling_write(real_db, lambda: first and _store(real_db, "bad", first.pop()))

        settle = terminal_service._persist_initial_delivery
        assert settle("bad", "failed", kind="interrupted") is False
        assert db_mod.get_terminal_metadata("bad")["initial_delivery"] == {"state": "delivered"}

    @pytest.mark.parametrize(
        "competing",
        [
            '{"state": "delivered"}',
            LAST_KEY_DELIVERED,
            '{"state": "failed", "message": "{\\"state\\": \\"pending\\"}"}',
            '{"state": ["pending"]}',
            None,
        ],
    )
    def test_a_record_that_stopped_being_pending_is_kept(self, real_db, tmp_path, competing):
        """The competing write lands after any check and before this writer's UPDATE."""
        _create("pend", initial_delivery={"state": "pending"})

        def _compete():
            conn = sqlite3.connect(tmp_path / "terminals.db")
            with conn:
                conn.execute("UPDATE terminals SET initial_delivery = ?", (competing,))
            conn.close()

        _before_each_settling_write(real_db, _compete)

        failed = {"state": "failed", "kind": "interrupted"}
        assert (
            db_mod.update_terminal_initial_delivery("pend", failed, only_if_pending=True) is False
        )
        with real_db.connect() as conn:
            stored = conn.exec_driver_sql("SELECT initial_delivery FROM terminals").scalar_one()
        assert stored == competing

    @pytest.mark.parametrize(
        "read, changed_to",
        [
            pytest.param("{bad json", '{"state": "pending"}', id="damaged-repaired"),
            pytest.param('{"state": "pending"}', PENDING_WITH_NAN, id="pending-other-bytes"),
            pytest.param('{"state": "pending"}', '["pending"]', id="pending-damaged"),
            pytest.param("{bad json", "null", id="damaged-other-damage"),
        ],
    )
    def test_an_outcome_lands_when_the_record_is_still_unsettled(self, real_db, read, changed_to):
        """The change lands between this writer's read and its UPDATE."""
        _create("pend", initial_delivery={"state": "pending"})
        _store(real_db, "pend", read)
        change = [changed_to]
        _before_each_settling_write(
            real_db, lambda: change and _store(real_db, "pend", change.pop())
        )

        settled = terminal_service._persist_initial_delivery("pend", "delivered")
        assert _stored(real_db) == '{"state": "delivered"}'
        assert settled is True
        assert change == []

    def test_two_writers_that_both_retry_settle_the_row_once(self, real_db, tmp_path):
        """A repair lands after both reads, so both first attempts miss."""
        _create("bad", initial_delivery={"state": "pending"})
        _store(real_db, "bad", "{bad json")
        repairs = ['{"state": "pending"}']

        def _repair_once():
            if repairs:
                # A plain connection: this write must not wait at the barrier.
                conn = sqlite3.connect(tmp_path / "terminals.db")
                with conn:
                    conn.execute("UPDATE terminals SET initial_delivery = ?", (repairs.pop(),))
                conn.close()

        barrier = threading.Barrier(2, action=_repair_once, timeout=10)
        _before_each_settling_write(real_db, barrier.wait)

        with ThreadPoolExecutor(2) as pool:
            settle = terminal_service._persist_initial_delivery
            results = {
                "delivered": pool.submit(settle, "bad", "delivered"),
                "failed": pool.submit(settle, "bad", "failed", kind="interrupted"),
            }
            won = [state for state, result in results.items() if result.result()]

        assert len(won) == 1
        assert db_mod.get_terminal_metadata("bad")["initial_delivery"]["state"] == won[0]

    def test_an_outcome_stored_before_the_retry_is_kept(self, real_db, monkeypatch):
        """The first attempt misses a repair, and another writer settles before the second."""
        _create("bad", initial_delivery={"state": "pending"})
        _store(real_db, "bad", "{bad json")
        replace = db_mod._replace_unchanged_initial_delivery
        changes = ['{"state": "pending"}', '{"state": "delivered"}']

        def _slower(*args):
            _store(real_db, "bad", changes.pop(0))
            return replace(*args)

        monkeypatch.setattr(db_mod, "_replace_unchanged_initial_delivery", _slower)
        settle = terminal_service._persist_initial_delivery
        assert settle("bad", "failed", kind="interrupted") is False
        assert _stored(real_db) == '{"state": "delivered"}'
        assert changes == []

    def test_a_record_that_keeps_changing_is_given_up_with_one_warning(
        self, real_db, monkeypatch, caplog
    ):
        _create("pend", initial_delivery={"state": "pending"})
        replace = db_mod._replace_unchanged_initial_delivery
        attempts = []

        def _slower(*args):
            attempts.append(args)
            _store(real_db, "pend", '{"state": "pending", "n": %d}' % len(attempts))
            return replace(*args)

        monkeypatch.setattr(db_mod, "_replace_unchanged_initial_delivery", _slower)
        assert terminal_service._persist_initial_delivery("pend", "delivered") is False
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        assert "terminal pend not updated" in caplog.text
        assert len(attempts) == db_mod._SETTLE_INITIAL_DELIVERY_ATTEMPTS
        assert _stored(real_db) == '{"state": "pending", "n": %d}' % len(attempts)


class TestMigrationAddsTheColumn:
    def test_existing_database_gains_initial_delivery_idempotently(self, tmp_path, monkeypatch):
        from cli_agent_orchestrator import constants

        db_file = tmp_path / "old.db"
        conn = sqlite3.connect(str(db_file))
        conn.execute(
            "CREATE TABLE terminals (id TEXT PRIMARY KEY, tmux_session TEXT, tmux_window TEXT, "
            "provider TEXT, agent_profile TEXT, last_active DATETIME)"
        )
        conn.commit()
        conn.close()
        monkeypatch.setattr(constants, "DATABASE_FILE", db_file)

        db_mod._migrate_terminals_schema()
        db_mod._migrate_terminals_schema()  # second run must be a no-op

        conn = sqlite3.connect(str(db_file))
        columns = {row[1] for row in conn.execute("PRAGMA table_info(terminals)")}
        conn.close()
        assert "initial_delivery" in columns
        assert "deferred_init_failure" in columns
