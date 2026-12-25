"""Session-name reuse deletes a stale Grok or Vibe row only after provider cleanup."""

import logging
from unittest.mock import MagicMock, call

import pytest

from cli_agent_orchestrator.services import terminal_service


@pytest.mark.parametrize("cleanup_done", [True, False], ids=["cleanup-done", "cleanup-deferred"])
@pytest.mark.parametrize("provider", ["grok_cli", "vibe"])
def test_recreate_purge_deletes_a_grok_or_vibe_row_only_after_provider_cleanup(
    monkeypatch, caplog, provider, cleanup_done
):
    """A stale Grok or Vibe row goes only after ``cleanup_provider`` reclaimed its files.

    Creating a session under a reused name purges the rows of the old session. Only
    provider cleanup deletes the private launch files of a Grok or Vibe terminal (Vibe's
    ``tmp/vibe/<terminal-id>/`` holds ``mcp.json`` with the MCP servers' ``env``), and
    after a restart the row is the only way back to them. So cleanup runs before the row
    is deleted, and a deferred cleanup keeps the row. The Claude Code row of the same
    session is deleted without provider cleanup.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Captured log records.
    :param provider: Provider of the stale row that has private launch files.
    :param cleanup_done: What ``cleanup_provider`` returns for that row.
    """
    metadata = {
        "old-agent": {"id": "old-agent", "provider": provider},
        "old-claude": {"id": "old-claude", "provider": "claude_code"},
    }
    events = MagicMock()
    events.provider_manager.cleanup_provider.return_value = cleanup_done
    monkeypatch.setattr(
        terminal_service,
        "list_terminals_by_session",
        lambda _session_name: [{"id": terminal_id} for terminal_id in metadata],
    )
    monkeypatch.setattr(terminal_service, "get_terminal_metadata", metadata.get)
    monkeypatch.setattr(
        terminal_service, "should_retain_deferred_failure_tombstone", lambda *_args: False
    )
    monkeypatch.setattr(terminal_service, "provider_manager", events.provider_manager)
    monkeypatch.setattr(terminal_service, "delete_terminal_row", events.delete_terminal_row)

    with caplog.at_level(logging.WARNING, logger=terminal_service.__name__):
        terminal_service._purge_stale_session_rows_for_recreate("cao-reused")

    delete_agent, delete_claude = (
        call.delete_terminal_row(
            terminal_id, metadata[terminal_id], registry=None, end_reason="stale_cleanup"
        )
        for terminal_id in metadata
    )
    assert events.mock_calls == [
        call.provider_manager.cleanup_provider("old-agent"),
        *([delete_agent] if cleanup_done else []),
        delete_claude,
    ]
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len([w for w in warnings if "old-agent" in w]) == (0 if cleanup_done else 1)


@pytest.mark.parametrize("provider", ["grok_cli", "vibe"])
def test_recreate_purge_runs_provider_cleanup_when_the_reader_does_not_stop(monkeypatch, provider):
    """A stuck FIFO reader keeps the row, but the private launch files still go.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param provider: Provider of the stale row that has private launch files.
    """
    events = MagicMock()
    events.fifo_manager.stop_reader.return_value = False
    events.provider_manager.cleanup_provider.return_value = True
    monkeypatch.setattr(
        terminal_service, "list_terminals_by_session", lambda _session_name: [{"id": "old-agent"}]
    )
    monkeypatch.setattr(
        terminal_service, "get_terminal_metadata", lambda _id: {"id": _id, "provider": provider}
    )
    monkeypatch.setattr(
        terminal_service, "should_retain_deferred_failure_tombstone", lambda *_args: False
    )
    monkeypatch.setattr(terminal_service, "fifo_manager", events.fifo_manager)
    monkeypatch.setattr(terminal_service, "provider_manager", events.provider_manager)
    monkeypatch.setattr(terminal_service, "ephemeral_service", events.ephemeral_service)
    monkeypatch.setattr(terminal_service, "delete_terminal_row", events.delete_terminal_row)

    terminal_service._purge_stale_session_rows_for_recreate("cao-reused")

    assert events.mock_calls == [
        call.fifo_manager.stop_reader("old-agent"),
        call.provider_manager.cleanup_provider("old-agent"),
        call.ephemeral_service.release("old-agent", "terminal_gone"),
    ]
