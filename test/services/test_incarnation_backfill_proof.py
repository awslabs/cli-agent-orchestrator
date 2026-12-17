"""Legacy backfill needs exact backend proof before adopting failed terminal rows."""

from unittest.mock import MagicMock

import pytest

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome, TerminalCleanupResult
from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.services import terminal_service as ts
from cli_agent_orchestrator.services.session_lock import session_lifecycle_lock


@pytest.fixture(autouse=True)
def isolated_incarnation(isolated_memory_db, monkeypatch, tmp_path):
    monkeypatch.setattr(ts, "TERMINAL_LOG_DIR", tmp_path / "logs")


def legacy_failure():
    db.create_terminal("failed", "cao-legacy", "worker", "kimi_cli")
    db.update_terminal_deferred_init_failure("failed", {"message": "Retained init failure"})


def backend_result(monkeypatch, outcome):
    backend = MagicMock()
    backend.cleanup_terminal_exact.return_value = TerminalCleanupResult(outcome, "identity probe")
    monkeypatch.setattr(registry, "_backend", backend)
    return backend


def test_unknown_failed_sibling_blocks_backfill_without_mutating_any_membership(monkeypatch):
    db.create_terminal("healthy", "cao-legacy", "conductor", "kimi_cli")
    legacy_failure()
    backend = backend_result(monkeypatch, TerminalCleanupOutcome.UNKNOWN)

    with session_lifecycle_lock("cao-legacy"):
        with pytest.raises(ts.TerminalRecordCorruptError, match="legacy failed sibling"):
            ts._resolve_existing_session_incarnation_locked("cao-legacy")

    assert db.get_session_incarnation("cao-legacy") is None
    assert db.get_terminal_metadata("healthy")["session_incarnation_id"] is None
    assert db.get_terminal_metadata("failed")["session_incarnation_id"] is None
    backend.cleanup_terminal_exact.assert_called_once_with(
        "failed", "cao-legacy", "worker", close=False
    )
    backend.kill_session.assert_not_called()
    backend.kill_window.assert_not_called()


def test_absent_failed_sibling_is_not_adopted_by_a_healthy_replacement(monkeypatch):
    db.create_terminal("healthy", "cao-legacy", "conductor", "kimi_cli")
    legacy_failure()
    backend = backend_result(monkeypatch, TerminalCleanupOutcome.ABSENT)

    with session_lifecycle_lock("cao-legacy"):
        incarnation = ts._resolve_existing_session_incarnation_locked("cao-legacy")

    assert db.get_session_incarnation("cao-legacy") == incarnation
    assert db.get_terminal_metadata("healthy")["session_incarnation_id"] == incarnation
    failed = db.get_terminal_metadata("failed")
    assert failed["session_incarnation_id"] is None
    assert failed["deferred_init_failure"] == {"message": "Retained init failure"}
    backend.cleanup_terminal_exact.assert_called_once_with(
        "failed", "cao-legacy", "worker", close=False
    )


def test_pre_upgrade_herdr_unknown_failed_sibling_is_skipped(monkeypatch):
    """A NULL herdr id cannot prove absence; create must not fail the session."""
    db.create_terminal("healthy", "cao-legacy", "conductor", "kimi_cli")
    legacy_failure()

    class PreUpgradeHerdrBackend:
        def requires_native_id(self):
            return True

        def native_terminal_id(self, terminal_id):
            return None

        def cleanup_terminal_exact(
            self, terminal_id, session_name=None, window_name=None, *, close=True
        ):
            return TerminalCleanupResult(TerminalCleanupOutcome.UNKNOWN, "no recorded herdr id")

        def kill_session(self, *args, **kwargs):
            raise AssertionError("must not kill")

        def kill_window(self, *args, **kwargs):
            raise AssertionError("must not kill")

    monkeypatch.setattr(registry, "_backend", PreUpgradeHerdrBackend())
    monkeypatch.setattr(ts, "bind_stored_native_terminal_id", lambda terminal_id: None)

    with session_lifecycle_lock("cao-legacy"):
        incarnation = ts._resolve_existing_session_incarnation_locked("cao-legacy")

    assert db.get_session_incarnation("cao-legacy") == incarnation
    assert db.get_terminal_metadata("healthy")["session_incarnation_id"] == incarnation
    assert db.get_terminal_metadata("failed")["session_incarnation_id"] is None


@pytest.mark.parametrize(
    "outcome,reason",
    [
        (TerminalCleanupOutcome.UNKNOWN, "Could not verify session incarnation"),
        (TerminalCleanupOutcome.ABSENT, "No terminal proves the current incarnation"),
    ],
)
def test_failed_only_session_cannot_claim_an_unproven_incarnation(monkeypatch, outcome, reason):
    legacy_failure()
    backend = backend_result(monkeypatch, outcome)

    with session_lifecycle_lock("cao-legacy"):
        with pytest.raises(ts.TerminalRecordCorruptError, match=reason):
            ts._resolve_existing_session_incarnation_locked("cao-legacy")

    assert db.get_session_incarnation("cao-legacy") is None
    assert db.get_terminal_metadata("failed")["session_incarnation_id"] is None
    backend.cleanup_terminal_exact.assert_called_once_with(
        "failed", "cao-legacy", "worker", close=False
    )


def test_failed_only_pre_upgrade_herdr_skips_no_id_row_and_requires_proof(monkeypatch):
    """In the not-active-rows branch, a no-id herdr UNKNOWN row is skipped, not fatal."""
    legacy_failure()

    class NoIdHerdrBackend:
        def __init__(self):
            self.cleanup_calls = []

        def requires_native_id(self):
            return True

        def native_terminal_id(self, terminal_id):
            return None

        def remember_native_terminal_id(self, terminal_id, native_id):
            raise AssertionError("no stored native id should be bound")

        def cleanup_terminal_exact(
            self, terminal_id, session_name=None, window_name=None, *, close=True
        ):
            self.cleanup_calls.append((terminal_id, session_name, window_name, close))
            return TerminalCleanupResult(TerminalCleanupOutcome.UNKNOWN, "no recorded herdr id")

        def kill_session(self, *args, **kwargs):
            raise AssertionError("must not kill")

        def kill_window(self, *args, **kwargs):
            raise AssertionError("must not kill")

    backend = NoIdHerdrBackend()
    monkeypatch.setattr(registry, "_backend", backend)

    with session_lifecycle_lock("cao-legacy"):
        with pytest.raises(
            ts.TerminalRecordCorruptError,
            match="No terminal proves the current incarnation",
        ):
            ts._resolve_existing_session_incarnation_locked("cao-legacy")

    assert db.get_session_incarnation("cao-legacy") is None
    assert db.get_terminal_metadata("failed")["session_incarnation_id"] is None
    assert backend.cleanup_calls == [("failed", "cao-legacy", "worker", False)]


def test_failed_only_pre_upgrade_herdr_skips_no_id_row_and_adopts_proven_sibling(monkeypatch):
    """A no-id herdr row in a failed-only session is skipped while a proven sibling backfills."""
    legacy_failure()
    db.create_terminal(
        "proven",
        "cao-legacy",
        "worker-2",
        "kimi_cli",
        backend_native_id="term_live",
    )
    db.update_terminal_deferred_init_failure("proven", {"message": "Retained init failure"})

    class MixedHerdrBackend:
        def __init__(self):
            self.native_ids = {}
            self.cleanup_calls = []

        def requires_native_id(self):
            return True

        def remember_native_terminal_id(self, terminal_id, native_id):
            self.native_ids[terminal_id] = native_id

        def native_terminal_id(self, terminal_id):
            return self.native_ids.get(terminal_id)

        def cleanup_terminal_exact(
            self, terminal_id, session_name=None, window_name=None, *, close=True
        ):
            self.cleanup_calls.append((terminal_id, session_name, window_name, close))
            if self.native_ids.get(terminal_id) == "term_live":
                return TerminalCleanupResult(TerminalCleanupOutcome.STILL_PRESENT, "pane present")
            return TerminalCleanupResult(TerminalCleanupOutcome.UNKNOWN, "no recorded herdr id")

        def kill_session(self, *args, **kwargs):
            raise AssertionError("must not kill")

        def kill_window(self, *args, **kwargs):
            raise AssertionError("must not kill")

    backend = MixedHerdrBackend()
    monkeypatch.setattr(registry, "_backend", backend)

    with session_lifecycle_lock("cao-legacy"):
        incarnation = ts._resolve_existing_session_incarnation_locked("cao-legacy")

    assert db.get_session_incarnation("cao-legacy") == incarnation
    assert db.get_terminal_metadata("proven")["session_incarnation_id"] == incarnation
    assert db.get_terminal_metadata("failed")["session_incarnation_id"] is None
    assert backend.cleanup_calls == [
        ("failed", "cao-legacy", "worker", False),
        ("proven", "cao-legacy", "worker-2", False),
    ]
