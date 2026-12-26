"""Restart rebind: a stored herdr id still proves a live pane after the process is replaced."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome
from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.backends.registry import peek_backend, set_backend
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import get_terminal_backend_native_id
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import keep_service
from cli_agent_orchestrator.services.cleanup_service import stale_terminal_runtime_is_live
from cli_agent_orchestrator.services.settings_service import KeepFinishedSettings
from cli_agent_orchestrator.services.terminal_service import create_terminal

pytestmark = pytest.mark.usefixtures("isolated_memory_db", "kiro_agent_store_not_under_test")

CAO_ID = "abcd1234"
HERDR_ID = "term_66175f330cb691"
HERDR_PANE = {
    "pane_id": "w1:p1",
    "terminal_id": HERDR_ID,
    "tab_id": "w1:t1",
    "workspace_id": "w1",
}


def _completed(stdout="", returncode=0):
    mock = MagicMock()
    mock.stdout = stdout
    mock.returncode = returncode
    mock.stderr = ""
    return mock


def _create_result():
    return _completed(
        json.dumps(
            {
                "id": "cli:workspace:create",
                "result": {
                    "root_pane": {
                        "pane_id": "w1:p1",
                        "terminal_id": HERDR_ID,
                        "workspace_id": "w1",
                        "tab_id": "w1:t1",
                    }
                },
            }
        )
    )


def _snapshot(*panes):
    return _completed(
        json.dumps(
            {
                "id": "cli:api:snapshot",
                "result": {
                    "snapshot": {
                        "panes": list(panes),
                        "tabs": [],
                        "workspaces": [],
                    }
                },
            }
        )
    )


def _run_herdr(args, check=True):
    command = args[0] if args else ""
    sub = args[1] if len(args) > 1 else ""
    if command == "workspace" and sub == "list":
        return _completed(json.dumps({"workspaces": []}))
    if command == "workspace" and sub == "create":
        return _create_result()
    if command == "api" and sub == "snapshot":
        return _snapshot(HERDR_PANE)
    return _completed()


def _fresh_herdr():
    backend = HerdrBackend.__new__(HerdrBackend)
    backend._workspace_cache = {}
    backend._pane_cache = {}
    backend._native_ids = {}
    backend._native_to_cao = {}
    return backend


@pytest.mark.asyncio
@patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
@patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
@patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
@patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
@patch(
    "cli_agent_orchestrator.services.terminal_service.generate_window_name",
    return_value="developer-abcd",
)
@patch(
    "cli_agent_orchestrator.services.terminal_service.generate_session_name",
    return_value="cao-session",
)
@patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id", return_value=CAO_ID)
@patch(
    "cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile",
    return_value=AgentProfile(name="developer", description="Developer"),
)
async def test_restart_rebind_proves_a_live_herdr_pane(
    _mock_load_profile,
    _mock_gen_id,
    _mock_gen_session,
    _mock_gen_window,
    mock_provider_manager,
    mock_fifo_dir,
    _mock_fifo_manager,
    _mock_status_monitor,
):
    """create_terminal records the herdr id; a new backend still sees the pane as live."""
    mock_provider = AsyncMock()
    mock_provider.identity_verified = True
    mock_provider.initialize.return_value = True
    mock_provider_manager.create_provider.return_value = mock_provider
    mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

    created = _fresh_herdr()
    previous = peek_backend()
    set_backend(created)
    try:
        with patch.object(created, "_run_herdr", side_effect=_run_herdr):
            result = await create_terminal("kiro_cli", "developer", new_session=True)
        assert result.id == CAO_ID
        assert get_terminal_backend_native_id(CAO_ID) == HERDR_ID

        restarted = _fresh_herdr()
        assert restarted.native_terminal_id(CAO_ID) is None
        set_backend(restarted)
        with patch.object(restarted, "_run_herdr", side_effect=_run_herdr):
            with database.SessionLocal() as db:
                row = (
                    db.query(database.TerminalModel)
                    .filter(database.TerminalModel.id == CAO_ID)
                    .one()
                )
                db.expunge(row)
            assert stale_terminal_runtime_is_live(row) is True
            assert restarted.native_terminal_id(CAO_ID) == HERDR_ID
            probe = restarted.cleanup_terminal_exact(
                CAO_ID, row.tmux_session, row.tmux_window, close=False
            )
        assert probe.outcome.name == "STILL_PRESENT"
    finally:
        set_backend(previous)


def test_keep_finished_proves_still_present_after_restart_rebind(monkeypatch):
    """keep_finished rebinds the stored herdr id so _runtime_is_live proves STILL_PRESENT."""
    database.create_terminal(
        CAO_ID,
        "cao-session",
        "developer-abcd",
        "kiro_cli",
        caller_id="parent01",
        backend_native_id=HERDR_ID,
    )
    monkeypatch.setattr(
        keep_service,
        "get_keep_finished_settings",
        lambda: KeepFinishedSettings(
            enabled=True,
            idle_window_minutes=30,
            max_per_session=5,
            on_cap="teardown_oldest",
        ),
    )
    monkeypatch.setattr(keep_service.status_monitor, "get_status", lambda tid: TerminalStatus.IDLE)

    restarted = _fresh_herdr()
    assert restarted.native_terminal_id(CAO_ID) is None
    observed_outcomes = []
    real_cleanup_exact = restarted.cleanup_terminal_exact

    def spy_cleanup_exact(*args, **kwargs):
        result = real_cleanup_exact(*args, **kwargs)
        observed_outcomes.append(result.outcome)
        return result

    previous = peek_backend()
    set_backend(restarted)
    try:
        with patch.object(restarted, "_run_herdr", side_effect=_run_herdr):
            pre_rebind = restarted.cleanup_terminal_exact(
                CAO_ID, "cao-session", "developer-abcd", close=False
            )
            assert pre_rebind.outcome == TerminalCleanupOutcome.UNKNOWN

            with patch.object(restarted, "cleanup_terminal_exact", side_effect=spy_cleanup_exact):
                outcome = keep_service.keep_finished(CAO_ID, reason="delete_terminal")

        assert outcome.kept is True
        assert restarted.native_terminal_id(CAO_ID) == HERDR_ID
        assert observed_outcomes == [TerminalCleanupOutcome.STILL_PRESENT]
        assert database.get_kept_terminal(CAO_ID) is not None
    finally:
        set_backend(previous)
