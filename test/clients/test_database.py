"""Tests for the database client."""

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as db_mod
from cli_agent_orchestrator.clients.database import (
    Base,
    IdempotencyKeyModel,
    InboxModel,
    MemoryMetadataModel,
    TerminalModel,
    count_runtime_allocated_terminals,
    create_flow,
    create_inbox_message,
    create_terminal,
    delete_flow,
    delete_idempotency_key,
    delete_terminal,
    delete_terminals_by_session,
    fail_orphaned_pending_messages,
    get_flow,
    get_idempotency_record,
    get_inbox_messages,
    get_pending_messages,
    get_terminal_group,
    get_terminal_metadata,
    init_db,
    list_flows,
    list_pending_receiver_ids_by_provider,
    list_pending_receiver_ids_older_than,
    list_siblings_by_group_prefix,
    list_terminals_by_session,
    list_terminals_in_sessions,
    update_flow_enabled,
    update_flow_run_times,
    update_last_active,
    update_message_status,
    update_terminal_deferred_init_failure,
    update_terminal_deferred_init_runtime_reclaimed,
    update_terminal_group,
    update_terminal_metadata,
    update_terminal_shell_command,
)
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.mark.parametrize("deletion", ["single", "bulk", "session"])
def test_terminal_row_deletion_releases_linked_tasks_once(test_db, monkeypatch, deletion):
    from cli_agent_orchestrator.services import settings_service, task_service

    monkeypatch.setattr(db_mod, "SessionLocal", test_db)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    calls = []
    monkeypatch.setattr(
        task_service, "terminal_ended", lambda terminal_id: calls.append(terminal_id)
    )
    with test_db() as session:
        session.add(
            TerminalModel(
                id="worker", tmux_session="session", tmux_window="window", provider="kiro_cli"
            )
        )
        session.commit()
    if deletion == "single":
        assert db_mod.delete_terminal("worker", end_reason="deleted")
        assert not db_mod.delete_terminal("worker", end_reason="deleted")
    elif deletion == "bulk":
        assert db_mod.delete_terminals_by_ids(["worker"], end_reason="deleted") == 1
        assert db_mod.delete_terminals_by_ids(["worker"], end_reason="deleted") == 0
    else:
        assert db_mod.delete_terminals_by_session("session", end_reason="deleted") == 1
        assert db_mod.delete_terminals_by_session("session", end_reason="deleted") == 0
    assert calls == ["worker"]


def test_terminal_id_in_use_documents_nonexpiring_briefing_audit():
    doc = db_mod.terminal_id_in_use.__doc__
    assert "memory_briefing_records" in doc
    assert "no retention" in doc
    assert "other two reads" not in doc


@pytest.fixture
def test_db():
    """Create an in-memory test database."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)
    yield TestSession
    engine.dispose()


class TestTerminalOperations:
    """Tests for terminal database operations."""

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_create_terminal(self, mock_session_class):
        """Test creating a terminal record."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session_class.return_value = mock_session

        result = create_terminal("test123", "cao-session", "window-0", "kiro_cli", "developer")

        assert result["id"] == "test123"
        mock_session.add.assert_called_once()
        mock_session.commit.assert_called_once()

    def test_runtime_capacity_excludes_reclaimed_deferred_tombstone(self, test_db):
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal("live0001", "cao-live", "w-live", "kimi_cli")
            create_terminal("dead0001", "cao-dead", "w-dead", "kimi_cli")
            assert count_runtime_allocated_terminals() == 2

            assert update_terminal_deferred_init_runtime_reclaimed("dead0001", True)

            assert count_runtime_allocated_terminals() == 1

    def test_terminal_exists_is_true_only_for_a_terminal_row(self, test_db):
        # The AG-UI ambient stream asks this before announcing a sender as a
        # subagent; labels such as "operator" and "supervisor" are not terminals.
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal("live0001", "cao-live", "w-live", "kimi_cli")
            assert db_mod.terminal_exists("live0001") is True
            assert db_mod.terminal_exists("operator") is False
            assert db_mod.terminal_exists("supervisor") is False
            assert db_mod.terminal_exists("") is False

    def test_get_terminal_label_names_only_a_terminal_row(self, test_db):
        # The AG-UI ambient stream names a terminal it first meets mid-replay
        # from this, instead of the generic "terminal".
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal("live0001", "cao-live", "w-live", "kimi_cli", agent_profile="developer")
            assert db_mod.get_terminal_label("live0001") == {
                "agent_profile": "developer",
                "provider": "kimi_cli",
            }
            assert db_mod.get_terminal_label("operator") is None
            assert db_mod.get_terminal_label("") is None

    def test_session_incarnation_backfill_is_atomic_when_any_row_is_missing(self, test_db):
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal("live0001", "cao-live", "w-live", "kimi_cli")

            assert (
                db_mod.update_terminals_session_incarnation(["live0001", "missing1"], "inc-current")
                is False
            )
            assert get_terminal_metadata("live0001")["session_incarnation_id"] is None

            assert db_mod.update_terminals_session_incarnation(["live0001"], "inc-current") is True
            assert get_terminal_metadata("live0001")["session_incarnation_id"] == "inc-current"

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_get_terminal_metadata_found(self, mock_session_class):
        """Test getting terminal metadata that exists."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_terminal.id = "test123"
        mock_terminal.tmux_session = "cao-session"
        mock_terminal.tmux_window = "window-0"
        mock_terminal.provider = "kiro_cli"
        mock_terminal.agent_profile = "developer"
        mock_terminal.working_directory = "/workspace/project"
        mock_terminal.allowed_tools = None
        mock_terminal.group = None
        mock_terminal.metadata_json = None
        mock_terminal.last_active = datetime.now()

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = get_terminal_metadata("test123")

        assert result is not None
        assert result["id"] == "test123"
        assert result["group"] is None
        assert result["metadata"] is None
        assert result["working_directory"] == "/workspace/project"

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_get_terminal_metadata_not_found(self, mock_session_class):
        """Test getting terminal metadata that doesn't exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = get_terminal_metadata("nonexistent")

        assert result is None

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_last_active(self, mock_session_class):
        """Test updating last active timestamp."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        update_last_active("test123")

        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_terminal_shell_command(self, mock_session_class):
        """Test updating shell_command baseline for a terminal."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_terminal_shell_command("test123", "bash")

        assert result is True
        assert mock_terminal.shell_command == "bash"
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_terminal_shell_command_not_found(self, mock_session_class):
        """Test updating shell_command for a terminal that doesn't exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_terminal_shell_command("nonexistent", "bash")

        assert result is False

    @patch("cli_agent_orchestrator.clients.database._finalize_launch_records_best_effort")
    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_delete_terminal(self, mock_session_class, mock_finalize):
        """Test deleting a terminal.

        ``_finalize_launch_records_best_effort`` (issue #1082) is mocked out: it
        runs its own separate SessionLocal() + commit() AFTER this one, which
        would otherwise double the commit count this test pins. Its own
        behavior is covered in test/clients/test_launch_record.py and
        test/services/test_launch_record_integration.py.
        """
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.delete.return_value = 1
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = delete_terminal("test123", end_reason="deleted")

        assert result is True
        mock_session.commit.assert_called_once()
        mock_finalize.assert_called_once_with(["test123"], "deleted")

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_delete_terminal_not_found(self, mock_session_class):
        """Test deleting a terminal that doesn't exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.delete.return_value = 0
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = delete_terminal("nonexistent", end_reason="deleted")

        assert result is False

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_list_terminals_by_session(self, mock_session_class):
        """Test listing terminals by session."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_terminal.id = "test123"
        mock_terminal.tmux_session = "cao-session"
        mock_terminal.tmux_window = "window-0"
        mock_terminal.provider = "kiro_cli"
        mock_terminal.agent_profile = "developer"
        mock_terminal.working_directory = "/workspace/project"
        mock_terminal.deferred_init_failure_json = None
        mock_terminal.last_active = datetime.now()

        mock_query = MagicMock()
        # The listing outer-joins the #1225 keep table and reads (row, kept_until) pairs.
        selection = mock_query.filter.return_value.order_by.return_value
        selection.outerjoin.return_value.add_columns.return_value.all.return_value = [
            (mock_terminal, None)
        ]
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = list_terminals_by_session("cao-session")

        assert len(result) == 1
        assert result[0]["id"] == "test123"
        assert result[0]["working_directory"] == "/workspace/project"

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_list_pending_receiver_ids_by_provider(self, mock_session_class):
        """Test listing pending receivers for a specific provider."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.join.return_value.filter.return_value.distinct.return_value.all.return_value = [
            ("receiver-1",),
            ("receiver-2",),
        ]
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = list_pending_receiver_ids_by_provider("opencode_cli")

        assert result == ["receiver-1", "receiver-2"]

    def test_list_pending_receiver_ids_older_than(self, test_db):
        """Only messages pending past the grace window — whose receiver
        terminal still exists — are returned for reconciliation (issue #131).

        Uses the real in-memory DB (not a mocked session) so the age cutoff,
        status filter, and terminal join are actually exercised.
        """
        # Server timestamps are UTC.
        old = datetime.now(timezone.utc) - timedelta(seconds=120)
        fresh = datetime.now(timezone.utc)

        with test_db() as seed:
            seed.add_all(
                [
                    TerminalModel(
                        id="term-old",
                        tmux_session="cao-s",
                        tmux_window="w",
                        provider="kiro_cli",
                    ),
                    TerminalModel(
                        id="term-fresh",
                        tmux_session="cao-s",
                        tmux_window="w",
                        provider="kiro_cli",
                    ),
                    # Stuck long enough to reconcile, receiver still alive — kept.
                    InboxModel(
                        sender_id="a",
                        receiver_id="term-old",
                        message="m",
                        status=MessageStatus.PENDING.value,
                        created_at=old,
                    ),
                    # Too recent — left to the immediate/watchdog paths.
                    InboxModel(
                        sender_id="a",
                        receiver_id="term-fresh",
                        message="m",
                        status=MessageStatus.PENDING.value,
                        created_at=fresh,
                    ),
                    # Already delivered — not pending.
                    InboxModel(
                        sender_id="a",
                        receiver_id="term-old",
                        message="m",
                        status=MessageStatus.DELIVERED.value,
                        created_at=old,
                    ),
                    # Receiver terminal is gone — dropped by the join.
                    InboxModel(
                        sender_id="a",
                        receiver_id="term-ghost",
                        message="m",
                        status=MessageStatus.PENDING.value,
                        created_at=old,
                    ),
                ]
            )
            seed.commit()

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_pending_receiver_ids_older_than(30)

        assert result == ["term-old"]

    def test_fail_orphaned_pending_messages(self, test_db):
        """A PENDING message whose receiver row is gone is failed, not left
        claiming PENDING forever (#708).

        The reconcile join deliberately drops these so the sweep does not retry
        deliveries to deleted agents; this is the counterpart that stops them
        reporting a state they can never leave.
        """
        old = datetime.now(timezone.utc) - timedelta(seconds=120)
        fresh = datetime.now(timezone.utc)

        with test_db() as seed:
            seed.add_all(
                [
                    TerminalModel(
                        id="term-alive",
                        tmux_session="cao-s",
                        tmux_window="w",
                        provider="kiro_cli",
                    ),
                    # Receiver alive — still the sweep's to deliver.
                    InboxModel(
                        sender_id="a",
                        receiver_id="term-alive",
                        message="alive",
                        status=MessageStatus.PENDING.value,
                        created_at=old,
                    ),
                    # Receiver row gone and past the grace window — undeliverable.
                    InboxModel(
                        sender_id="a",
                        receiver_id="term-ghost",
                        message="ghost",
                        status=MessageStatus.PENDING.value,
                        created_at=old,
                    ),
                    # Receiver row gone but inside the grace window — left alone.
                    InboxModel(
                        sender_id="a",
                        receiver_id="term-ghost",
                        message="ghost-fresh",
                        status=MessageStatus.PENDING.value,
                        created_at=fresh,
                    ),
                    # Already delivered to a gone receiver — not touched.
                    InboxModel(
                        sender_id="a",
                        receiver_id="term-ghost",
                        message="done",
                        status=MessageStatus.DELIVERED.value,
                        created_at=old,
                    ),
                ]
            )
            seed.commit()

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            failed_ids = fail_orphaned_pending_messages(30)

        with test_db() as check:
            by_message = {m.message: m.status for m in check.query(InboxModel).all()}

        assert len(failed_ids) == 1
        assert by_message["ghost"] == MessageStatus.FAILED.value
        assert by_message["alive"] == MessageStatus.PENDING.value
        assert by_message["ghost-fresh"] == MessageStatus.PENDING.value
        assert by_message["done"] == MessageStatus.DELIVERED.value

    def test_fail_orphaned_pending_messages_is_a_noop_without_orphans(self, test_db):
        """No orphans, no writes — the sweep runs every 30s."""
        with test_db() as seed:
            seed.add(
                TerminalModel(
                    id="term-alive", tmux_session="cao-s", tmux_window="w", provider="kiro_cli"
                )
            )
            seed.add(
                InboxModel(
                    sender_id="a",
                    receiver_id="term-alive",
                    message="m",
                    status=MessageStatus.PENDING.value,
                    created_at=datetime.now(timezone.utc) - timedelta(seconds=120),
                )
            )
            seed.commit()

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            assert fail_orphaned_pending_messages(30) == []

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_delete_terminals_by_session(self, mock_session_class):
        """Test deleting all terminals in a session."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.delete.return_value = 2
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = delete_terminals_by_session("cao-session", end_reason="session_teardown")

        assert result == 2


class TestIdempotencyKey:
    """Tests for the idempotency-key mapping (review on PR #634, issue #616).

    A caller-supplied key lets a retry (e.g. a killed ``cao agent handoff``)
    reattach to the terminal a prior, already-committed call already
    produced instead of creating a second one.
    """

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_create_terminal_with_key_persists_both_rows(self, mock_session_class):
        """The idempotency row is added in the SAME session as the terminal
        row -- one extra add(), the SAME shared commit()."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session_class.return_value = mock_session

        create_terminal(
            "test123",
            "cao-session",
            "window-0",
            "kiro_cli",
            "developer",
            idempotency_key="retry-key-1",
        )

        assert mock_session.add.call_count == 2
        added_terminal = mock_session.add.call_args_list[0][0][0]
        added_key_row = mock_session.add.call_args_list[1][0][0]
        assert isinstance(added_terminal, TerminalModel)
        assert isinstance(added_key_row, IdempotencyKeyModel)
        assert added_key_row.key == "retry-key-1"
        assert added_key_row.terminal_id == "test123"
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_create_terminal_without_key_adds_only_the_terminal_row(self, mock_session_class):
        """Default (no key): today's exact behavior, unchanged -- a single add()."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session_class.return_value = mock_session

        create_terminal("test123", "cao-session", "window-0", "kiro_cli", "developer")

        mock_session.add.assert_called_once()

    def test_get_idempotency_record_returns_none_for_an_unused_key(self, test_db):
        """The DB layer's own contract for a miss (review on PR #634)."""
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            assert get_idempotency_record("never-seen") is None

    def test_fingerprint_round_trips_through_a_real_database(self, test_db):
        """The WRITE->READ seam, against real SQLite (review on PR #634).

        Both halves of this were already pinned in isolation -- the service
        asserts the fingerprint it hands to ``create_terminal``, and the
        comparison logic is unit-tested against a stubbed lookup -- but nothing
        exercised the seam BETWEEN them. A column that is written but not read
        back (or read from the wrong attribute) would leave every stored
        fingerprint blank, every comparison a mismatch, and every retry a 409,
        while both halves' own tests stayed green. A mock cannot catch that;
        only a real write followed by a real read can.
        """
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal(
                "term-fp",
                "cao-session",
                "window-0",
                "kiro_cli",
                "developer",
                idempotency_key="fp-key",
                request_fingerprint="deadbeef",
            )

            record = get_idempotency_record("fp-key")

        assert record is not None
        assert record.terminal_id == "term-fp"
        # The exact value survives -- not merely "something non-empty", which a
        # column defaulting to "" would also satisfy.
        assert record.request_fingerprint == "deadbeef"

    def test_a_key_persisted_without_a_fingerprint_reads_back_blank(self, test_db):
        """The `or ""` in create_terminal, pinned.

        `request_fingerprint` is NOT NULL with no server default, so a caller
        that supplies a key but no fingerprint must still produce a readable
        row rather than an IntegrityError. It reads back blank, which every
        real comparison then mismatches -- the deliberate fail-loud choice
        (there is no skip-on-blank branch to test).
        """
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal(
                "term-blank",
                "cao-session",
                "window-0",
                "kiro_cli",
                "developer",
                idempotency_key="blank-key",
            )

            record = get_idempotency_record("blank-key")

        assert record is not None
        assert record.request_fingerprint == ""

    def test_same_key_twice_is_atomic_second_attempt_persists_nothing(self, test_db):
        """The core atomicity property: two create_terminal calls with the
        SAME key but (inevitably) DIFFERENT generated terminal_ids -- the
        second's commit fails on the idempotency_keys table's primary key,
        and BOTH of its inserts roll back together, not just the
        conflicting one. Needs a REAL in-memory SQLite engine (not a mock):
        a mock has no transaction to roll back, so this is exactly the
        property a mock-based test cannot exercise."""
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal(
                "term-first",
                "cao-session",
                "window-0",
                "kiro_cli",
                "developer",
                idempotency_key="shared-key",
            )

            with pytest.raises(IntegrityError):
                create_terminal(
                    "term-second",
                    "cao-session",
                    "window-1",
                    "kiro_cli",
                    "developer",
                    idempotency_key="shared-key",
                )

            # The winner's mapping and terminal both survive the second
            # call's failed transaction.
            assert get_idempotency_record("shared-key").terminal_id == "term-first"
            assert get_terminal_metadata("term-first") is not None
            # The loser's terminal row must NOT exist. If it did, the two
            # inserts were not actually atomic -- only the idempotency insert
            # rolled back, leaving an orphan terminal row with no
            # idempotency mapping and no caller aware it was ever created.
            assert get_terminal_metadata("term-second") is None

    def test_different_keys_create_independent_terminals(self, test_db):
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal(
                "term-a",
                "cao-session",
                "window-0",
                "kiro_cli",
                "developer",
                idempotency_key="key-a",
            )
            create_terminal(
                "term-b",
                "cao-session",
                "window-1",
                "kiro_cli",
                "developer",
                idempotency_key="key-b",
            )

            assert get_idempotency_record("key-a").terminal_id == "term-a"
            assert get_idempotency_record("key-b").terminal_id == "term-b"
            assert get_terminal_metadata("term-a") is not None
            assert get_terminal_metadata("term-b") is not None

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_delete_idempotency_key_matching_terminal_id(self, mock_session_class):
        """Review on PR #634: this is what lets create_terminal's
        stale-mapping fallthrough clear a dangling row before recreating,
        instead of colliding with it on the next insert."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_query = MagicMock()
        mock_query.filter.return_value.delete.return_value = 1
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        assert delete_idempotency_key("stale-key", "long-gone-terminal") is True
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_delete_idempotency_key_no_match_returns_false(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_query = MagicMock()
        mock_query.filter.return_value.delete.return_value = 0
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        assert delete_idempotency_key("never-seen", "some-terminal") is False

    def test_delete_idempotency_key_guard_skips_a_mapping_already_replaced(self, test_db):
        """The compare-and-delete guard: if the row no longer points to the
        terminal_id the caller expected (a concurrent winner already
        replaced it), this must delete nothing -- NOT blindly remove
        whatever the current mapping is."""
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal(
                "term-winner",
                "cao-session",
                "window-0",
                "kiro_cli",
                "developer",
                idempotency_key="shared-key",
            )

            assert delete_idempotency_key("shared-key", "term-stale-guess") is False
            # The real, current mapping survives untouched.
            assert get_idempotency_record("shared-key").terminal_id == "term-winner"

    def test_delete_idempotency_key_removes_a_real_row(self, test_db):
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            create_terminal(
                "term-old",
                "cao-session",
                "window-0",
                "kiro_cli",
                "developer",
                idempotency_key="reused-key",
            )

            assert delete_idempotency_key("reused-key", "term-old") is True
            assert get_idempotency_record("reused-key") is None


class TestGroupAndMetadata:
    """Tests for the #432 group/metadata columns and their CRUD helpers."""

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_create_terminal_persists_group_and_metadata(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session_class.return_value = mock_session

        result = create_terminal(
            "test123",
            "cao-session",
            "window-0",
            "kiro_cli",
            "developer",
            group=["tenant_1", "project_5"],
            metadata={"task": "reviewing PR"},
        )

        assert result["group"] == ["tenant_1", "project_5"]
        assert result["metadata"] == {"task": "reviewing PR"}
        added_terminal = mock_session.add.call_args[0][0]
        assert added_terminal.group == '["tenant_1", "project_5"]'
        assert added_terminal.metadata_json == '{"task": "reviewing PR"}'

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_create_terminal_no_group_or_metadata_stores_null(self, mock_session_class):
        """Omitting group/metadata must not write the literal string 'null'."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session_class.return_value = mock_session

        result = create_terminal("test123", "cao-session", "window-0", "kiro_cli", "developer")

        assert result["group"] is None
        assert result["metadata"] is None
        added_terminal = mock_session.add.call_args[0][0]
        assert added_terminal.group is None
        assert added_terminal.metadata_json is None

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_create_terminal_explicit_empty_group_and_metadata_normalized_to_none(
        self, mock_session_class
    ):
        """Self-ROAST finding: an explicit empty container (group=[], metadata={},
        as opposed to omitted/None) is stored as NULL -- the return dict must echo
        that same normalized None, not the raw [] / {} the caller passed in, or a
        create_terminal() response would disagree with an immediately-following
        get_terminal_metadata()/GET /terminals/{id} on the same row."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session_class.return_value = mock_session

        result = create_terminal(
            "test123", "cao-session", "window-0", "kiro_cli", "developer", group=[], metadata={}
        )

        assert result["group"] is None
        assert result["metadata"] is None

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_get_terminal_metadata_decodes_group_and_metadata(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_terminal.id = "test123"
        mock_terminal.tmux_session = "cao-session"
        mock_terminal.tmux_window = "window-0"
        mock_terminal.provider = "kiro_cli"
        mock_terminal.agent_profile = "developer"
        mock_terminal.allowed_tools = None
        mock_terminal.group = '["tenant_1", "project_5"]'
        mock_terminal.metadata_json = '{"task": "reviewing PR"}'
        mock_terminal.deferred_init_failure_json = (
            '{"phase": "deferred_init", "kind": "provider_init_error", "message": "failed"}'
        )
        mock_terminal.last_active = datetime.now()

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = get_terminal_metadata("test123")

        assert result["group"] == ["tenant_1", "project_5"]
        assert result["metadata"] == {"task": "reviewing PR"}
        assert result["deferred_init_failure"] == {
            "phase": "deferred_init",
            "kind": "provider_init_error",
            "message": "failed",
        }

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_terminal_group(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_terminal_group("test123", ["tenant_1", "project_9"])

        assert result is True
        assert mock_terminal.group == '["tenant_1", "project_9"]'
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_terminal_group_empty_list_clears(self, mock_session_class):
        """An empty list clears the group column (opts back out of discovery)."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_terminal.group = '["stale"]'
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_terminal_group("test123", [])

        assert result is True
        assert mock_terminal.group is None

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_terminal_group_not_found(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_terminal_group("nonexistent", ["a"])

        assert result is False

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_terminal_metadata(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_terminal_metadata("test123", {"task": "writing tests"})

        assert result is True
        assert mock_terminal.metadata_json == '{"task": "writing tests"}'
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_terminal_metadata_not_found(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_terminal_metadata("nonexistent", {"task": "x"})

        assert result is False

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_terminal_deferred_init_failure_is_separate_from_metadata(
        self, mock_session_class
    ):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_terminal.metadata_json = '{"origin":"bridge"}'
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        failure = {
            "phase": "deferred_init",
            "kind": "provider_init_error",
            "message": "workspace trust required",
        }
        result = update_terminal_deferred_init_failure("test123", failure)

        assert result is True
        assert mock_terminal.deferred_init_failure_json == (
            '{"phase": "deferred_init", "kind": "provider_init_error", '
            '"message": "workspace trust required"}'
        )
        assert mock_terminal.metadata_json == '{"origin":"bridge"}'
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_get_terminal_group_returns_decoded_list(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_terminal.group = '["tenant_1", "project_5"]'
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        assert get_terminal_group("test123") == ["tenant_1", "project_5"]

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_get_terminal_group_none_when_unset(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_terminal = MagicMock()
        mock_terminal.group = None
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_terminal
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        assert get_terminal_group("test123") is None

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_get_terminal_group_none_when_terminal_missing(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        assert get_terminal_group("nonexistent") is None


class TestListSiblingsByGroupPrefix:
    """Real-DB regression tests for the #432 sibling-discovery prefix match.

    Uses the in-memory-sqlite ``test_db`` fixture (not a mocked session) so
    the actual JSON decode + prefix comparison across multiple rows is
    exercised, not just the query-building calls.
    """

    def _seed(self, test_db, terminals):
        with test_db() as seed:
            seed.add_all(terminals)
            seed.commit()

    def test_matching_siblings_returned_with_group_and_metadata(self, test_db):
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="sib-1",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    model="model-x",
                    model_honored=True,
                    group='["tenant_1", "project_5", "folder_1"]',
                    metadata_json='{"task": "reviewing"}',
                ),
                TerminalModel(
                    id="sib-2",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    model="model-y",
                    model_honored=False,
                    group='["tenant_1", "project_5", "folder_2"]',
                ),
                TerminalModel(
                    id="other-tenant",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_2", "project_5", "folder_1"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        ids = {r["id"] for r in result}
        assert ids == {"sib-1", "sib-2"}
        by_id = {r["id"]: r for r in result}
        assert by_id["sib-1"]["group"] == ["tenant_1", "project_5", "folder_1"]
        assert by_id["sib-1"]["metadata"] == {"task": "reviewing"}
        assert by_id["sib-2"]["metadata"] is None
        assert all(set(sibling) == {"id", "group", "metadata"} for sibling in result)

    def test_caller_excluded_from_its_own_results(self, test_db):
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="caller-1",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5"]',
                ),
                TerminalModel(
                    id="sib-1",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        assert {r["id"] for r in result} == {"sib-1"}

    def test_shorter_sibling_group_excluded_not_partially_matched(self, test_db):
        """A sibling whose group is shorter than the requested depth is
        excluded rather than compared partially or raising an IndexError
        (#432's own documented edge case)."""
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="shallow",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        assert result == []

    def test_longer_sibling_group_matches_on_shared_prefix(self, test_db):
        """A sibling with a LONGER group than the requested depth still
        matches as long as its leading elements agree."""
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="deep",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5", "folder_9", "subtask_2"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        assert [r["id"] for r in result] == ["deep"]

    def test_no_group_terminal_excluded_from_being_found(self, test_db):
        """A terminal with no group set is never returned as a sibling to
        anyone, regardless of what prefix is requested."""
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="no-group",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group=None,
                ),
                TerminalModel(
                    id="has-group",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix("caller-1", ["tenant_1"])

        assert [r["id"] for r in result] == ["has-group"]

    def test_no_matching_prefix_returns_empty(self, test_db):
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="unrelated",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_9", "project_1"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        assert result == []

    def test_sql_prefilter_narrows_rows_before_python_decode(self, test_db):
        """Copilot review, PR #433: prove the SQL query itself narrows the
        candidate set, not just that the final (correct) results happen to
        match -- i.e. this is no longer a full-table scan + Python filter.

        ``json.loads`` is only ever called (inside the function) on
        ``row.group`` for rows the DB query actually returned, so its call
        count is a direct proxy for how many rows were pulled into Python
        for decoding. 5 non-matching siblings (different top-level tenant)
        plus 1 matching one are seeded -- a full scan would decode all 6; a
        working SQL prefilter decodes only the 1 that can possibly match.
        """
        import json as real_json

        non_matching = [
            TerminalModel(
                id=f"other-tenant-{i}",
                tmux_session="s",
                tmux_window="w",
                provider="kiro_cli",
                group=f'["tenant_{i}", "project_5"]',
            )
            for i in range(2, 7)
        ]
        self._seed(
            test_db,
            non_matching
            + [
                TerminalModel(
                    id="sib-1",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5", "folder_1"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            with patch("json.loads", wraps=real_json.loads) as mock_loads:
                result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        assert [r["id"] for r in result] == ["sib-1"]
        # Only the 1 matching row should ever reach json.loads -- proof the
        # other 5 were excluded at the SQL level, never loaded for decoding.
        assert mock_loads.call_count == 1

    def test_element_text_prefix_does_not_false_positive_match(self, test_db):
        """A sibling group element that merely shares a *text* prefix with a
        requested prefix element (e.g. "project_50" vs. requested
        "project_5") must not match -- the SQL LIKE prefilter operates on
        the JSON encoding, where each string element is quote-delimited, so
        this can't false-positive."""
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="near-miss",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_50"]',
                ),
                TerminalModel(
                    id="exact",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5", "folder_1"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        assert [r["id"] for r in result] == ["exact"]

    def test_corrupt_group_json_skipped_not_fatal_to_whole_query(self, test_db, caplog):
        """tedswinyar, PR #433 review: a row with corrupt JSON in its group
        column must be logged and skipped, not raise and fail discovery for
        every OTHER terminal sharing the same prefix."""
        import logging

        self._seed(
            test_db,
            [
                TerminalModel(
                    id="corrupt",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    # Malformed JSON (unterminated array) but still matches the
                    # SQL LIKE prefilter, so it reaches the Python decode step.
                    group='["tenant_1", "project_5"',
                ),
                TerminalModel(
                    id="good-1",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5", "folder_1"]',
                ),
                TerminalModel(
                    id="good-2",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5", "folder_2"]',
                ),
            ],
        )

        with caplog.at_level(logging.WARNING, logger="cli_agent_orchestrator.clients.database"):
            with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
                result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        assert {r["id"] for r in result} == {"good-1", "good-2"}
        assert any("corrupt" in record.getMessage() for record in caplog.records)

    def test_corrupt_group_json_decoding_to_non_list_is_also_skipped(self, test_db, caplog):
        """Well-formed JSON that decodes to something other than a list (e.g.
        a stray object) is exactly as unusable for prefix matching as a
        JSONDecodeError, so it must be treated the same way -- logged and
        skipped, not crash on the ``sibling_group[:depth]`` slice below.

        This can't happen through the real write path today (both writers
        always encode a list), so it's reached here by making the decode
        itself return a dict for the corrupted row -- the same defense
        that would trigger against a hand-edited DB row.
        """
        import json as real_json
        import logging

        corrupted_group_text = '["tenant_1", "project_5", "onlyme"]'
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="not-a-list",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group=corrupted_group_text,
                ),
                TerminalModel(
                    id="good-1",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5"]',
                ),
            ],
        )

        _orig_loads = real_json.loads

        def fake_loads(text):
            if text == corrupted_group_text:
                return {"tenant_1": "project_5"}  # decodes fine, but not a list
            return _orig_loads(text)

        with caplog.at_level(logging.WARNING, logger="cli_agent_orchestrator.clients.database"):
            with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
                with patch("json.loads", side_effect=fake_loads):
                    result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        assert [r["id"] for r in result] == ["good-1"]
        assert any("corrupt" in record.getMessage() for record in caplog.records)

    def test_corrupt_metadata_json_reports_sibling_with_metadata_none(self, test_db, caplog):
        """A matching sibling with corrupt metadata JSON is still a REAL,
        discoverable sibling -- only its metadata is unreadable, logged and
        reported as None rather than dropping the whole sibling."""
        import logging

        self._seed(
            test_db,
            [
                TerminalModel(
                    id="corrupt-metadata",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5"]',
                    metadata_json="{not valid json",
                ),
            ],
        )

        with caplog.at_level(logging.WARNING, logger="cli_agent_orchestrator.clients.database"):
            with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
                result = list_siblings_by_group_prefix("caller-1", ["tenant_1", "project_5"])

        assert len(result) == 1
        assert result[0]["id"] == "corrupt-metadata"
        assert result[0]["metadata"] is None
        assert any("corrupt" in record.getMessage() for record in caplog.records)

    def test_group_element_with_like_special_characters_matches_literally(self, test_db):
        """Group elements containing SQL LIKE wildcards (``%``, ``_``) must
        be matched as literal text, not interpreted as wildcards, in the SQL
        prefilter (autoescape)."""
        import json as real_json

        self._seed(
            test_db,
            [
                TerminalModel(
                    id="literal-match",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group=real_json.dumps(["50%_off", "folder_1"]),
                ),
                TerminalModel(
                    id="unrelated",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                    group=real_json.dumps(["completely_different", "folder_1"]),
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix("caller-1", ["50%_off"])

        assert [r["id"] for r in result] == ["literal-match"]

    def test_session_scoped_by_default_excludes_other_sessions(self, test_db):
        """Issue #432 design discussion (tedswinyar + klabulan, 2026-07-17/18):
        sibling discovery is session-scoped by default -- two terminals in
        DIFFERENT tmux sessions that happen to share a group prefix (a
        naming collision, a copy-pasted template, two features reusing the
        same tenant/project id) must NOT discover each other unless
        cross_session=True is explicitly passed."""
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="same-session-sibling",
                    tmux_session="cao-session-a",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5"]',
                ),
                TerminalModel(
                    id="other-session-sibling",
                    tmux_session="cao-session-b",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix(
                "caller-1", ["tenant_1", "project_5"], caller_session="cao-session-a"
            )

        assert [r["id"] for r in result] == ["same-session-sibling"]

    def test_cross_session_true_includes_other_sessions(self, test_db):
        """cross_session=True is the explicit opt-in that restores the
        previous (pre-#432-discussion) server-wide behavior."""
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="same-session-sibling",
                    tmux_session="cao-session-a",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5"]',
                ),
                TerminalModel(
                    id="other-session-sibling",
                    tmux_session="cao-session-b",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1", "project_5"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix(
                "caller-1",
                ["tenant_1", "project_5"],
                caller_session="cao-session-a",
                cross_session=True,
            )

        assert {r["id"] for r in result} == {"same-session-sibling", "other-session-sibling"}

    def test_no_caller_session_provided_does_not_filter_by_session(self, test_db):
        """Backward-compatible default: omitting caller_session entirely
        (the pre-existing call shape every other test in this class uses)
        applies no session filter at all, rather than matching only
        terminals with a null/empty session."""
        self._seed(
            test_db,
            [
                TerminalModel(
                    id="session-a-sibling",
                    tmux_session="cao-session-a",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1"]',
                ),
                TerminalModel(
                    id="session-b-sibling",
                    tmux_session="cao-session-b",
                    tmux_window="w",
                    provider="kiro_cli",
                    group='["tenant_1"]',
                ),
            ],
        )

        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            result = list_siblings_by_group_prefix("caller-1", ["tenant_1"])

        assert {r["id"] for r in result} == {"session-a-sibling", "session-b-sibling"}


class TestInboxOperations:
    """Tests for inbox database operations."""

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_message_status(self, mock_session_class):
        """Test updating message status."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_message = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_message
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        update_message_status(1, MessageStatus.DELIVERED)

        mock_session.commit.assert_called_once()

    @staticmethod
    def _seed_pending(count=1):
        with db_mod.SessionLocal() as seed:
            rows = [
                InboxModel(
                    sender_id="s",
                    receiver_id="term-1",
                    message="m",
                    status=MessageStatus.PENDING.value,
                    created_at=datetime.now(timezone.utc),
                )
                for _ in range(count)
            ]
            seed.add_all(rows)
            seed.commit()
            return sorted(row.id for row in rows)

    @staticmethod
    def _claim(message_id):
        """The claim deliver_pending makes: PENDING to DELIVERED, or nothing."""
        return update_message_status(
            message_id, MessageStatus.DELIVERED, expected_status=MessageStatus.PENDING
        )

    def test_get_pending_messages_lets_two_independent_callers_both_see_the_same_row(
        self, isolated_memory_db
    ):
        """Documents the race #406 reports: a plain read does not claim anything,
        so two deliver_pending() callers that do not share a lock both decide,
        independently, that the same PENDING row is theirs to deliver.
        """
        self._seed_pending()

        caller_a = get_pending_messages("term-1", limit=1)
        caller_b = get_pending_messages("term-1", limit=1)

        assert len(caller_a) == 1
        assert [m.id for m in caller_a] == [m.id for m in caller_b]

    def test_claim_pending_message_only_one_caller_wins(self, isolated_memory_db):
        """The answer to the race above: the second caller's
        UPDATE ... WHERE status = 'pending' matches zero rows once the first
        caller's UPDATE has flipped the row to DELIVERED."""
        [message_id] = self._seed_pending()

        caller_a = self._claim(message_id)
        caller_b = self._claim(message_id)

        assert caller_a is True
        assert caller_b is False
        [stored] = get_inbox_messages("term-1")
        assert stored.status == MessageStatus.DELIVERED

    def test_claim_pending_message_concurrent_threads_never_double_claim(self, isolated_memory_db):
        """Two OS threads, each on its own connection to the on-disk SQLite file
        isolated_memory_db sets up, contest every row head to head: a barrier
        per row releases both claims on that row together. Every seeded row is
        claimed exactly once across both threads, never twice and never by
        neither. An exception in a thread fails the test.
        """
        seeded_ids = self._seed_pending(25)
        row_barriers = {message_id: threading.Barrier(2) for message_id in seeded_ids}
        wins: list[list[int]] = [[], []]
        errors: list[BaseException] = []

        def worker(mine: list[int]) -> None:
            try:
                for message_id in seeded_ids:
                    row_barriers[message_id].wait(timeout=10)
                    if self._claim(message_id):
                        mine.append(message_id)
            except BaseException as exc:  # noqa: BLE001 - re-raised on the test thread
                errors.append(exc)
                for barrier in row_barriers.values():
                    barrier.abort()

        threads = [threading.Thread(target=worker, args=(mine,)) for mine in wins]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)

        assert not any(t.is_alive() for t in threads)
        if errors:
            raise errors[0]
        assert sorted(wins[0] + wins[1]) == seeded_ids

    def test_claim_fails_on_a_row_that_is_not_pending_and_leaves_it_alone(self, isolated_memory_db):
        [message_id] = self._seed_pending()
        update_message_status(message_id, MessageStatus.FAILED)

        assert self._claim(message_id) is False
        assert self._claim(message_id + 1) is False, "no such row"
        [stored] = get_inbox_messages("term-1")
        assert stored.status == MessageStatus.FAILED

    def test_message_reset_to_pending_can_be_claimed_again(self, isolated_memory_db):
        """A delivery that could not type its message puts it back with an
        unconditional write; the next attempt must be able to claim it."""
        [message_id] = self._seed_pending()
        assert self._claim(message_id) is True

        assert update_message_status(message_id, MessageStatus.PENDING) is True

        assert self._claim(message_id) is True
        assert self._claim(message_id) is False


class TestFlowOperations:
    """Tests for flow database operations."""

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_get_flow_not_found(self, mock_session_class):
        """Test getting a flow that doesn't exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = get_flow("nonexistent")

        assert result is None

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_flow_enabled(self, mock_session_class):
        """Test updating flow enabled status."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_flow = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_flow
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        update_flow_enabled("test-flow", False)

        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_flow_run_times(self, mock_session_class):
        """Test updating flow run times."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_flow = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_flow
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_flow_run_times("test-flow", datetime.now(), datetime.now())

        assert result is True
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_flow_run_times_not_found(self, mock_session_class):
        """Test updating flow run times when flow doesn't exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_flow_run_times("nonexistent", datetime.now(), datetime.now())

        assert result is False

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_flow_enabled_not_found(self, mock_session_class):
        """Test updating flow enabled when flow doesn't exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_flow_enabled("nonexistent", False)

        assert result is False

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_flow_enabled_with_next_run(self, mock_session_class):
        """Test updating flow enabled with next_run."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_flow = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_flow
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        next_run = datetime.now()
        result = update_flow_enabled("test-flow", True, next_run=next_run)

        assert result is True
        assert mock_flow.next_run == next_run

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_create_flow(self, mock_session_class):
        """Test creating a flow."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session_class.return_value = mock_session

        # Setup mock to update flow attributes on refresh
        def mock_refresh(flow):
            flow.name = "test-flow"
            flow.file_path = "/path/to/file.yaml"
            flow.schedule = "0 * * * *"
            flow.agent_profile = "developer"
            flow.provider = "kiro_cli"
            flow.script = "echo test"
            flow.next_run = datetime.now()
            flow.last_run = None
            flow.enabled = True

        mock_session.refresh.side_effect = mock_refresh

        next_run = datetime.now()
        result = create_flow(
            name="test-flow",
            file_path="/path/to/file.yaml",
            schedule="0 * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            script="echo test",
            next_run=next_run,
        )

        assert result.name == "test-flow"
        mock_session.add.assert_called_once()
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_get_flow_found(self, mock_session_class):
        """Test getting a flow that exists."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_flow = MagicMock()
        mock_flow.name = "test-flow"
        mock_flow.file_path = "/path/to/file.yaml"
        mock_flow.schedule = "0 * * * *"
        mock_flow.agent_profile = "developer"
        mock_flow.provider = "kiro_cli"
        mock_flow.script = "echo test"
        mock_flow.last_run = None
        mock_flow.next_run = datetime.now()
        mock_flow.enabled = True

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_flow
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = get_flow("test-flow")

        assert result is not None
        assert result.name == "test-flow"

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_list_flows(self, mock_session_class):
        """Test listing all flows."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_flow = MagicMock()
        mock_flow.name = "test-flow"
        mock_flow.file_path = "/path/to/file.yaml"
        mock_flow.schedule = "0 * * * *"
        mock_flow.agent_profile = "developer"
        mock_flow.provider = "kiro_cli"
        mock_flow.script = "echo test"
        mock_flow.last_run = None
        mock_flow.next_run = datetime.now()
        mock_flow.enabled = True

        mock_query = MagicMock()
        mock_query.order_by.return_value.all.return_value = [mock_flow]
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = list_flows()

        assert len(result) == 1
        assert result[0].name == "test-flow"

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_delete_flow(self, mock_session_class):
        """Test deleting a flow."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.delete.return_value = 1
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = delete_flow("test-flow")

        assert result is True
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_delete_flow_not_found(self, mock_session_class):
        """Test deleting a flow that doesn't exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.delete.return_value = 0
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = delete_flow("nonexistent")

        assert result is False

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_get_flows_to_run(self, mock_session_class):
        """Test getting flows that are due to run."""
        from cli_agent_orchestrator.clients.database import get_flows_to_run

        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_flow = MagicMock()
        mock_flow.name = "due-flow"
        mock_flow.file_path = "/path/to/file.yaml"
        mock_flow.schedule = "0 * * * *"
        mock_flow.agent_profile = "developer"
        mock_flow.provider = "kiro_cli"
        mock_flow.script = "echo test"
        mock_flow.last_run = None
        mock_flow.next_run = datetime.now()
        mock_flow.enabled = True

        mock_query = MagicMock()
        mock_query.filter.return_value.all.return_value = [mock_flow]
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = get_flows_to_run()

        assert len(result) == 1
        assert result[0].name == "due-flow"

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_last_active_not_found(self, mock_session_class):
        """Test updating last active when terminal doesn't exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_last_active("nonexistent")

        assert result is False

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_update_message_status_not_found(self, mock_session_class):
        """Test updating message status when message doesn't exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_session.query.return_value = mock_query
        mock_session_class.return_value = mock_session

        result = update_message_status(999, MessageStatus.DELIVERED)

        assert result is False

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_create_inbox_message(self, mock_session_class):
        """Test creating an inbox message when receiver terminal exists."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session_class.return_value = mock_session

        # Receiver terminal exists
        mock_session.query.return_value.filter.return_value.first.return_value = MagicMock()

        # Setup mock to update message attributes on refresh
        def mock_refresh(msg):
            msg.id = 1
            msg.sender_id = "sender-123"
            msg.receiver_id = "receiver-456"
            msg.message = "Hello"
            msg.status = MessageStatus.PENDING.value
            msg.created_at = datetime.now()

        mock_session.refresh.side_effect = mock_refresh

        result = create_inbox_message("sender-123", "receiver-456", "Hello")

        assert result.sender_id == "sender-123"
        assert result.receiver_id == "receiver-456"
        assert result.message == "Hello"
        mock_session.add.assert_called_once()
        mock_session.commit.assert_called_once()

    @patch("cli_agent_orchestrator.clients.database.SessionLocal")
    def test_create_inbox_message_receiver_not_found(self, mock_session_class):
        """create_inbox_message raises ValueError when receiver terminal does not exist."""
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session_class.return_value = mock_session

        # Receiver terminal does not exist
        mock_session.query.return_value.filter.return_value.first.return_value = None

        with pytest.raises(ValueError, match="not found"):
            create_inbox_message("sender-123", "dead-terminal", "Hello")


class TestGetInboxMessagesOrdering:
    """Ordering and sender filtering for get_inbox_messages."""

    def _seed(self, test_db):
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [
            InboxModel(
                sender_id="worker-a",
                receiver_id="supervisor",
                message="oldest",
                status=MessageStatus.PENDING.value,
                created_at=base,
            ),
            InboxModel(
                sender_id="worker-b",
                receiver_id="supervisor",
                message="middle",
                status=MessageStatus.DELIVERED.value,
                created_at=base + timedelta(minutes=1),
            ),
            InboxModel(
                sender_id="worker-a",
                receiver_id="supervisor",
                message="newest-a",
                status=MessageStatus.PENDING.value,
                created_at=base + timedelta(minutes=2),
            ),
            InboxModel(
                sender_id="worker-a",
                receiver_id="other",
                message="other-inbox",
                status=MessageStatus.PENDING.value,
                created_at=base + timedelta(minutes=3),
            ),
        ]
        with test_db() as session:
            session.add_all(rows)
            session.commit()

    def test_default_order_is_oldest_first(self, test_db):
        """The default stays oldest-first and does not cross receivers."""
        self._seed(test_db)
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            messages = get_inbox_messages("supervisor")

        assert [message.message for message in messages] == ["oldest", "middle", "newest-a"]

    def test_newest_first_applies_limit_after_ordering(self, test_db):
        """newest_first returns the latest row when limit is 1."""
        self._seed(test_db)
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            messages = get_inbox_messages("supervisor", limit=1, newest_first=True)

        assert [message.message for message in messages] == ["newest-a"]

    def test_explicit_oldest_first_still_limits_from_the_start(self, test_db):
        """newest_first=False keeps limit applied to the oldest rows."""
        self._seed(test_db)
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            messages = get_inbox_messages("supervisor", limit=1, newest_first=False)

        assert [message.message for message in messages] == ["oldest"]

    def test_sender_filter_excludes_other_senders(self, test_db):
        """sender_id returns only that sender's messages for the receiver."""
        self._seed(test_db)
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            messages = get_inbox_messages("supervisor", sender_id="worker-b")

        assert [message.message for message in messages] == ["middle"]
        assert messages[0].sender_id == "worker-b"

    def test_sender_filter_combines_with_status_order_and_limit(self, test_db):
        """sender_id, status, newest_first, and limit apply together."""
        self._seed(test_db)
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            messages = get_inbox_messages(
                "supervisor",
                limit=1,
                status=MessageStatus.PENDING,
                sender_id="worker-a",
                newest_first=True,
            )

        assert [message.message for message in messages] == ["newest-a"]
        assert messages[0].status == MessageStatus.PENDING

    def test_pending_messages_stay_oldest_first(self, test_db):
        """get_pending_messages keeps delivering the oldest pending message."""
        self._seed(test_db)
        with patch("cli_agent_orchestrator.clients.database.SessionLocal", test_db):
            messages = get_pending_messages("supervisor", limit=1)

        assert [message.message for message in messages] == ["oldest"]
        assert messages[0].status == MessageStatus.PENDING


class TestInitDb:
    """Tests for init_db function."""

    @patch("cli_agent_orchestrator.clients.database.create_legacy_orm_tables")
    @patch("cli_agent_orchestrator.clients.database._migrate_project_aliases_schema")
    def test_version_two_restart_skips_legacy_schema(self, mock_alias_migrate, mock_create_tables):
        init_db()

        mock_alias_migrate.assert_not_called()
        mock_create_tables.assert_not_called()


class TestTerminalsSchemaMigration:
    """Tests for terminals-table additive column migrations."""

    def test_missing_terminal_columns_added_to_legacy_table(self, tmp_path, monkeypatch):
        """A legacy terminals table gains nullable metadata columns."""
        import sqlite3

        from cli_agent_orchestrator.clients import database as db_mod

        db_file = tmp_path / "legacy.db"
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute(
                "CREATE TABLE terminals ("
                "id TEXT PRIMARY KEY, tmux_session TEXT NOT NULL, "
                "tmux_window TEXT NOT NULL, provider TEXT NOT NULL, "
                "agent_profile TEXT, allowed_tools TEXT, shell_command TEXT, "
                "last_active TIMESTAMP)"
            )
            conn.execute(
                "INSERT INTO terminals (id, tmux_session, tmux_window, provider) "
                "VALUES ('abc12345', 'cao-s', 'w-0', 'kiro_cli')"
            )
            conn.commit()

        # _migrate_terminals_schema reads DATABASE_FILE from constants at call time
        monkeypatch.setattr(
            "cli_agent_orchestrator.constants.DATABASE_FILE", db_file, raising=False
        )

        db_mod._migrate_terminals_schema()

        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(terminals)")}
            rows = conn.execute(
                "SELECT id, caller_id, working_directory, model, model_honored FROM terminals"
            ).fetchall()
        assert "caller_id" in columns
        assert "working_directory" in columns
        assert "provider_variant" in columns
        assert "deferred_init_failure" in columns
        assert "deferred_init_external_owner" in columns
        assert "deferred_init_runtime_reclaimed" in columns
        assert "session_incarnation_id" in columns
        assert {"model", "model_honored"} <= columns
        assert "delegate_tools" in columns
        assert rows == [
            ("abc12345", None, None, None, None)
        ], "existing rows must get NULL launch-model values"
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            ceilings = conn.execute("SELECT delegate_tools FROM terminals").fetchall()
        assert ceilings == [(None,)], "pre-migration rows have no recorded ceiling"

    def test_migration_is_idempotent(self, tmp_path, monkeypatch):
        """Running the migration twice must not fail or duplicate columns."""
        import sqlite3

        from cli_agent_orchestrator.clients import database as db_mod

        db_file = tmp_path / "current.db"
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute(
                "CREATE TABLE terminals ("
                "id TEXT PRIMARY KEY, tmux_session TEXT NOT NULL, "
                "tmux_window TEXT NOT NULL, provider TEXT NOT NULL)"
            )
            conn.commit()

        # _migrate_terminals_schema reads DATABASE_FILE from constants at call time
        monkeypatch.setattr(
            "cli_agent_orchestrator.constants.DATABASE_FILE", db_file, raising=False
        )

        db_mod._migrate_terminals_schema()
        db_mod._migrate_terminals_schema()

        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(terminals)")]
        assert columns.count("caller_id") == 1
        assert columns.count("working_directory") == 1
        assert columns.count("allowed_tools") == 1
        assert columns.count("provider_variant") == 1
        assert columns.count("deferred_init_failure") == 1
        assert columns.count("deferred_init_external_owner") == 1
        assert columns.count("deferred_init_runtime_reclaimed") == 1
        assert columns.count("delegate_tools") == 1
        assert columns.count("session_incarnation_id") == 1
        assert columns.count("model") == 1
        assert columns.count("model_honored") == 1
        assert columns.count("identity_verified") == 1

    def test_group_and_metadata_columns_added_to_legacy_table(self, tmp_path, monkeypatch):
        """#432: a pre-existing terminals table (predating group/metadata) gains both
        columns, and existing rows get NULL rather than erroring."""
        import sqlite3

        from cli_agent_orchestrator.clients import database as db_mod

        db_file = tmp_path / "pre432.db"
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute(
                "CREATE TABLE terminals ("
                "id TEXT PRIMARY KEY, tmux_session TEXT NOT NULL, "
                "tmux_window TEXT NOT NULL, provider TEXT NOT NULL, "
                "agent_profile TEXT, allowed_tools TEXT, shell_command TEXT, "
                "caller_id TEXT, last_active TIMESTAMP)"
            )
            conn.execute(
                "INSERT INTO terminals (id, tmux_session, tmux_window, provider) "
                "VALUES ('abc12345', 'cao-s', 'w-0', 'kiro_cli')"
            )
            conn.commit()

        monkeypatch.setattr(
            "cli_agent_orchestrator.constants.DATABASE_FILE", db_file, raising=False
        )

        db_mod._migrate_terminals_schema()

        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(terminals)")}
            rows = conn.execute('SELECT id, "group", "metadata" FROM terminals').fetchall()
        assert {"group", "metadata"} <= columns
        assert rows == [("abc12345", None, None)]

    def test_group_and_metadata_migration_is_idempotent(self, tmp_path, monkeypatch):
        """Running the migration twice must not fail or duplicate the new columns."""
        import sqlite3

        from cli_agent_orchestrator.clients import database as db_mod

        db_file = tmp_path / "pre432_twice.db"
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute(
                "CREATE TABLE terminals ("
                "id TEXT PRIMARY KEY, tmux_session TEXT NOT NULL, "
                "tmux_window TEXT NOT NULL, provider TEXT NOT NULL)"
            )
            conn.commit()

        monkeypatch.setattr(
            "cli_agent_orchestrator.constants.DATABASE_FILE", db_file, raising=False
        )

        db_mod._migrate_terminals_schema()
        db_mod._migrate_terminals_schema()

        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(terminals)")]
        assert columns.count("group") == 1
        assert columns.count("metadata") == 1

    def test_real_production_upgrade_seeded_rows_survive_init_db(
        self, tmp_path, monkeypatch, request
    ):
        """tedswinyar, PR #433 review: every other migration test here starts
        from an empty database and only checks the resulting schema. This is
        the actual production-upgrade case -- a DB with SEVERAL pre-#432
        terminal rows already in it (the shape right after #284's caller_id
        migration, no group/metadata columns yet) -- exercised through the
        real ``init_db()`` entry point (not the internal migration helper
        directly) and read back through the real application read path
        (``get_terminal_metadata``, not raw SQL), so this proves the whole
        upgrade a running server actually performs, twice for idempotency.
        """
        import sqlite3

        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from cli_agent_orchestrator.clients import database as db_mod

        db_file = tmp_path / "prod_upgrade.db"
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute(
                "CREATE TABLE terminals ("
                "id TEXT PRIMARY KEY, tmux_session TEXT NOT NULL, "
                "tmux_window TEXT NOT NULL, provider TEXT NOT NULL, "
                "agent_profile TEXT, allowed_tools TEXT, shell_command TEXT, "
                "caller_id TEXT, last_active TIMESTAMP)"
            )
            conn.executemany(
                "INSERT INTO terminals "
                "(id, tmux_session, tmux_window, provider, agent_profile, "
                "allowed_tools, shell_command, caller_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "aaaa1111",
                        "cao-sess-1",
                        "developer-0",
                        "kiro_cli",
                        "developer",
                        '["send_message", "handoff"]',
                        "bash",
                        None,
                    ),
                    (
                        "bbbb2222",
                        "cao-sess-1",
                        "reviewer-0",
                        "claude_code",
                        "reviewer",
                        None,
                        None,
                        "aaaa1111",
                    ),
                    (
                        "cccc3333",
                        "cao-sess-2",
                        "developer-1",
                        "codex",
                        None,
                        None,
                        None,
                        None,
                    ),
                ],
            )
            conn.commit()

        # A real server binds `engine`/`SessionLocal` to DATABASE_FILE once at
        # import time -- point BOTH at the seeded legacy file so init_db()'s
        # create_all/migrations and the subsequent application-level reads
        # all operate on the same DB (not the process's real one).
        new_engine = create_engine(
            f"sqlite:///{db_file}", connect_args={"check_same_thread": False}
        )
        request.addfinalizer(new_engine.dispose)
        monkeypatch.setattr(db_mod, "engine", new_engine)
        monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=new_engine))
        monkeypatch.setattr(
            "cli_agent_orchestrator.constants.DATABASE_FILE", db_file, raising=False
        )

        def assert_seeded_rows_intact():
            aaaa = db_mod.get_terminal_metadata("aaaa1111")
            bbbb = db_mod.get_terminal_metadata("bbbb2222")
            cccc = db_mod.get_terminal_metadata("cccc3333")

            for row in (aaaa, bbbb, cccc):
                assert row is not None
                assert row["group"] is None, "pre-migration rows must read group as NULL"
                assert row["metadata"] is None, "pre-migration rows must read metadata as NULL"
                assert row["provider_variant"] is None
                assert row["model"] is None
                assert row["model_honored"] is None
                # Legacy rows, never False: the Kiro input gate grandfathers them (#1074).
                assert row["identity_verified"] is None

            # Original pre-migration data must survive untouched.
            assert aaaa["tmux_session"] == "cao-sess-1"
            assert aaaa["agent_profile"] == "developer"
            assert aaaa["allowed_tools"] == ["send_message", "handoff"]
            assert bbbb["caller_id"] == "aaaa1111"
            assert cccc["provider"] == "codex"

        db_mod.init_db()
        assert_seeded_rows_intact()

        # Idempotency: a second real init_db() call (e.g. server restart)
        # must not fail or corrupt the already-migrated rows.
        db_mod.init_db()
        assert_seeded_rows_intact()

        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(terminals)")]
        assert columns.count("group") == 1
        assert columns.count("metadata") == 1
        assert columns.count("provider_variant") == 1
        assert columns.count("model") == 1
        assert columns.count("model_honored") == 1
        # create_all adds new tables to old databases, including decision records.
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            indexes = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND tbl_name = ?"
                " AND name NOT LIKE 'sqlite_autoindex%'",
                ("decision_records",),
            ).fetchone()[0]
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert "decision_records" in tables and indexes == 3

    def test_a_beta_database_with_the_removed_runtime_id_column_still_works(
        self, tmp_path, monkeypatch
    ):
        """A database written by 3.0-beta1 keeps ``terminals.runtime_id`` (#745).

        The execution runtimes that added the column are removed, and nothing
        reads it any more: a row the beta placed in a runtime (``runtime_id``
        set) is an ordinary row again, and the server opens, migrates and uses
        the database as before.
        """
        db_file = tmp_path / "beta.db"
        new_engine = create_engine(
            f"sqlite:///{db_file}", connect_args={"check_same_thread": False}
        )
        monkeypatch.setattr(db_mod, "engine", new_engine)
        monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=new_engine))
        monkeypatch.setattr(
            "cli_agent_orchestrator.constants.DATABASE_FILE", db_file, raising=False
        )
        db_mod.init_db()
        db_mod.create_terminal("beef0001", "cao-remote", "developer-1", "mock_cli", "developer")
        db_mod.create_terminal("beef0002", "cao-local", "developer-2", "mock_cli", "developer")
        # What the beta's migration added, and what it wrote for a runtime's row.
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute("ALTER TABLE terminals ADD COLUMN runtime_id TEXT")
            conn.execute("CREATE INDEX idx_terminals_runtime_id ON terminals (runtime_id)")
            conn.execute(
                "CREATE INDEX idx_terminals_session_runtime ON terminals (tmux_session, runtime_id)"
            )
            conn.execute("UPDATE terminals SET runtime_id = 'cao-runtime-0' WHERE id = 'beef0001'")
            conn.commit()
        conn.close()

        db_mod.init_db()
        db_mod.init_db()  # a restart: still idempotent

        # Kept as the beta left it: neither dropped nor cleared, and not added twice.
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(terminals)")]
            placed = conn.execute(
                "SELECT id, runtime_id FROM terminals WHERE runtime_id IS NOT NULL"
            ).fetchall()
        conn.close()
        assert columns.count("runtime_id") == 1
        assert placed == [("beef0001", "cao-runtime-0")]

        remote = db_mod.get_terminal_metadata("beef0001")
        assert remote is not None and remote["tmux_session"] == "cao-remote"
        assert "runtime_id" not in remote
        assert [t["id"] for t in db_mod.list_terminals_by_session("cao-remote")] == ["beef0001"]
        # The beta refused inbox messages to a runtime's terminal; nothing does now.
        db_mod.create_inbox_message("beef0002", "beef0001", "hello")
        db_mod.create_terminal("beef0003", "cao-new", "developer-3", "mock_cli", "developer")
        assert db_mod.get_terminal_metadata("beef0003") is not None
        assert db_mod.delete_terminal("beef0001", end_reason="deleted") is True
        assert db_mod.get_terminal_metadata("beef0001") is None


class TestTerminalMetadataRoundTrip:
    """Terminal metadata used by orchestration surfaces must round-trip."""

    def test_caller_id_and_working_directory_round_trip_through_real_db(
        self, tmp_path, monkeypatch, request
    ):
        """create_terminal persists ownership metadata; reads return it."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from cli_agent_orchestrator.clients import database as db_mod

        engine = create_engine(f"sqlite:///{tmp_path / 'rt.db'}")
        request.addfinalizer(engine.dispose)
        Base.metadata.create_all(bind=engine)
        monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))

        created = create_terminal(
            "abc12345",
            "cao-s",
            "w-0",
            "kiro_cli",
            "developer",
            caller_id="def67890",
            working_directory="/workspace/project",
        )
        assert created["caller_id"] == "def67890"
        assert created["working_directory"] == "/workspace/project"

        fetched = get_terminal_metadata("abc12345")
        assert fetched is not None
        assert fetched["caller_id"] == "def67890"
        assert fetched["working_directory"] == "/workspace/project"

    def test_nullable_metadata_defaults_to_none(self, tmp_path, monkeypatch, request):
        """Operator-launched terminals without optional metadata round-trip NULL."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from cli_agent_orchestrator.clients import database as db_mod

        engine = create_engine(f"sqlite:///{tmp_path / 'rt2.db'}")
        request.addfinalizer(engine.dispose)
        Base.metadata.create_all(bind=engine)
        monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))

        created = create_terminal("abc12345", "cao-s", "w-0", "kiro_cli")
        assert created["caller_id"] is None
        assert created["working_directory"] is None

        fetched = get_terminal_metadata("abc12345")
        assert fetched is not None
        assert fetched["caller_id"] is None
        assert fetched["working_directory"] is None

    def test_session_incarnation_round_trips_through_all_session_reads(
        self, tmp_path, monkeypatch, request
    ):
        """Durable session incarnation identity is returned by every session read."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from cli_agent_orchestrator.clients import database as db_mod

        engine = create_engine(f"sqlite:///{tmp_path / 'incarnation.db'}")
        request.addfinalizer(engine.dispose)
        Base.metadata.create_all(bind=engine)
        monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))

        created = create_terminal(
            "abc12345",
            "cao-s",
            "w-0",
            "kiro_cli",
            session_incarnation_id="inc-123",
        )
        assert created["session_incarnation_id"] == "inc-123"

        fetched = get_terminal_metadata("abc12345")
        assert fetched is not None
        assert fetched["session_incarnation_id"] == "inc-123"
        assert list_terminals_by_session("cao-s")[0]["session_incarnation_id"] == "inc-123"
        assert list_terminals_in_sessions(["cao-s"])[0]["session_incarnation_id"] == "inc-123"

    @pytest.mark.parametrize("model_honored", [True, False])
    def test_launch_model_round_trips_through_terminal_record(
        self, tmp_path, monkeypatch, model_honored, request
    ):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from cli_agent_orchestrator.clients import database as db_mod

        engine = create_engine(f"sqlite:///{tmp_path / 'model.db'}")
        request.addfinalizer(engine.dispose)
        Base.metadata.create_all(bind=engine)
        monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))

        created = create_terminal(
            "abc12345",
            "cao-s",
            "w-0",
            "mock_cli" if not model_honored else "codex",
            model="model-x",
            model_honored=model_honored,
        )
        fetched = get_terminal_metadata("abc12345")
        listed = list_terminals_by_session("cao-s")

        assert created["model"] == "model-x"
        assert created["model_honored"] is model_honored
        assert fetched is not None
        assert fetched["model"] == "model-x"
        assert fetched["model_honored"] is model_honored
        assert listed[0]["model"] == "model-x"
        assert listed[0]["model_honored"] is model_honored


class TestProjectAliasMigration:
    """Tests for the project_aliases alias-only primary-key migration."""

    def test_legacy_composite_pk_table_is_rebuilt(self, tmp_path, monkeypatch):
        """A legacy table with composite PK (project_id, alias) is dropped."""
        import sqlite3

        from cli_agent_orchestrator.clients import database as db_mod

        db_file = tmp_path / "legacy.db"
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute(
                "CREATE TABLE project_aliases ("
                "project_id TEXT NOT NULL, alias TEXT NOT NULL, kind TEXT NOT NULL, "
                "created_at TEXT, PRIMARY KEY (project_id, alias))"
            )
            conn.execute("INSERT INTO project_aliases VALUES ('p1', 'a1', 'cwd_hash', NULL)")
            conn.commit()

        monkeypatch.setattr(db_mod, "DATABASE_FILE", db_file, raising=False)
        monkeypatch.setattr(
            "cli_agent_orchestrator.constants.DATABASE_FILE", db_file, raising=False
        )

        db_mod._migrate_project_aliases_schema()

        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            exists = conn.execute(
                "SELECT name FROM sqlite_master " "WHERE type='table' AND name='project_aliases'"
            ).fetchone()
        assert exists is None, "legacy table should be dropped for create_all to rebuild"

    def test_alias_only_pk_table_is_left_intact(self, tmp_path, monkeypatch):
        """A table already keyed on alias alone is not touched."""
        import sqlite3

        from cli_agent_orchestrator.clients import database as db_mod

        db_file = tmp_path / "current.db"
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute(
                "CREATE TABLE project_aliases ("
                "alias TEXT PRIMARY KEY, project_id TEXT NOT NULL, kind TEXT NOT NULL, "
                "created_at TEXT)"
            )
            conn.execute("INSERT INTO project_aliases VALUES ('a1', 'p1', 'cwd_hash', NULL)")
            conn.commit()

        monkeypatch.setattr(db_mod, "DATABASE_FILE", db_file, raising=False)
        monkeypatch.setattr(
            "cli_agent_orchestrator.constants.DATABASE_FILE", db_file, raising=False
        )

        db_mod._migrate_project_aliases_schema()

        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            rows = conn.execute("SELECT alias, project_id FROM project_aliases").fetchall()
        assert rows == [("a1", "p1")], "current-schema table must be left intact"


class TestMemoryScopeNullUniquenessMigration:
    """Partial unique index for NULL scope_id rows (issue #657).

    SQLite treats NULL != NULL in a UNIQUE index, so the table-level
    uq_memory_key_scope never fired for global/federated memories; the
    partial index covers exactly those rows. Real SQLite throughout — the
    NULL-distinctness being asserted is engine behavior no mock can exercise.
    """

    def _mem(self, key, file_path, scope="global", scope_id=None):
        return MemoryMetadataModel(
            key=key,
            memory_type="project",
            scope=scope,
            scope_id=scope_id,
            file_path=file_path,
            tags="",
        )

    def _legacy_db(self, tmp_path, monkeypatch, dupe_paths=()):
        """A legacy pre-#657 database: fresh schema, partial index dropped,
        optionally seeded with duplicate global rows the old constraint let
        in. DATABASE_FILE is pointed at it."""
        db_file = tmp_path / "legacy.db"
        engine = create_engine(f"sqlite:///{db_file}")
        Base.metadata.create_all(bind=engine)
        engine.dispose()
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute("DROP INDEX IF EXISTS uq_memory_key_scope_null")
            for path in dupe_paths:
                conn.execute(
                    "INSERT INTO memory_metadata (id, key, memory_type, scope, scope_id, "
                    "file_path, tags, access_count) "
                    f"VALUES ('{path}', 'd', 'project', 'global', NULL, '{path}', '', 0)"
                )
            conn.commit()
        monkeypatch.setattr(
            "cli_agent_orchestrator.constants.DATABASE_FILE", db_file, raising=False
        )
        return db_file

    def test_fresh_database_rejects_duplicate_global_rows(self):
        """Two (key, global, NULL) rows must collide — the reporter's case.
        The scoped sibling of the same key stays distinct: that is what
        keeping scope_id nullable (not the sentinel) buys."""
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=engine)
        with sessionmaker(bind=engine)() as s:
            s.add(self._mem("shared", "/a.md"))
            s.commit()
            s.add(self._mem("shared", "/b.md"))
            with pytest.raises(IntegrityError):
                s.commit()
            s.rollback()
            s.add(self._mem("shared", "/c.md", scope="session", scope_id="t1"))
            s.commit()  # distinct (key, scope, scope_id) — accepted
            rows = s.query(MemoryMetadataModel).order_by(MemoryMetadataModel.scope).all()
        assert [r.scope for r in rows] == ["global", "session"]

    def test_existing_database_gains_the_index(self, tmp_path, monkeypatch):
        """A pre-index database gets uq_memory_key_scope_null on init."""
        db_file = self._legacy_db(tmp_path, monkeypatch)
        db_mod._migrate_memory_scope_null_uniqueness()

        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            names = {r[1] for r in conn.execute("PRAGMA index_list('memory_metadata')")}
        assert "uq_memory_key_scope_null" in names

    def test_duplicate_seed_skips_index_then_recovers_after_repair(
        self, tmp_path, monkeypatch, caplog
    ):
        """Fail-soft path (both seeded-duplicate cases from the issue): with
        duplicates present the index is skipped with a warning naming them
        and pointing at cao memory repair, and rows are kept; re-running
        after the repair creates the index."""
        db_file = self._legacy_db(tmp_path, monkeypatch, dupe_paths=("/1.md", "/2.md"))
        with caplog.at_level("WARNING"):
            db_mod._migrate_memory_scope_null_uniqueness()  # skips, warns

        assert any("uq_memory_key_scope_null" in r.message for r in caplog.records)
        assert any("cao memory repair" in r.message for r in caplog.records)
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            names = {r[1] for r in conn.execute("PRAGMA index_list('memory_metadata')")}
            rows = conn.execute("SELECT COUNT(*) FROM memory_metadata").fetchone()[0]
        assert "uq_memory_key_scope_null" not in names
        assert rows == 2, "duplicates must be left for `cao memory repair`, never deleted here"

        # The repair the warning advertises: the reconciliation service's
        # dedupe path clears the stale sibling, then re-invokes the migrator.
        # The seeded rows carry key='d', so the canonical topic is 'd.md'.
        from cli_agent_orchestrator.services.memory_reconciliation import (
            MemoryReconciliationService,
        )

        base_dir = tmp_path / "memory"
        topic = base_dir / "global" / "wiki" / "global" / "d.md"
        topic.parent.mkdir(parents=True, exist_ok=True)
        topic.write_text(
            "# d\n"
            "<!-- id: 11111111-1111-1111-1111-111111111111 | scope: global | "
            "type: reference | tags:  -->\n\n"
            "## 2026-07-15T01:00:00Z\ndurable body\n",
            encoding="utf-8",
        )
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            conn.execute(
                "UPDATE memory_metadata SET file_path = ? WHERE file_path = '/1.md'",
                (str(topic),),
            )
            conn.commit()
        engine = create_engine(f"sqlite:///{db_file}")
        try:
            report = MemoryReconciliationService(base_dir, engine).apply()
            assert report.counts["dedupe_metadata"] == 1
        finally:
            engine.dispose()
        with closing_transaction(sqlite3.connect(str(db_file))) as conn:
            names = {r[1] for r in conn.execute("PRAGMA index_list('memory_metadata')")}
            rows = conn.execute("SELECT COUNT(*) FROM memory_metadata").fetchone()[0]
        assert rows == 1, "the canonical row survives the advertised repair"
        assert "uq_memory_key_scope_null" in names, "repair re-attempts the index in-run"


class TestListTerminalsInSessions:
    """Real-SQLite tests for the batched terminal read (issue #629).

    Mocked-``SessionLocal`` tests cannot cover what matters here — that the
    ``IN`` filter and the ``ORDER BY`` are actually applied by SQL — so these
    run against a real database.
    """

    @pytest.fixture
    def db(self, tmp_path, monkeypatch):
        engine = create_engine(
            f"sqlite:///{tmp_path / 'terminals.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=engine)
        Local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        monkeypatch.setattr(
            "cli_agent_orchestrator.clients.database.SessionLocal",
            Local,
        )
        yield Local
        engine.dispose()

    @staticmethod
    def _add(Local, terminal_id, tmux_session, agent_profile="developer"):
        with Local() as s:
            s.add(
                TerminalModel(
                    id=terminal_id,
                    tmux_session=tmux_session,
                    tmux_window=f"win-{terminal_id}",
                    provider="kiro_cli",
                    agent_profile=agent_profile,
                    working_directory=f"/w/{terminal_id}",
                    last_active=datetime.now(),
                )
            )
            s.commit()

    def test_returns_only_the_requested_sessions(self, db):
        """Rows for other sessions are not read — this is what bounds the query.

        Rows for sessions tmux no longer reports are only swept at server
        startup by ``cleanup_service.cleanup_old_data``, so on a long-uptime
        server they accumulate. A whole-table read would make every caller pay
        for them.
        """
        self._add(db, "a1", "cao-alpha")
        self._add(db, "b1", "cao-beta")
        for n in range(25):
            self._add(db, f"dead{n:02d}", f"cao-dead-{n}")

        result = list_terminals_in_sessions(["cao-alpha", "cao-beta"])

        assert {t["id"] for t in result} == {"a1", "b1"}
        assert {t["tmux_session"] for t in result} == {"cao-alpha", "cao-beta"}

    def test_no_session_names_does_not_query(self, db):
        """An empty request short-circuits rather than degenerating to a scan.

        ``IN ()`` is a SQLAlchemy warning and an empty result anyway; the guard
        makes it explicit and free.
        """
        self._add(db, "a1", "cao-alpha")

        with patch("cli_agent_orchestrator.clients.database.SessionLocal") as mock_local:
            assert list_terminals_in_sessions([]) == []
            mock_local.assert_not_called()

    # ``indexed`` is not a detail — it is what makes this test discriminating.
    # Without an index on ``tmux_session`` an UNORDERED read already scans in
    # rowid order, so the unindexed case alone would pass with no ``ORDER BY``
    # at all: it pins "not ordered by id" but not "ordered at all". The indexed
    # case closes that, because the index makes an unordered probe return the
    # lower-sorting worker first. Both cases are run so a reader can see which
    # guarantee each one buys.
    @pytest.mark.parametrize("indexed", [False, True], ids=["no_index", "with_index"])
    def test_session_creator_is_first_not_the_lowest_uuid(self, db, indexed):
        """The conductor wins the ownership pick even when its id sorts last.

        ``_enrich_session_ownership`` takes a session's *first* terminal, so this
        order decides which terminal's agent_profile/working_directory is
        reported as the session's. Ordering by ``id`` would decide it by
        ``uuid4().hex[:8]`` — a deterministic *random* terminal.

        The ids are the ones from the #703 review, and the insertion order is the
        REACHABLE one: the creator is inserted first (a child cannot be spawned
        by a caller that has no row yet — the MCP handoff 404s on
        ``GET /terminals/{caller_id}``) but its uuid sorts ABOVE the child's. So
        ``ORDER BY id`` fails this, and with ``indexed`` so does no ORDER BY.
        """
        self._add(db, "f0000000", "cao-alpha", agent_profile="supervisor")
        self._add(db, "10000000", "cao-alpha", agent_profile="developer")
        if indexed:
            with db() as s:
                s.execute(text("CREATE INDEX ix_probe ON terminals (tmux_session, id)"))
                s.commit()
            # Sanity: with the index, an unordered read really does put the
            # worker first — so this case is exercising the ORDER BY and not
            # asserting a no-op. Which index shapes reorder is unintuitive and
            # is a property of these ids rather than a general rule: measured
            # for this pair, ``(tmux_session, id)`` and ``(tmux_session DESC,
            # id)`` reorder the probe while ``(tmux_session, id DESC)`` and
            # ``(tmux_session)`` alone do not. Hence the guard below rather than
            # an assumption.
            # Probe with the SAME column list the production read selects. A
            # bare ``SELECT id`` gets a covering-index plan, which could keep
            # reordering after the production plan stopped — leaving the real
            # assertions below vacuous while this guard still passed.
            with db() as s:
                probe = [
                    r[0]
                    for r in s.execute(
                        text(
                            "SELECT id, tmux_session, tmux_window, provider, agent_profile, "
                            "working_directory, engine, last_active FROM terminals "
                            "WHERE tmux_session = 'cao-alpha'"
                        )
                    )
                ]
            assert (
                probe[0] == "10000000"
            ), "index no longer reorders; case has stopped discriminating"

        for read in (
            list_terminals_in_sessions(["cao-alpha"]),
            list_terminals_by_session("cao-alpha"),
        ):
            assert [t["id"] for t in read] == ["f0000000", "10000000"]
            assert read[0]["agent_profile"] == "supervisor"

    def test_order_is_creation_order_not_recent_activity(self, db):
        """Activity must not reorder a session. Pins the case against ``last_active``.

        ``last_active`` is the obvious-looking "cleanup" for an implicit rowid
        order — a real, declared column instead of a storage detail — and it is
        exactly wrong. It is written only on input delivery
        (``send_input``/``send_special_key``), so the conductor, which receives
        operator input plus every worker callback, ends up with the LATEST value
        and sorts LAST. ``TerminalModel`` argues this in prose; without this test
        nothing enforces it, because every other test here happens to write
        ``last_active`` in creation order, which makes the two orderings agree.

        One keystroke to the conductor is enough to tell them apart: after it,
        ``ORDER BY last_active`` returns the worker first while creation order
        does not move. It also covers any write that re-inserts the row rather
        than updating it in place (a delete-plus-insert reassigns rowid), which
        the source-level upsert guard cannot see.
        """
        self._add(db, "f0000000", "cao-alpha", agent_profile="supervisor")
        self._add(db, "10000000", "cao-alpha", agent_profile="developer")

        update_last_active("f0000000")  # the conductor receives one keystroke

        for read in (
            list_terminals_in_sessions(["cao-alpha"]),
            list_terminals_by_session("cao-alpha"),
        ):
            assert [t["id"] for t in read] == ["f0000000", "10000000"]
            assert read[0]["agent_profile"] == "supervisor"

    def test_rowid_reuse_after_deletion_does_not_reorder(self, db):
        """Deleting the newest terminal and adding another keeps the creator first.

        ``rowid`` is not ``AUTOINCREMENT``, so a deleted row's rowid can be handed
        out again — the one property that could plausibly make insertion order an
        unsafe key. It cannot invert a session's order, because SQLite assigns
        ``max(rowid)+1`` over the whole table and so a new row outranks every
        LIVE row, including all of its own session's.
        """
        self._add(db, "f0000000", "cao-alpha", agent_profile="supervisor")
        self._add(db, "20000000", "cao-alpha", agent_profile="developer")
        delete_terminal("20000000", end_reason="deleted")  # frees the max rowid
        self._add(db, "10000000", "cao-alpha", agent_profile="developer")

        result = list_terminals_in_sessions(["cao-alpha"])

        assert [t["id"] for t in result] == ["f0000000", "10000000"]
        assert result[0]["agent_profile"] == "supervisor"

    def test_matches_the_per_session_read_shape_and_order(self, db):
        """Same keys AND same order as ``list_terminals_by_session``.

        Callers are documented as interchangeable, and an ordered batched read
        beside an unordered per-session read is exactly what let the two
        disagree about the conductor. Uses a multi-row session whose creation
        order disagrees with id order, so a single-row check cannot pass this by
        proving nothing.
        """
        self._add(db, "zzz", "cao-alpha", agent_profile="supervisor")
        self._add(db, "aaa", "cao-alpha")
        # A row in ANOTHER session, so "same result" is a real claim: without it,
        # dropping either read's session filter is indistinguishable from keeping
        # it, and only a mock call-shape assertion elsewhere notices.
        self._add(db, "other", "cao-beta")

        batched = list_terminals_in_sessions(["cao-alpha"])
        per_session = list_terminals_by_session("cao-alpha")

        assert batched == per_session
        assert [t["id"] for t in batched] == ["zzz", "aaa"]
        # Keys pinned absolutely, not just against each other — a key dropped
        # from BOTH projections would otherwise pass while breaking consumers.
        assert set(batched[0]) == {
            "description",
            "id",
            "tmux_session",
            "tmux_window",
            "provider",
            "agent_profile",
            "model",
            "model_honored",
            "ephemeral",
            "working_directory",
            "engine",
            "deferred_init_failure",
            "deferred_init_external_owner",
            "deferred_init_runtime_reclaimed",
            "session_incarnation_id",
            # #1131: the stored Kiro identity record, None for other providers.
            "identity_verified",
            # #1225: end of a kept child's window, None when not kept.
            "kept_until",
            "last_active",
        }

    def test_an_upsert_would_break_the_ordering_contract(self, db):
        """Demonstrates the one operation that moves a row within its session.

        ``INSERT OR REPLACE`` (and any upsert on the primary key) is a delete
        plus an insert, so the replaced row is assigned a NEW rowid and jumps to
        the END of its session — which would silently make a session report the
        wrong conductor. This is not a bug being asserted as correct: it is the
        documented limit of the ordering contract on ``TerminalModel``, pinned so
        the consequence is visible rather than folded into a comment.

        The companion guard below is what actually prevents it: this test shows
        WHY that guard exists.
        """
        self._add(db, "f0000000", "cao-alpha", agent_profile="supervisor")
        self._add(db, "10000000", "cao-alpha", agent_profile="developer")
        assert [t["id"] for t in list_terminals_by_session("cao-alpha")] == [
            "f0000000",
            "10000000",
        ]

        with db() as s:
            s.execute(
                text(
                    "INSERT OR REPLACE INTO terminals "
                    "(id, tmux_session, tmux_window, provider, agent_profile) "
                    "VALUES ('f0000000', 'cao-alpha', 'win-f0000000', 'kiro_cli', 'supervisor')"
                )
            )
            s.commit()

        assert [t["id"] for t in list_terminals_by_session("cao-alpha")] == [
            "10000000",
            "f0000000",
        ], "an upsert must be understood to move the row; if this ever passes unchanged, re-read the contract"


def test_no_upsert_against_the_terminals_table():
    """No code path may upsert ``terminals`` — it would silently reassign rowid.

    The ownership contract (index 0 of a terminals read is a session's oldest
    surviving row) rests on rowid being insertion order. A replace is a delete
    plus an insert, so the row gets a NEW rowid and jumps to the end of its
    session, handing the conductor slot to a worker — silently, with no test
    failing anywhere near the change. A comment on the model cannot prevent that,
    so this scans the source instead: same shape as ``test/test_no_ffi_guard.py``,
    a cheap structural guard for an invariant no unit test can express. Use an
    ``UPDATE``.

    Covers the three spellings that actually reassign rowid, each required to
    name ``terminals`` directly. Deliberately does NOT cover ``Session.merge``:
    it emits an UPDATE for an existing primary key, so the rowid — and the order
    — survive. Verified rather than assumed.

    Known limitation: a docstring that spells one of these statements verbatim
    against ``terminals`` will trip this. ``#`` comments are skipped (which is
    why the ``TerminalModel`` contract can discuss the hazard), so use one, or
    break up the phrase.
    """
    import re

    src_root = Path(__file__).resolve().parents[2] / "src"
    assert src_root.is_dir(), src_root

    quote = r"""["'`]?"""
    upsert = re.compile(
        # SQL text: the table name must follow the verb, so an upsert on some
        # other table cannot be dragged in by the word "terminals" appearing
        # nearby -- which a proximity window did, making the pre-existing
        # workflow_run_step upsert safe only by distance.
        rf"(?:INSERT\s+OR\s+REPLACE\s+INTO|REPLACE\s+INTO)\s+{quote}terminals\b"
        # SQLAlchemy construct: the table is not adjacent, so fall back to
        # requiring TerminalModel/terminals in the same statement.
        r"|on_conflict_do_update[^\n]*",
        re.I,
    )
    offenders = []
    for path in src_root.rglob("*.py"):
        text_ = path.read_text(encoding="utf-8", errors="replace")
        for match in upsert.finditer(text_):
            line_no = text_.count("\n", 0, match.start()) + 1
            line = text_.splitlines()[line_no - 1]
            if line.lstrip().startswith("#"):
                continue
            if match.group(0).lower().startswith("on_conflict") and not re.search(
                r"TerminalModel|\bterminals\b", match.group(0), re.I
            ):
                continue
            offenders.append(f"{path.relative_to(src_root)}:{line_no}: {line.strip()}")

    assert not offenders, (
        "upsert against terminals would break the ownership ordering contract "
        "(see TerminalModel); use UPDATE instead:\n  " + "\n  ".join(offenders)
    )


class TestPendingInboxCounts:
    def test_empty_receivers_do_not_open_database(self):
        with patch.object(db_mod, "SessionLocal") as factory:
            assert db_mod.get_pending_inbox_counts([]) == {}
        factory.assert_not_called()

    def test_receivers_without_pending_messages(self, test_db):
        with test_db() as db:
            db.add(
                InboxModel(
                    sender_id="sender",
                    receiver_id="empty",
                    message="done",
                    status=MessageStatus.DELIVERED.value,
                )
            )
            db.commit()
        with patch.object(db_mod, "SessionLocal", test_db):
            assert db_mod.get_pending_inbox_counts(["empty", "missing"]) == {}

    def test_counts_are_exact_grouped_and_independent_of_sender(self, test_db):
        # Inbox persistence has no orchestration-type column: all delivery modes
        # share these rows and the counter must not inspect their payloads.
        oldest = datetime(2026, 1, 2, tzinfo=timezone.utc)
        with test_db() as db:
            for receiver, count in [("first", 123), ("second", 2), ("excluded", 5)]:
                db.add(
                    TerminalModel(
                        id=receiver,
                        tmux_session="synthetic-session",
                        tmux_window=receiver,
                        provider="codex",
                    )
                )
                for index in range(count):
                    db.add(
                        InboxModel(
                            sender_id=f"sender-{index % 3}",
                            receiver_id=receiver,
                            message=f"synthetic message {index}",
                            status=MessageStatus.PENDING.value,
                            created_at=oldest + timedelta(minutes=count - index),
                        )
                    )
                for status in (MessageStatus.DELIVERED, MessageStatus.FAILED):
                    db.add(
                        InboxModel(
                            sender_id="sender",
                            receiver_id=receiver,
                            message="not pending",
                            status=status.value,
                            created_at=oldest,
                        )
                    )
            db.commit()
        statements = []
        engine = test_db.kw["bind"]

        def observe(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(engine, "before_cursor_execute", observe)
        try:
            with patch.object(db_mod, "SessionLocal", test_db):
                assert db_mod.get_pending_inbox_summaries(["first", "second", "missing"]) == {
                    "first": (123, oldest + timedelta(minutes=1)),
                    "second": (2, oldest + timedelta(minutes=1)),
                }
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert len(statements) == 1
        assert "GROUP BY" in statements[0].upper()
        assert "INBOX.MESSAGE" not in statements[0].upper()

    def test_oldest_follows_claim_and_retry_and_unknown_time_keeps_count(self, test_db):
        earlier = datetime(2026, 1, 2, tzinfo=timezone.utc)
        later = earlier + timedelta(minutes=2)
        with test_db() as db:
            for created_at in (later, earlier):
                db.add(
                    InboxModel(
                        sender_id="sender",
                        receiver_id="receiver",
                        message="synthetic",
                        status=MessageStatus.PENDING.value,
                        created_at=created_at,
                    )
                )
            db.commit()
            oldest_row = db.query(InboxModel).filter_by(created_at=earlier).one()
            oldest_id = oldest_row.id
            later_id = db.query(InboxModel).filter_by(created_at=later).one().id
        with patch.object(db_mod, "SessionLocal", test_db):

            def summary():
                return db_mod.get_pending_inbox_summaries(["receiver"])["receiver"]

            assert summary() == (2, earlier)
            db_mod.update_message_status(oldest_id, MessageStatus.DELIVERED)
            assert summary() == (1, later)
            db_mod.update_message_status(oldest_id, MessageStatus.PENDING)
            assert summary() == (2, earlier)
            with test_db() as db:
                db.get(InboxModel, oldest_id).created_at = None
                db.commit()
            assert summary() == (2, None)
            assert db_mod.get_pending_inbox_counts(["receiver"]) == {"receiver": 2}
            db_mod.update_message_status(later_id, MessageStatus.DELIVERED)
            with test_db() as db:
                db.execute(
                    text("UPDATE inbox SET created_at = 'not-a-date' WHERE id = :id"),
                    {"id": oldest_id},
                )
                db.commit()
            assert summary() == (1, None)
