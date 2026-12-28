"""Tests for the session service."""

import asyncio
import contextlib
import logging
import os
import shlex
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.backends import registry as backend_registry
from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome, TerminalCleanupResult
from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend
from cli_agent_orchestrator.clients import database as db_mod
from cli_agent_orchestrator.clients.database import get_terminal_metadata
from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.services import fifo_reader as fifo_reader_mod
from cli_agent_orchestrator.services import session_service as session_service_mod
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.event_bus import bus
from cli_agent_orchestrator.services.session_service import (
    create_session,
    delete_session,
    get_session,
    list_sessions,
)
from cli_agent_orchestrator.services.status_monitor import status_monitor


class TestCreateSession:
    """Tests for create_session function."""

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    @patch("cli_agent_orchestrator.services.session_service.resolve_provider")
    async def test_create_session_resolves_provider_when_omitted(
        self, mock_resolve, mock_create_terminal, mock_dispatch
    ):
        """When provider is None, resolve_provider is called and its result forwarded."""
        mock_resolve.return_value = "claude_code"
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        await create_session(provider=None, agent_profile="my_agent")

        mock_resolve.assert_called_once_with("my_agent", fallback_provider="kiro_cli")
        call_kwargs = mock_create_terminal.call_args.kwargs
        assert call_kwargs["provider"] == "claude_code"
        assert call_kwargs["defer_init"] is False
        assert call_kwargs["initial_message"] is None
        assert call_kwargs["inject_memory_at_start"] is False
        assert call_kwargs["model"] is None

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_create_session_forwards_caller_id_only_when_set(
        self, mock_create_terminal, mock_dispatch
    ):
        mock_create_terminal.return_value = MagicMock(session_name="cao-test")

        await create_session(provider="claude_code", agent_profile="a", caller_id="abcd1234")
        assert mock_create_terminal.call_args.kwargs["caller_id"] == "abcd1234"

        await create_session(provider="claude_code", agent_profile="a")
        assert "caller_id" not in mock_create_terminal.call_args.kwargs

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_create_session_forwards_start_memory_request(
        self, mock_create_terminal, mock_dispatch
    ):
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        await create_session(
            provider="codex",
            agent_profile="my_agent",
            inject_memory_at_start=True,
        )

        assert mock_create_terminal.call_args.kwargs["inject_memory_at_start"] is True

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    @patch("cli_agent_orchestrator.services.session_service.resolve_provider")
    async def test_create_session_uses_explicit_provider(
        self, mock_resolve, mock_create_terminal, mock_dispatch
    ):
        """When provider is explicitly passed, resolve_provider is NOT called."""
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        await create_session(provider="kiro_cli", agent_profile="my_agent")

        mock_resolve.assert_not_called()
        assert mock_create_terminal.call_args.kwargs["provider"] == "kiro_cli"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_create_session_forwards_launch_payload(
        self, mock_create_terminal, mock_dispatch
    ):
        """A first task selects the existing deferred-init path and reaches
        terminal creation alongside the model override."""
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        await create_session(
            provider="codex",
            agent_profile="my_agent",
            session_name="cao-test",
            initial_message="Review the current change",
            initial_message_orchestration_type=OrchestrationType.SEND_MESSAGE,
            model="gpt-5.1-codex",
        )

        call_kwargs = mock_create_terminal.call_args.kwargs
        assert call_kwargs["new_session"] is True
        assert call_kwargs["defer_init"] is True
        assert call_kwargs["initial_message"] == "Review the current change"
        assert call_kwargs["initial_message_orchestration_type"] == OrchestrationType.SEND_MESSAGE
        assert call_kwargs["model"] == "gpt-5.1-codex"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_create_session_forwards_use_worktree(self, mock_create_terminal, mock_dispatch):
        """Regression (review on PR #634): a fresh session used to drop
        use_worktree silently -- nothing threaded it this far, unlike the
        existing-session terminal-creation path."""
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        await create_session(provider="kiro_cli", agent_profile="my_agent", use_worktree=True)

        assert mock_create_terminal.call_args.kwargs["use_worktree"] is True

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_create_session_use_worktree_defaults_to_false(
        self, mock_create_terminal, mock_dispatch
    ):
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        await create_session(provider="kiro_cli", agent_profile="my_agent")

        assert mock_create_terminal.call_args.kwargs["use_worktree"] is False

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_create_session_forwards_idempotency_key(
        self, mock_create_terminal, mock_dispatch
    ):
        """Review on PR #634, issue #616: forwarded as-is to create_terminal."""
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        await create_session(
            provider="kiro_cli", agent_profile="my_agent", idempotency_key="retry-1"
        )

        assert mock_create_terminal.call_args.kwargs["idempotency_key"] == "retry-1"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_lookup_only_is_forwarded_and_publishes_no_creation_event(
        self, mock_create_terminal, mock_dispatch
    ):
        """Review on PR #773: a lookup resolves an existing terminal, so it
        must not publish post_create_session a second time."""
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        result = await create_session(
            provider="kiro_cli",
            agent_profile="my_agent",
            idempotency_key="retry-1",
            lookup_only=True,
        )

        assert result is mock_terminal
        assert mock_create_terminal.call_args.kwargs["lookup_only"] is True
        mock_dispatch.assert_not_called()

    @pytest.mark.asyncio
    @patch(
        "cli_agent_orchestrator.services.session_service.last_create_was_replay",
        return_value=True,
    )
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_keyed_replay_publishes_no_second_creation_event(
        self, mock_create_terminal, mock_dispatch, _was_replay
    ):
        """A retry that replays an earlier create returns the same terminal;
        the event log must not record a second launch for that session."""
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        result = await create_session(
            provider="kiro_cli", agent_profile="my_agent", idempotency_key="retry-1"
        )

        assert result is mock_terminal
        mock_dispatch.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_ordinary_create_still_publishes_the_creation_event(
        self, mock_create_terminal, mock_dispatch
    ):
        mock_terminal = MagicMock()
        mock_terminal.session_name = "cao-test"
        mock_create_terminal.return_value = mock_terminal

        await create_session(provider="kiro_cli", agent_profile="my_agent")

        assert "lookup_only" not in mock_create_terminal.call_args.kwargs
        assert mock_dispatch.call_args.args[1] == "post_create_session"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_create_session_rejects_orchestration_type_without_message(
        self, mock_create_terminal
    ):
        """An incomplete initial-message payload fails instead of being dropped."""
        with pytest.raises(
            ValueError, match="initial_message_orchestration_type requires initial_message"
        ):
            await create_session(
                provider="codex",
                agent_profile="my_agent",
                initial_message_orchestration_type=OrchestrationType.SEND_MESSAGE,
            )

        mock_create_terminal.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.create_terminal")
    async def test_create_session_rejects_empty_initial_message(self, mock_create_terminal):
        """Direct callers cannot turn an empty first task into deferred initialization."""
        with pytest.raises(ValueError, match="initial_message must not be empty"):
            await create_session(
                provider="codex",
                agent_profile="my_agent",
                initial_message="",
            )

        mock_create_terminal.assert_not_called()


def _swallowed_log(caplog, message):
    """Return the record ``session_service`` emitted for ``message``.

    Selecting by logger name AND message, not by level: a level-only scan
    (``any(r.exc_info for r in caplog.records if r.levelname == ...)``) passes
    when ANY logger emits a record with a traceback at that level, so the
    handler under test can lose its own ``exc_info`` and the assertion still
    holds. ``caplog.text`` does not save it either — traceback text is included
    in ``.text``, so a substring check is satisfiable by the traceback alone.
    """
    return next(
        r
        for r in caplog.records
        if r.name == "cli_agent_orchestrator.services.session_service"
        and r.getMessage().startswith(message)
    )


class TestListSessions:
    """Tests for list_sessions function."""

    class _FakeTmuxClient:
        def __init__(self, sessions, working_directories):
            self._sessions = sessions
            self._working_directories = working_directories
            self.cwd_calls = []

        def list_sessions(self):
            return self._sessions

        def get_pane_working_directory(self, session_name, window_name):
            self.cwd_calls.append((session_name, window_name))
            value = self._working_directories[(session_name, window_name)]
            if isinstance(value, Exception):
                raise value
            return value

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_success(self, mock_get_backend, mock_list_in_sessions):
        """Test listing sessions successfully."""
        mock_get_backend.return_value.list_sessions.return_value = [
            {"id": "cao-session1", "name": "Session 1"},
            {"id": "cao-session2", "name": "Session 2"},
            {"id": "other-session", "name": "Other"},
        ]
        mock_list_in_sessions.return_value = []

        result = list_sessions()

        assert len(result) == 2
        assert all(s["id"].startswith("cao-") for s in result)
        assert all("working_directory" in s for s in result)
        assert all("agent_profile" in s for s in result)

    @patch("cli_agent_orchestrator.services.session_service.get_session_labels")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_attaches_display_label(
        self, mock_get_backend, mock_list_in_sessions, mock_labels
    ):
        """Every listed session carries ``label``: the operator alias, or None."""
        mock_get_backend.return_value.list_sessions.return_value = [
            {"id": "cao-session1", "name": "Session 1"},
            {"id": "cao-session2", "name": "Session 2"},
        ]
        mock_list_in_sessions.return_value = []
        mock_labels.return_value = {"cao-session1": "Nightly triage"}

        result = list_sessions()

        by_id = {s["id"]: s for s in result}
        assert by_id["cao-session1"]["label"] == "Nightly triage"
        assert by_id["cao-session2"]["label"] is None
        # One settings read for the whole listing, not one per session.
        mock_labels.assert_called_once()

    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_empty(self, mock_get_backend):
        """Test listing sessions when none exist."""
        mock_get_backend.return_value.list_sessions.return_value = []

        result = list_sessions()

        assert result == []

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_no_cao_sessions(self, mock_get_backend, mock_list_in_sessions):
        """Test listing sessions when no CAO sessions exist."""
        mock_get_backend.return_value.list_sessions.return_value = [
            {"id": "other-session1", "name": "Other 1"},
            {"id": "other-session2", "name": "Other 2"},
        ]

        result = list_sessions()

        assert result == []
        mock_list_in_sessions.assert_not_called()

    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_error(self, mock_get_backend):
        """Test listing sessions with error."""
        mock_get_backend.return_value.list_sessions.side_effect = Exception("Tmux error")

        result = list_sessions()

        assert result == []

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_prefers_persisted_working_directory(
        self, mock_get_backend, mock_list_in_sessions
    ):
        """Launch-time cwd from terminal metadata is the preferred ownership signal."""
        fake_client = self._FakeTmuxClient(
            [{"id": "cao-owned", "name": "cao-owned", "status": "detached"}],
            {("cao-owned", "developer-abcd"): AssertionError("pane cwd should not be used")},
        )
        mock_get_backend.return_value = TmuxBackend(client=fake_client)
        mock_list_in_sessions.return_value = [
            {
                "id": "term1",
                "tmux_session": "cao-owned",
                "tmux_window": "developer-abcd",
                "agent_profile": "developer",
                "working_directory": "/launch/project",
            }
        ]

        result = list_sessions()

        assert result == [
            {
                "id": "cao-owned",
                "name": "cao-owned",
                "status": "detached",
                "agent_profile": "developer",
                "working_directory": "/launch/project",
                "label": None,
            }
        ]
        assert fake_client.cwd_calls == []

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_falls_back_to_pane_working_directory(
        self, mock_get_backend, mock_list_in_sessions
    ):
        """When no launch cwd is stored, list_sessions resolves the pane cwd."""
        fake_client = self._FakeTmuxClient(
            [{"id": "cao-owned", "name": "cao-owned", "status": "detached"}],
            {("cao-owned", "developer-abcd"): "/pane/project"},
        )
        mock_get_backend.return_value = TmuxBackend(client=fake_client)
        mock_list_in_sessions.return_value = [
            {
                "id": "term1",
                "tmux_session": "cao-owned",
                "tmux_window": "developer-abcd",
                "agent_profile": "developer",
                "working_directory": None,
            }
        ]

        result = list_sessions()

        assert result[0]["working_directory"] == "/pane/project"
        assert result[0]["agent_profile"] == "developer"
        assert fake_client.cwd_calls == [("cao-owned", "developer-abcd")]

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_keeps_session_when_working_directory_unresolvable(
        self, mock_get_backend, mock_list_in_sessions
    ):
        """A cwd resolution failure affects only that field, not the session list."""
        fake_client = self._FakeTmuxClient(
            [{"id": "cao-owned", "name": "cao-owned", "status": "detached"}],
            {("cao-owned", "developer-abcd"): RuntimeError("pane unavailable")},
        )
        mock_get_backend.return_value = TmuxBackend(client=fake_client)
        mock_list_in_sessions.return_value = [
            {
                "id": "term1",
                "tmux_session": "cao-owned",
                "tmux_window": "developer-abcd",
                "agent_profile": "developer",
                "working_directory": None,
            }
        ]

        result = list_sessions()

        assert len(result) == 1
        assert result[0]["id"] == "cao-owned"
        assert result[0]["working_directory"] is None
        assert result[0]["agent_profile"] == "developer"

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_handles_orphaned_tmux_session(
        self, mock_get_backend, mock_list_in_sessions
    ):
        """A tmux session with no DB terminals still lists (null metadata)."""
        fake_client = self._FakeTmuxClient(
            [{"id": "cao-orphaned", "name": "Orphaned", "status": "active"}],
            {},
        )
        mock_get_backend.return_value = TmuxBackend(client=fake_client)
        mock_list_in_sessions.return_value = []

        result = list_sessions()

        assert len(result) == 1
        assert result[0]["id"] == "cao-orphaned"
        assert result[0]["working_directory"] is None
        assert result[0]["agent_profile"] is None

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_lists_a_session_with_no_terminal_rows(
        self, mock_get_backend, mock_list_in_sessions
    ):
        """A session absent from the terminal read still lists, with null metadata.

        Previously this mocked a per-session query that raised for the second
        session. With one bulk read there is no per-session failure to simulate:
        the read either succeeds (this test — ``cao-bad`` simply has no rows) or
        fails wholesale (``test_list_sessions_survives_a_failed_bulk_terminal_read``).
        """
        fake_client = self._FakeTmuxClient(
            [
                {"id": "cao-good", "name": "Good", "status": "active"},
                {"id": "cao-bad", "name": "Bad", "status": "active"},
            ],
            {("cao-good", "win-good"): "/home/user/project"},
        )
        mock_get_backend.return_value = TmuxBackend(client=fake_client)
        mock_list_in_sessions.return_value = [
            {
                "id": "term-good",
                "tmux_session": "cao-good",
                "tmux_window": "win-good",
                "agent_profile": "developer",
                "working_directory": None,
            }
        ]

        result = list_sessions()

        assert len(result) == 2
        assert result[0]["id"] == "cao-good"
        assert result[0]["working_directory"] == "/home/user/project"
        assert result[0]["agent_profile"] == "developer"
        assert result[1]["id"] == "cao-bad"
        assert result[1]["working_directory"] is None
        assert result[1]["agent_profile"] is None

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_ignores_none_id_without_blanking_result(
        self, mock_get_backend, mock_list_in_sessions
    ):
        """A backend row with id=None should be skipped without blanking valid rows."""
        mock_get_backend.return_value.list_sessions.return_value = [
            {"id": None, "name": "Bad"},
            {"id": "cao-good", "name": "Good"},
        ]
        mock_list_in_sessions.return_value = []

        result = list_sessions()

        assert result == [
            {
                "id": "cao-good",
                "name": "Good",
                "working_directory": None,
                "agent_profile": None,
                "label": None,
            }
        ]

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_uses_one_terminal_for_profile_and_directory(
        self, mock_get_backend, mock_list_in_sessions
    ):
        """Ownership metadata should not mix profile and cwd from different terminals."""
        fake_client = self._FakeTmuxClient(
            [{"id": "cao-owned", "name": "cao-owned", "status": "detached"}],
            {("cao-owned", "developer-abcd"): "/pane/developer"},
        )
        mock_get_backend.return_value = TmuxBackend(client=fake_client)
        mock_list_in_sessions.return_value = [
            {
                "id": "term1",
                "tmux_session": "cao-owned",
                "tmux_window": "developer-abcd",
                "agent_profile": "developer",
                "working_directory": None,
            },
            {
                "id": "term2",
                "tmux_session": "cao-owned",
                "tmux_window": "reviewer-efgh",
                "agent_profile": None,
                "working_directory": "/launch/reviewer",
            },
        ]

        result = list_sessions()

        assert result[0]["agent_profile"] == "developer"
        assert result[0]["working_directory"] == "/pane/developer"
        assert fake_client.cwd_calls == [("cao-owned", "developer-abcd")]

    # ── The terminal read scales with neither session count nor table size ──
    #
    # Issue #629. These assert the PROPERTY, not which function gets called: a
    # pin on `list_terminals_in_sessions.call_count == 1` would have to be
    # deleted by anyone changing the read's shape again, which makes it a
    # restatement of the implementation rather than a guard on its behaviour.

    @pytest.mark.parametrize("session_count", [1, 3, 30])
    def test_terminal_read_count_does_not_grow_with_session_count(self, session_count, monkeypatch):
        """Listing N sessions must not cost O(N) terminal reads.

        Regression guard for the N+1: enrichment used to issue one
        ``list_terminals_by_session`` per tmux session, so a shared cao-server
        paid a query per session every time this path was polled. Counting reads
        across several session counts is what catches a reintroduction, however
        it is spelled.
        """
        reads: list = []

        def _counting_read(names):
            reads.append(list(names))
            return [
                {
                    "id": f"term{n}",
                    "tmux_session": f"cao-session{n}",
                    "tmux_window": f"developer-{n}",
                    "agent_profile": "developer",
                    "working_directory": f"/project/{n}",
                }
                for n in range(session_count)
            ]

        def _boom(session_name):
            raise AssertionError(f"per-session query reintroduced for {session_name}")

        monkeypatch.setattr(session_service_mod, "list_terminals_in_sessions", _counting_read)
        monkeypatch.setattr(session_service_mod, "list_terminals_by_session", _boom)
        monkeypatch.setattr(
            session_service_mod,
            "get_backend",
            lambda: MagicMock(
                list_sessions=lambda: [
                    {"id": f"cao-session{n}", "name": f"Session {n}"} for n in range(session_count)
                ]
            ),
        )

        result = list_sessions()

        assert len(result) == session_count
        # One read, whatever N is -- and no per-session query (``_boom``).
        assert len(reads) == 1
        # Each session gets ITS OWN terminal's metadata, not the first row of
        # the batch: the grouping has to key on tmux_session.
        assert [s["working_directory"] for s in result] == [
            f"/project/{n}" for n in range(session_count)
        ]

    def test_terminal_read_is_bounded_to_the_live_sessions(self, monkeypatch):
        """The read must ask only for sessions tmux actually reports.

        Rows for sessions tmux no longer reports are only swept by
        ``cleanup_service.cleanup_old_data``, which runs at server startup, so a
        long-uptime server accumulates them indefinitely. Reading the whole
        table would make this path scale with that accumulation instead of with
        the sessions being listed -- which measured *slower* than the
        per-session version it replaced once enough rows had piled up.
        """
        requested: list = []

        def _capturing_read(names):
            requested.append(sorted(names))
            return []

        monkeypatch.setattr(session_service_mod, "list_terminals_in_sessions", _capturing_read)
        monkeypatch.setattr(
            session_service_mod,
            "get_backend",
            lambda: MagicMock(
                list_sessions=lambda: [
                    {"id": "cao-alpha", "name": "cao-alpha"},
                    {"id": "cao-beta", "name": "cao-beta"},
                    {"id": "other-not-ours", "name": "other-not-ours"},
                ]
            ),
        )

        list_sessions()

        # Only the live CAO sessions -- not the foreign session, and crucially
        # not an unbounded "everything in the table" read.
        assert requested == [["cao-alpha", "cao-beta"]]

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_groups_bulk_read_by_session(
        self, mock_get_backend, mock_list_in_sessions
    ):
        """A flat terminal read is bucketed per session, ignoring foreign rows."""
        mock_get_backend.return_value.list_sessions.return_value = [
            {"id": "cao-alpha", "name": "cao-alpha"},
            {"id": "cao-beta", "name": "cao-beta"},
        ]
        mock_list_in_sessions.return_value = [
            # Interleaved, and including a row for a session tmux no longer
            # reports plus one with no tmux_session at all.
            {
                "id": "t-beta",
                "tmux_session": "cao-beta",
                "tmux_window": "w",
                "agent_profile": "reviewer",
                "working_directory": "/beta",
            },
            {
                "id": "t-orphan",
                "tmux_session": "cao-gone",
                "tmux_window": "w",
                "agent_profile": "ghost",
                "working_directory": "/gone",
            },
            {
                "id": "t-alpha",
                "tmux_session": "cao-alpha",
                "tmux_window": "w",
                "agent_profile": "developer",
                "working_directory": "/alpha",
            },
            {
                "id": "t-nosession",
                "tmux_session": None,
                "tmux_window": "w",
                "agent_profile": "nobody",
                "working_directory": "/nowhere",
            },
        ]

        result = list_sessions()

        by_id = {s["id"]: s for s in result}
        assert by_id["cao-alpha"]["agent_profile"] == "developer"
        assert by_id["cao-alpha"]["working_directory"] == "/alpha"
        assert by_id["cao-beta"]["agent_profile"] == "reviewer"
        assert by_id["cao-beta"]["working_directory"] == "/beta"
        assert "cao-gone" not in by_id

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_sessions_survives_a_failed_bulk_terminal_read(
        self, mock_get_backend, mock_list_in_sessions, caplog
    ):
        """A DB failure degrades ownership fields, it does not blank the list.

        Collapsing N queries into one concentrates the failure, so the swallow
        matters more than it did: losing the metadata read must still return
        every session rather than an empty list.
        """
        mock_get_backend.return_value.list_sessions.return_value = [
            {"id": "cao-one", "name": "cao-one"},
            {"id": "cao-two", "name": "cao-two"},
        ]
        mock_list_in_sessions.side_effect = RuntimeError("database is locked")

        with caplog.at_level(logging.WARNING):
            result = list_sessions()

        assert [s["id"] for s in result] == ["cao-one", "cao-two"]
        assert all(s["agent_profile"] is None for s in result)
        assert all(s["working_directory"] is None for s in result)
        # The traceback must survive the swallow, or a DB problem here is
        # undiagnosable without reproducing locally.
        assert "database is locked" in caplog.text
        assert _swallowed_log(caplog, "Failed to load terminal metadata").exc_info

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_in_sessions")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_unresolvable_pane_directory_logs_a_traceback(
        self, mock_get_backend, mock_list_in_sessions, caplog
    ):
        """The pane-cwd fallback's swallowed failure also keeps its traceback."""
        fake_client = self._FakeTmuxClient(
            [{"id": "cao-owned", "name": "cao-owned"}],
            {("cao-owned", "developer-abcd"): OSError("pane vanished")},
        )
        mock_get_backend.return_value = TmuxBackend(client=fake_client)
        mock_list_in_sessions.return_value = [
            {
                "id": "term1",
                "tmux_session": "cao-owned",
                "tmux_window": "developer-abcd",
                "agent_profile": "developer",
                "working_directory": None,
            }
        ]

        with caplog.at_level(logging.WARNING):
            result = list_sessions()

        assert result[0]["working_directory"] is None
        assert result[0]["agent_profile"] == "developer"
        assert "pane vanished" in caplog.text
        assert _swallowed_log(caplog, "Failed to resolve working directory").exc_info

    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_whole_listing_failure_logs_a_traceback(self, mock_get_backend, caplog):
        """The outer handler keeps its traceback too — it blanks the ENTIRE response.

        The two tests above cover the WARNING-level handlers, which degrade one
        session's metadata. This one covers the ERROR-level net around the whole
        function: callers get `[]` and cannot tell "no sessions" from "the
        backend failed", so the traceback in the log is the only evidence the
        failure happened at all.
        """
        mock_get_backend.return_value.list_sessions.side_effect = RuntimeError("tmux is gone")

        with caplog.at_level(logging.ERROR):
            result = list_sessions()

        assert result == []
        assert "tmux is gone" in caplog.text
        assert _swallowed_log(caplog, "Failed to list sessions").exc_info


class TestStaleLabelIsNotInheritedByANewSession:
    """haofeif, PR #1036 review, P3-2 (+1 plauzy): labels are keyed by session
    NAME in settings.json and outlive the server, but only ``delete_session``
    and an explicit empty-label POST removed one. A session that ends any other
    way -- ``delete_terminal`` killing the last window, a flow run recycling its
    session, the herdr reconcile, a tmux or host restart -- left its label
    behind, and the next session created with that name showed it.

    The locked ``new_session`` branch of ``create_terminal`` already wiped the
    name's stale forwarded-env mapping; it now wipes the label in the same
    place, through ``_clear_stale_session_state``.
    """

    @pytest.fixture
    def create_harness(self, kiro_agent_store_not_under_test):
        """``create_terminal`` with a mocked backend, stopped at the tmux create.

        The clear runs before the backend is asked for anything, so raising
        there proves the clear happened without standing up tmux or a provider.
        Same seams as ``test_working_directory_point_of_use.py``, including the
        opt-out of the Kiro agent-store check (#1074): ``kiro_cli`` is a
        stand-in here and "developer" is not an installed Kiro agent.
        """
        from cli_agent_orchestrator.models.agent_profile import AgentProfile

        ts = "cli_agent_orchestrator.services.terminal_service"
        with (
            patch(f"{ts}.db_delete_terminal"),
            patch("cli_agent_orchestrator.backends.registry._backend") as backend,
            patch(f"{ts}.generate_window_name", return_value="developer-abcd"),
            patch(f"{ts}.generate_terminal_id", return_value="test1234"),
            patch(f"{ts}.agent_profiles.load_agent_profile") as load_profile,
        ):
            load_profile.return_value = AgentProfile(name="developer", description="Developer")
            backend.session_exists.return_value = False
            backend.create_session.side_effect = RuntimeError("stop at the tmux create")
            yield backend

    @pytest.mark.asyncio
    async def test_a_label_left_by_a_session_that_died_is_cleared_at_create(
        self, create_harness, real_session_db
    ):
        from cli_agent_orchestrator.services.settings_service import (
            get_session_labels,
            set_session_label,
        )

        # An operator labels cao-review, then the host restarts: tmux loses the
        # session, delete_session never runs, and the label stays on disk.
        set_session_label("cao-review", "Nightly triage")
        assert get_session_labels() == {"cao-review": "Nightly triage"}

        with pytest.raises(RuntimeError, match="stop at the tmux create"):
            await terminal_service.create_terminal(
                "kiro_cli",
                "developer",
                session_name="cao-review",
                new_session=True,
            )

        assert get_session_labels() == {}
        # ...so the listing an operator actually reads shows no label. GET
        # /sessions is this function plus serialization.
        with (
            patch("cli_agent_orchestrator.services.session_service.get_backend") as get_backend,
            patch(
                "cli_agent_orchestrator.services.session_service.list_terminals_in_sessions",
                return_value=[],
            ),
        ):
            get_backend.return_value.list_sessions.return_value = [
                {"id": "cao-review", "name": "cao-review"}
            ]
            listed = list_sessions()
        assert [s["label"] for s in listed] == [None]

    @pytest.mark.asyncio
    async def test_joining_an_existing_session_keeps_its_label(
        self, create_harness, real_session_db
    ):
        """The clear belongs to the new-session branch only: adding a window to
        a live session must not wipe the label its operator set."""
        from cli_agent_orchestrator.services.settings_service import (
            get_session_labels,
            set_session_label,
        )

        set_session_label("cao-review", "Nightly triage")
        create_harness.session_exists.return_value = True
        create_harness.create_window.side_effect = RuntimeError("stop at the tmux create")

        with pytest.raises(RuntimeError, match="stop at the tmux create"):
            await terminal_service.create_terminal(
                "kiro_cli",
                "developer",
                session_name="cao-review",
                new_session=False,
            )

        assert get_session_labels() == {"cao-review": "Nightly triage"}

    @pytest.mark.asyncio
    async def test_an_unreadable_settings_file_is_a_warning_not_a_failed_create(
        self, create_harness, real_session_db, caplog
    ):
        """Teardown's judgement, applied here (plauzy, #724 review, item 4):
        nothing was written and nothing was lost, so refusing to launch the
        session over it would be the worse outcome."""
        from cli_agent_orchestrator.services import settings_service

        settings_service.SETTINGS_FILE.mkdir()  # the autouse fixture points this at tmp_path

        with caplog.at_level(logging.WARNING):
            with pytest.raises(RuntimeError, match="stop at the tmux create"):
                await terminal_service.create_terminal(
                    "kiro_cli",
                    "developer",
                    session_name="cao-review",
                    new_session=True,
                )

        assert "Not clearing a stale label for cao-review" in caplog.text
        assert settings_service.SETTINGS_FILE.is_dir()


@pytest.fixture
def real_session_db(tmp_path, monkeypatch):
    """Route terminal metadata to a per-test real SQLite database."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'session-ownership.db'}",
        connect_args={"check_same_thread": False},
    )
    db_mod.Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(autocommit=False, autoflush=False, bind=engine),
    )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def real_tmux_backend(tmp_path, monkeypatch):
    """Use a real tmux backend while keeping FIFO files in pytest's temp area."""
    fifo_dir = Path(os.path.realpath(tmp_path / "fifos"))
    fifo_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(terminal_service, "FIFO_DIR", fifo_dir)
    monkeypatch.setattr(fifo_reader_mod, "FIFO_DIR", fifo_dir)

    backend = TmuxBackend()
    monkeypatch.setattr(backend_registry, "_backend", backend)
    return backend


@pytest_asyncio.fixture
async def running_status_monitor():
    """Run the in-process status monitor used by mock_cli initialization."""
    loop = asyncio.get_running_loop()
    bus.set_loop(loop)
    task = asyncio.create_task(status_monitor.run())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        bus.set_loop(None)


def _session_suffix() -> str:
    return f"ownership-{uuid.uuid4().hex[:8]}"


async def _wait_for_pane_directory(backend, session_name: str, window_name: str, expected: str):
    deadline = asyncio.get_running_loop().time() + 8
    while asyncio.get_running_loop().time() < deadline:
        if backend.get_pane_working_directory(session_name, window_name) == expected:
            return
        await asyncio.sleep(0.2)
    assert backend.get_pane_working_directory(session_name, window_name) == expected


@pytest.mark.integration
class TestSessionOwnershipIntegration:
    """Regression tests for list_sessions ownership metadata persistence."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "working_directory",
        [None, "."],
        ids=["omitted-working-directory", "relative-dot-working-directory"],
    )
    async def test_create_terminal_persists_effective_cwd_and_list_sessions_does_not_drift(
        self,
        working_directory,
        tmp_path,
        monkeypatch,
        real_session_db,
        real_tmux_backend,
        running_status_monitor,
    ):
        project = tmp_path / "project"
        drift = tmp_path / "drift"
        project.mkdir()
        drift.mkdir()
        monkeypatch.chdir(project)
        expected = os.path.realpath(project)
        session_name = _session_suffix()
        terminal = None

        try:
            terminal = await terminal_service.create_terminal(
                provider="mock_cli",
                agent_profile="developer",
                session_name=session_name,
                new_session=True,
                working_directory=working_directory,
            )

            metadata = get_terminal_metadata(terminal.id)
            assert metadata is not None
            assert metadata["working_directory"] == expected

            real_tmux_backend.send_keys(terminal.session_name, terminal.name, "/exit")
            await asyncio.sleep(0.5)
            real_tmux_backend.send_keys(
                terminal.session_name,
                terminal.name,
                f"cd {shlex.quote(str(drift))}",
            )
            await _wait_for_pane_directory(
                real_tmux_backend,
                terminal.session_name,
                terminal.name,
                os.path.realpath(drift),
            )

            sessions = {s["id"]: s for s in list_sessions()}
            assert sessions[terminal.session_name]["working_directory"] == expected
            assert sessions[terminal.session_name]["agent_profile"] == "developer"
        finally:
            if terminal is not None:
                with contextlib.suppress(Exception):
                    delete_session(terminal.session_name)

    @pytest.mark.asyncio
    async def test_same_name_relaunch_purges_stale_terminal_metadata(
        self,
        tmp_path,
        real_session_db,
        real_tmux_backend,
        running_status_monitor,
    ):
        old_project = tmp_path / "old-project"
        new_project = tmp_path / "new-project"
        old_project.mkdir()
        new_project.mkdir()
        session_name = _session_suffix()
        live_session_name = f"cao-{session_name}"

        first = await create_session(
            provider="mock_cli",
            agent_profile="developer",
            session_name=session_name,
            working_directory=str(old_project),
        )
        real_tmux_backend.kill_session(first.session_name)
        terminal_service.fifo_manager.stop_reader(first.id)
        terminal_service.status_monitor.clear_terminal(first.id)
        terminal_service.provider_manager.cleanup_provider(first.id)

        second = None
        try:
            second = await create_session(
                provider="mock_cli",
                agent_profile="reviewer",
                session_name=session_name,
                working_directory=str(new_project),
            )

            sessions = {s["id"]: s for s in list_sessions()}
            assert sessions[live_session_name]["working_directory"] == os.path.realpath(new_project)
            assert sessions[live_session_name]["agent_profile"] == "reviewer"
        finally:
            if second is not None:
                with contextlib.suppress(Exception):
                    delete_session(second.session_name)


@pytest.fixture
def pending_inbox_summaries():
    with patch.object(
        session_service_mod, "get_pending_inbox_summaries", return_value={}
    ) as counts:
        yield counts


@pytest.mark.usefixtures("pending_inbox_summaries")
class TestGetSessionMasksPendingDelivery:
    """#566: the masking WIRING here, not just ``reported_status`` in isolation.

    ``TestReportedStatusMasking`` pins the function; nothing pinned that
    ``get_session`` actually calls it. Deleting the call left 162 tests passing
    (gutosantos82's mutation check), so the whole invariant -- a terminal whose
    accepted initial message is undelivered must never read completable anywhere a
    client can see it -- rested on an unguarded call site. ``GET /sessions/{name}``
    is one of the three outward surfaces, reached by ``examples/deploy/fleet/panel`` and
    by ``ops_mcp_server.get_session_info``.
    """

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_pending_delivery_is_masked_in_the_session_listing(
        self, mock_get_backend, mock_list_terminals
    ):
        from cli_agent_orchestrator.models.terminal import TerminalStatus
        from cli_agent_orchestrator.services import terminal_service

        mock_get_backend.return_value.session_exists.return_value = True
        mock_get_backend.return_value.list_sessions.return_value = [
            {"id": "cao-test", "name": "Test Session"}
        ]
        mock_list_terminals.return_value = [
            {"id": "pend1234", "session": "cao-test"},
            {"id": "free5678", "session": "cao-test"},
        ]

        fake_monitor = MagicMock()
        fake_monitor.get_status.return_value = TerminalStatus.IDLE

        # Only pend1234 has an undelivered initial message.
        with (
            patch.object(terminal_service, "_pending_initial_delivery", {"pend1234"}),
            patch("cli_agent_orchestrator.services.status_monitor.status_monitor", fake_monitor),
        ):
            result = get_session("cao-test")

        by_id = {term["id"]: term["status"] for term in result["terminals"]}
        assert by_id["pend1234"] == TerminalStatus.UNKNOWN.value, (
            "get_session reported a completable status for a terminal whose initial "
            "message has not been dispatched -- the mask is not wired into this surface, "
            "so a client polling GET /sessions/{name} can still conclude 'done'"
        )
        assert (
            by_id["free5678"] == TerminalStatus.IDLE.value
        ), "masking leaked to a terminal with no pending delivery; it is per-terminal"


@pytest.mark.usefixtures("pending_inbox_summaries")
class TestGetSession:
    """Tests for get_session function."""

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_success(self, mock_get_backend, mock_list_terminals):
        """Test getting session successfully."""
        mock_get_backend.return_value.session_exists.return_value = True
        mock_get_backend.return_value.list_sessions.return_value = [
            {"id": "cao-test", "name": "Test Session"}
        ]
        mock_list_terminals.return_value = [{"id": "terminal1", "session": "cao-test"}]

        result = get_session("cao-test")

        assert result["session"]["id"] == "cao-test"
        assert len(result["terminals"]) == 1
        mock_get_backend.return_value.session_exists.assert_called_once_with("cao-test")

    @patch("cli_agent_orchestrator.services.session_service.get_session_labels")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_attaches_display_label(
        self, mock_get_backend, mock_list_terminals, mock_labels
    ):
        mock_get_backend.return_value.session_exists.return_value = True
        mock_get_backend.return_value.list_sessions.return_value = [{"id": "cao-test"}]
        mock_list_terminals.return_value = []
        mock_labels.return_value = {"cao-test": "Nightly triage"}

        assert get_session("cao-test")["session"]["label"] == "Nightly triage"

        mock_labels.return_value = {}
        assert get_session("cao-test")["session"]["label"] is None

    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor.get_status")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_enriches_terminals_with_live_status(
        self, mock_get_backend, mock_list_terminals, mock_get_status
    ):
        """Each terminal should carry its live status (consumed by the web UI
        and the cao-ops-mcp get_session_info tool an external supervisor polls)."""
        from cli_agent_orchestrator.models.terminal import TerminalStatus

        mock_get_backend.return_value.session_exists.return_value = True
        mock_get_backend.return_value.list_sessions.return_value = [{"id": "cao-test"}]
        mock_list_terminals.return_value = [
            {"id": "term-a", "tmux_session": "cao-test"},
            {"id": "term-b", "tmux_session": "cao-test"},
        ]
        mock_get_status.side_effect = lambda tid: {
            "term-a": TerminalStatus.PROCESSING,
            "term-b": TerminalStatus.COMPLETED,
        }[tid]

        result = get_session("cao-test")

        assert result["terminals"][0]["status"] == "processing"
        assert result["terminals"][1]["status"] == "completed"

    @patch("cli_agent_orchestrator.services.session_service.get_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor.get_status")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_prefers_durable_deferred_failure_over_live_status(
        self, mock_get_backend, mock_list_terminals, mock_get_status, mock_failure
    ):
        mock_get_backend.return_value.session_exists.return_value = True
        mock_get_backend.return_value.list_sessions.return_value = [{"id": "cao-test"}]
        mock_list_terminals.return_value = [
            {
                "id": "term-a",
                "tmux_session": "cao-test",
                "deferred_init_failure": {
                    "phase": "deferred_init",
                    "kind": "provider_init_error",
                    "message": "workspace trust required",
                },
            }
        ]
        mock_failure.return_value = mock_list_terminals.return_value[0]["deferred_init_failure"]
        mock_get_backend.return_value.cleanup_terminal_exact.return_value = TerminalCleanupResult(
            TerminalCleanupOutcome.STILL_PRESENT
        )

        result = get_session("cao-test")

        assert result["terminals"][0]["status"] == "error"
        assert result["terminals"][0]["deferred_init_failure"]["message"] == (
            "workspace trust required"
        )
        mock_get_status.assert_not_called()

    @patch("cli_agent_orchestrator.services.session_service.get_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor.get_status")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_filters_old_failure_tombstone_when_replacement_is_live(
        self, mock_get_backend, mock_list_terminals, mock_get_status, mock_failure
    ):
        mock_get_backend.return_value.session_exists.return_value = True
        mock_get_backend.return_value.list_sessions.return_value = [{"id": "cao-reused"}]
        mock_list_terminals.return_value = [
            {
                "id": "old-failed",
                "tmux_session": "cao-reused",
                "deferred_init_failure": {"message": "trust required"},
                "deferred_init_runtime_reclaimed": True,
                "session_incarnation_id": "inc-old",
            },
            {
                "id": "new-live",
                "tmux_session": "cao-reused",
                "deferred_init_failure": None,
                "deferred_init_runtime_reclaimed": False,
                "session_incarnation_id": "inc-new",
            },
        ]
        mock_failure.side_effect = lambda terminal_id, candidate=None: (
            {"message": "trust required"} if terminal_id == "old-failed" else None
        )
        mock_get_status.return_value.value = "idle"

        result = get_session("cao-reused")

        assert [terminal["id"] for terminal in result["terminals"]] == ["new-live"]
        assert result["terminals"][0]["status"] == "idle"

    @patch("cli_agent_orchestrator.services.session_service.get_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor.get_status")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_keeps_failed_sibling_from_current_incarnation(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_get_status,
        mock_failure,
        pending_inbox_summaries,
    ):
        """A failed worker from the current live incarnation remains visible.

        Before durable incarnation identity, the presence of any healthy row
        caused get_session() to drop every retained failure sharing the reusable
        session label, including a sibling that failed inside the SAME session.
        """

        mock_get_backend.return_value.session_exists.return_value = True
        mock_get_backend.return_value.list_sessions.return_value = [{"id": "cao-current"}]
        failure = {
            "phase": "deferred_init",
            "kind": "provider_init_error",
            "message": "worker failed",
        }
        mock_list_terminals.return_value = [
            {
                "id": "conductor",
                "tmux_session": "cao-current",
                "deferred_init_failure": None,
                "deferred_init_runtime_reclaimed": False,
                "session_incarnation_id": "inc-current",
            },
            {
                "id": "failed-worker",
                "tmux_session": "cao-current",
                "deferred_init_failure": failure,
                "deferred_init_runtime_reclaimed": True,
                "session_incarnation_id": "inc-current",
            },
            {
                "id": "old-failed",
                "tmux_session": "cao-current",
                "deferred_init_failure": {"message": "old generation"},
                "deferred_init_runtime_reclaimed": True,
                "session_incarnation_id": "inc-old",
            },
        ]
        mock_failure.side_effect = lambda terminal_id, candidate=None: {
            "failed-worker": failure,
            "old-failed": {"message": "old generation"},
        }.get(terminal_id)
        mock_get_status.return_value.value = "idle"

        metadata_before = [dict(t) for t in mock_list_terminals.return_value[:2]]
        oldest = datetime(2026, 1, 1, tzinfo=timezone.utc)
        pending_inbox_summaries.return_value = {
            "conductor": (123, oldest),
            "old-failed": (9, oldest),
        }
        result = get_session("cao-current")
        pending_inbox_summaries.assert_called_once_with(["conductor", "failed-worker"])
        assert [t["pending_inbox_count"] for t in result["terminals"]] == [123, 0]
        assert [t["oldest_pending_inbox_at"] for t in result["terminals"]] == [
            oldest.isoformat(),
            None,
        ]
        for actual, original in zip(result["terminals"], metadata_before):
            assert {key: actual[key] for key in original} == original

        assert [terminal["id"] for terminal in result["terminals"]] == [
            "conductor",
            "failed-worker",
        ]
        assert result["terminals"][0]["status"] == "idle"
        assert result["terminals"][1]["status"] == "error"
        assert result["terminals"][1]["deferred_init_failure"] == failure

    @patch("cli_agent_orchestrator.services.session_service.get_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_current_session_terminals_filters_old_incarnation(
        self, mock_get_backend, mock_list_terminals, mock_failure
    ):
        mock_get_backend.return_value.session_exists_strict.return_value = True
        current_failure = {"message": "current worker failed"}
        mock_list_terminals.return_value = [
            {
                "id": "old-failed",
                "deferred_init_failure": {"message": "old failure"},
                "deferred_init_runtime_reclaimed": True,
                "session_incarnation_id": "inc-old",
            },
            {
                "id": "current-live",
                "deferred_init_failure": None,
                "deferred_init_runtime_reclaimed": False,
                "session_incarnation_id": "inc-current",
            },
            {
                "id": "current-failed",
                "deferred_init_failure": current_failure,
                "deferred_init_runtime_reclaimed": True,
                "session_incarnation_id": "inc-current",
            },
        ]
        mock_failure.side_effect = lambda terminal_id, candidate=None: {
            "old-failed": {"message": "old failure"},
            "current-failed": current_failure,
        }.get(terminal_id)

        rows = session_service_mod.list_current_session_terminals("cao-reused")

        assert [row["id"] for row in rows] == ["current-live", "current-failed"]

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_list_current_session_terminals_returns_raw_rows_when_backend_is_absent(
        self, mock_get_backend, mock_list_terminals
    ):
        mock_get_backend.return_value.session_exists_strict.return_value = False
        raw_rows = [
            {
                "id": "old-failed",
                "deferred_init_failure": {"message": "old failure"},
                "deferred_init_runtime_reclaimed": True,
                "session_incarnation_id": "inc-old",
            }
        ]
        mock_list_terminals.return_value = raw_rows

        rows = session_service_mod.list_current_session_terminals("cao-gone")

        assert rows == raw_rows

    @patch("cli_agent_orchestrator.services.session_service.get_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor.get_status")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_returns_terminated_tombstone_after_backend_session_is_gone(
        self, mock_get_backend, mock_list_terminals, mock_get_status, mock_failure
    ):
        mock_get_backend.return_value.session_exists.return_value = False
        failure = {
            "phase": "deferred_init",
            "kind": "provider_init_error",
            "message": "workspace trust required",
        }
        mock_list_terminals.return_value = [
            {
                "id": "term-a",
                "tmux_session": "cao-gone",
                "deferred_init_failure": failure,
            }
        ]
        mock_failure.return_value = failure

        result = get_session("cao-gone")
        assert result["terminals"][0]["pending_inbox_count"] == 0

        assert result["session"] == {
            "id": "cao-gone",
            "name": "cao-gone",
            "status": "terminated",
            "label": None,
        }
        assert result["terminals"][0]["status"] == "error"
        assert result["terminals"][0]["deferred_init_failure"] == failure
        mock_get_backend.return_value.list_sessions.assert_not_called()
        mock_get_status.assert_not_called()

    @patch("cli_agent_orchestrator.services.session_service.get_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_missing_backend_without_tombstone_stays_not_found(
        self, mock_get_backend, mock_list_terminals, mock_failure
    ):
        mock_get_backend.return_value.session_exists.return_value = False
        mock_list_terminals.return_value = [{"id": "term-a", "tmux_session": "cao-gone"}]
        mock_failure.return_value = None

        with pytest.raises(ValueError, match="Session 'cao-gone' not found"):
            get_session("cao-gone")

    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_not_found(self, mock_get_backend):
        """Test getting non-existent session."""
        mock_get_backend.return_value.session_exists.return_value = False

        with pytest.raises(ValueError, match="Session 'cao-nonexistent' not found"):
            get_session("cao-nonexistent")

    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_not_in_list(self, mock_get_backend):
        """Test getting session that exists but not in list."""
        mock_get_backend.return_value.session_exists.return_value = True
        mock_get_backend.return_value.list_sessions.return_value = []

        with pytest.raises(ValueError, match="Session 'cao-test' not found"):
            get_session("cao-test")

    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_get_session_error(self, mock_get_backend):
        """Test getting session with error."""
        mock_get_backend.return_value.session_exists.side_effect = Exception("Tmux error")

        with pytest.raises(Exception, match="Tmux error"):
            get_session("cao-test")

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_empty_session_counts(self, backend, terminals, pending_inbox_summaries):
        backend.return_value.session_exists.return_value = True
        backend.return_value.list_sessions.return_value = [{"id": "cao-empty"}]
        terminals.return_value = []
        assert get_session("cao-empty")["terminals"] == []
        pending_inbox_summaries.assert_called_once_with([])

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_pending_count_failure_propagates(self, backend, terminals, pending_inbox_summaries):
        backend.return_value.session_exists.return_value = True
        backend.return_value.list_sessions.return_value = [{"id": "cao-test"}]
        terminals.return_value = [{"id": "receiver", "agent_profile": "worker"}]
        pending_inbox_summaries.side_effect = RuntimeError("count query failed")
        with pytest.raises(RuntimeError, match="count query failed"):
            get_session("cao-test")


class TestDeleteSession:
    """Tests for delete_session function.

    delete_session (#498) runs its whole critical section under the
    per-session-name lifecycle lock, captures each terminal's scrollback
    (read-only) first, checks session liveness with a STRICT existence check
    (a lookup error is not "gone"), disambiguates a False kill via a strict
    follow-up (a session gone-before-kill is success, not failure), and only
    THEN dismantles the per-terminal runtime and deletes registry rows — scoped
    BY ID to the incarnation it started tearing down. Faithful-fake, real-DB
    reconciliation and concurrency tests live in test_session_teardown_atomic.py.
    """

    @pytest.fixture(autouse=True)
    def mock_incarnation_backfill(self, monkeypatch):
        # This class supplies synthetic registry rows through mocks. Real
        # persistence/backfill and retry behavior are tested with SQLite in
        # test_session_incarnation.py.
        monkeypatch.setattr(
            session_service_mod,
            "update_terminals_session_incarnation",
            MagicMock(return_value=True),
        )

    @patch("cli_agent_orchestrator.services.session_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch("cli_agent_orchestrator.services.terminal_service.dismantle_terminal_runtime")
    @patch("cli_agent_orchestrator.services.terminal_service.capture_terminal_snapshot")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_success(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_capture,
        mock_dismantle,
        mock_delete_row,
        mock_delete_terminals_by_ids,
    ):
        """Test deleting session successfully.

        delete_session captures each terminal's snapshot, kills the backend
        session through the verified backend primitive, and only after that
        confirmation dismantles the runtime (FIFO reader, status buffer,
        provider) and deletes the rows + sweeps by id.
        """
        mock_get_backend.return_value.session_exists_strict.return_value = True
        mock_get_backend.return_value.kill_session.return_value = True
        mock_list_terminals.return_value = [
            {"id": "terminal1"},
            {"id": "terminal2"},
        ]

        result = delete_session("cao-test")

        assert result == {"deleted": ["cao-test"], "errors": []}
        mock_get_backend.return_value.kill_session.assert_called_once_with("cao-test")
        # Registry rows are reconciled after kill_session confirms the session
        # is gone — scoped to the incarnation's ids, not the whole session name.
        mock_delete_terminals_by_ids.assert_called_once_with(
            ["terminal1", "terminal2"], end_reason="session_teardown"
        )
        # Snapshots are captured while the panes still exist ...
        assert mock_capture.call_count == 2
        mock_capture.assert_any_call("terminal1")
        mock_capture.assert_any_call("terminal2")
        # ... and the runtime + row are only touched after the kill was confirmed.
        assert mock_dismantle.call_count == 2
        mock_dismantle.assert_any_call("terminal1", ANY, kill_window=False)
        mock_dismantle.assert_any_call("terminal2", ANY, kill_window=False)
        assert mock_delete_row.call_count == 2
        mock_delete_row.assert_any_call(
            "terminal1", ANY, registry=ANY, end_reason="session_teardown"
        )
        mock_delete_row.assert_any_call(
            "terminal2", ANY, registry=ANY, end_reason="session_teardown"
        )

    @patch("cli_agent_orchestrator.services.session_service.get_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.session_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch("cli_agent_orchestrator.services.terminal_service.dismantle_terminal_runtime")
    @patch("cli_agent_orchestrator.services.terminal_service.capture_terminal_snapshot")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_preserves_old_incarnation_tombstone_when_name_reused(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_capture,
        mock_dismantle,
        mock_delete_row,
        mock_delete_terminals_by_ids,
        mock_failure,
    ):
        """Deleting the live replacement must not erase an older failure tombstone.

        Session names are reusable labels.  Once durable incarnation identity
        exists, teardown of the CURRENT live session must be scoped to that
        incarnation, while a retained failure from an older incarnation remains
        available to its external lifecycle owner.
        """
        old_failure = {
            "phase": "deferred_init",
            "kind": "provider_init_error",
            "message": "old generation failed",
        }
        current_failure = {
            "phase": "deferred_init",
            "kind": "provider_init_error",
            "message": "current sibling failed",
        }
        mock_get_backend.return_value.session_exists_strict.return_value = True
        mock_get_backend.return_value.kill_session.return_value = True
        mock_list_terminals.return_value = [
            {
                "id": "old-failed",
                "deferred_init_failure": old_failure,
                "deferred_init_runtime_reclaimed": True,
                "session_incarnation_id": "inc-old",
            },
            {
                "id": "current-live",
                "deferred_init_failure": None,
                "deferred_init_runtime_reclaimed": False,
                "session_incarnation_id": "inc-current",
            },
            {
                "id": "current-failed",
                "deferred_init_failure": current_failure,
                "deferred_init_runtime_reclaimed": True,
                "session_incarnation_id": "inc-current",
            },
        ]
        mock_failure.side_effect = lambda terminal_id, candidate=None: {
            "old-failed": old_failure,
            "current-failed": current_failure,
        }.get(terminal_id)

        result = delete_session("cao-reused")

        assert result == {"deleted": ["cao-reused"], "errors": []}
        mock_get_backend.return_value.kill_session.assert_called_once_with("cao-reused")
        assert [call.args[0] for call in mock_capture.call_args_list] == [
            "current-live",
            "current-failed",
        ]
        assert [call.args[0] for call in mock_dismantle.call_args_list] == [
            "current-live",
            "current-failed",
        ]
        assert [call.args[0] for call in mock_delete_row.call_args_list] == [
            "current-live",
            "current-failed",
        ]
        mock_delete_terminals_by_ids.assert_called_once_with(
            ["current-live", "current-failed"], end_reason="session_teardown"
        )

    @patch("cli_agent_orchestrator.services.session_service.set_session_label")
    @patch("cli_agent_orchestrator.services.session_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch("cli_agent_orchestrator.services.terminal_service.dismantle_terminal_runtime")
    @patch("cli_agent_orchestrator.services.terminal_service.capture_terminal_snapshot")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_clears_display_label(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_capture,
        mock_dismantle,
        mock_delete_row,
        mock_delete_terminals_by_ids,
        mock_set_label,
    ):
        """A later same-name session must not inherit the alias; and a settings
        write failure is reported in ``errors``, never raised over the completed
        teardown."""
        mock_get_backend.return_value.session_exists_strict.return_value = True
        mock_get_backend.return_value.kill_session.return_value = True
        mock_list_terminals.return_value = [{"id": "terminal1"}]

        result = delete_session("cao-test")

        assert result == {"deleted": ["cao-test"], "errors": []}
        mock_set_label.assert_called_once_with("cao-test", "")

        mock_set_label.side_effect = OSError("disk full")
        result = delete_session("cao-test")
        assert result["deleted"] == ["cao-test"]
        assert [e["step"] for e in result["errors"]] == ["clear_session_label"]

    @patch("cli_agent_orchestrator.services.session_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch("cli_agent_orchestrator.services.terminal_service.dismantle_terminal_runtime")
    @patch("cli_agent_orchestrator.services.terminal_service.capture_terminal_snapshot")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_completes_cleanly_over_an_unreadable_settings_file(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_capture,
        mock_dismantle,
        mock_delete_row,
        mock_delete_terminals_by_ids,
        caplog,
    ):
        """plauzy, #724 review, item 4: with settings.json as a directory the
        label clear raised a bare IsADirectoryError, ``delete_session`` filed it
        under ``errors[]``, and ``DELETE /sessions/{name}`` answered 409
        "cleanup deferred ... retry after residual Grok processes exit" for a
        fully completed teardown, on every retry. An unreadable settings file
        is a warning here: nothing was written, nothing was lost."""
        from cli_agent_orchestrator.services import settings_service

        settings_service.SETTINGS_FILE.mkdir()  # the autouse fixture points this at tmp_path
        mock_get_backend.return_value.session_exists_strict.return_value = True
        mock_get_backend.return_value.kill_session.return_value = True
        mock_list_terminals.return_value = [{"id": "terminal1"}]

        with caplog.at_level(logging.WARNING):
            result = delete_session("cao-test")

        assert result == {"deleted": ["cao-test"], "errors": []}
        assert "Not clearing label for cao-test" in caplog.text
        assert settings_service.SETTINGS_FILE.is_dir()

    @patch("cli_agent_orchestrator.services.session_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch("cli_agent_orchestrator.services.terminal_service.dismantle_terminal_runtime")
    @patch("cli_agent_orchestrator.services.terminal_service.capture_terminal_snapshot")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_when_backend_session_already_gone(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_capture,
        mock_dismantle,
        mock_delete_row,
        mock_delete_terminals_by_ids,
    ):
        """Backend session already gone — delete_session should not raise and not
        call kill_session, but still tear down each terminal and reconcile the
        registry."""
        mock_get_backend.return_value.session_exists_strict.return_value = False
        mock_list_terminals.return_value = [{"id": "terminal1"}]

        result = delete_session("cao-test")

        assert result == {"deleted": ["cao-test"], "errors": []}
        mock_get_backend.return_value.kill_session.assert_not_called()
        mock_capture.assert_called_once_with("terminal1")
        mock_dismantle.assert_called_once_with("terminal1", ANY, kill_window=False)
        mock_delete_row.assert_called_once_with(
            "terminal1", ANY, registry=ANY, end_reason="session_teardown"
        )
        mock_delete_terminals_by_ids.assert_called_once_with(
            ["terminal1"], end_reason="session_teardown"
        )

    @patch("cli_agent_orchestrator.services.session_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch("cli_agent_orchestrator.services.terminal_service.dismantle_terminal_runtime")
    @patch("cli_agent_orchestrator.services.terminal_service.capture_terminal_snapshot")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_no_terminals(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_capture,
        mock_dismantle,
        mock_delete_row,
        mock_delete_terminals_by_ids,
    ):
        """Test deleting session with no terminals."""
        mock_get_backend.return_value.session_exists_strict.return_value = True
        mock_get_backend.return_value.kill_session.return_value = True
        mock_list_terminals.return_value = []

        result = delete_session("cao-test")

        assert result == {"deleted": ["cao-test"], "errors": []}
        mock_get_backend.return_value.kill_session.assert_called_once_with("cao-test")
        mock_capture.assert_not_called()
        mock_dismantle.assert_not_called()
        mock_delete_row.assert_not_called()
        mock_delete_terminals_by_ids.assert_called_once_with([], end_reason="session_teardown")

    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_error(self, mock_get_backend, mock_list_terminals):
        """Test deleting session with error."""
        mock_get_backend.return_value.session_exists_strict.return_value = True
        mock_list_terminals.side_effect = Exception("Database error")

        with pytest.raises(Exception, match="Database error"):
            delete_session("cao-test")

    @patch("cli_agent_orchestrator.services.session_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch("cli_agent_orchestrator.services.terminal_service.dismantle_terminal_runtime")
    @patch("cli_agent_orchestrator.services.terminal_service.capture_terminal_snapshot")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_continues_when_terminal_cleanup_fails(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_capture,
        mock_dismantle,
        mock_delete_row,
        mock_delete_terminals_by_ids,
    ):
        """delete_session continues when one terminal's snapshot capture fails.

        A failed capture yields no metadata but must not abort the teardown, drop
        the terminal from the incarnation, or skip the session kill.
        """
        mock_get_backend.return_value.session_exists_strict.return_value = True
        mock_get_backend.return_value.kill_session.return_value = True
        mock_list_terminals.return_value = [
            {"id": "terminal1"},
            {"id": "terminal2"},
            {"id": "terminal3"},
        ]

        # First terminal's snapshot capture fails, others succeed
        mock_capture.side_effect = [
            Exception("Snapshot error for terminal1"),
            None,  # terminal2 succeeds
            None,  # terminal3 succeeds
        ]

        result = delete_session("cao-test")

        # Session should still be deleted despite per-terminal teardown failure
        assert result == {"deleted": ["cao-test"], "errors": []}
        mock_get_backend.return_value.kill_session.assert_called_once_with("cao-test")
        # All three captures were attempted ...
        assert mock_capture.call_count == 3
        # ... and every terminal is still dismantled and row-deleted: a failed
        # capture only costs its metadata (passed as None), never its teardown.
        assert mock_dismantle.call_count == 3
        assert mock_delete_row.call_count == 3
        mock_dismantle.assert_any_call("terminal1", None, kill_window=False)
        mock_delete_row.assert_any_call(
            "terminal1", None, registry=ANY, end_reason="session_teardown"
        )
        # The by-id sweep still backstops any row a failed delete left behind.
        mock_delete_terminals_by_ids.assert_called_once_with(
            ["terminal1", "terminal2", "terminal3"], end_reason="session_teardown"
        )

    @patch("cli_agent_orchestrator.services.session_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch("cli_agent_orchestrator.services.terminal_service.dismantle_terminal_runtime")
    @patch("cli_agent_orchestrator.services.terminal_service.capture_terminal_snapshot")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_reports_deferred_terminal_cleanup(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_capture,
        mock_dismantle,
        mock_delete_row,
        mock_delete_terminals_by_ids,
    ):
        """An explicit retryable teardown result must not be reported deleted.

        A deferred runtime teardown (Grok has not released its private home yet,
        #596) keeps the terminal's registry row: the row is the only retry handle,
        so neither the per-terminal delete nor the by-id sweep may drop it, and
        the session is reported in ``errors`` rather than ``deleted``. The tmux
        session itself is still killed — the deferral is about on-disk provider
        state, not the session.
        """
        mock_get_backend.return_value.session_exists_strict.return_value = True
        mock_get_backend.return_value.kill_session.return_value = True
        mock_list_terminals.return_value = [{"id": "grok-terminal"}]
        mock_dismantle.return_value = False

        result = delete_session("cao-grok")

        assert result["deleted"] == []
        assert result["errors"] == [
            {"terminal_id": "grok-terminal", "error": "cleanup deferred; retry delete_session"}
        ]
        mock_get_backend.return_value.kill_session.assert_called_once_with("cao-grok")
        # The retry handle survives both row-deletion paths.
        mock_delete_row.assert_not_called()
        mock_delete_terminals_by_ids.assert_called_once_with([], end_reason="session_teardown")

    @patch("cli_agent_orchestrator.services.session_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal_row")
    @patch("cli_agent_orchestrator.services.terminal_service.dismantle_terminal_runtime")
    @patch("cli_agent_orchestrator.services.terminal_service.capture_terminal_snapshot")
    @patch("cli_agent_orchestrator.services.session_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.services.session_service.get_backend")
    def test_delete_session_cleans_up_each_terminal(
        self,
        mock_get_backend,
        mock_list_terminals,
        mock_capture,
        mock_dismantle,
        mock_delete_row,
        mock_delete_terminals_by_ids,
    ):
        """Test that delete_session tears down every terminal in the session."""
        mock_get_backend.return_value.session_exists_strict.return_value = True
        mock_get_backend.return_value.kill_session.return_value = True
        mock_list_terminals.return_value = [
            {"id": "term-aaa"},
            {"id": "term-bbb"},
            {"id": "term-ccc"},
            {"id": "term-ddd"},
        ]

        result = delete_session("cao-multi-terminal")

        assert result == {"deleted": ["cao-multi-terminal"], "errors": []}
        # Verify all three teardown phases ran for each terminal id
        assert mock_capture.call_count == 4
        assert mock_dismantle.call_count == 4
        assert mock_delete_row.call_count == 4
        for tid in ("term-aaa", "term-bbb", "term-ccc", "term-ddd"):
            mock_capture.assert_any_call(tid)
            mock_dismantle.assert_any_call(tid, ANY, kill_window=False)
            mock_delete_row.assert_any_call(tid, ANY, registry=ANY, end_reason="session_teardown")


def test_list_sessions_reports_the_creator_as_owner(real_session_db, monkeypatch):
    """End-to-end guard for #629's regression, at the layer users actually see.

    The regression that prompted this test was caught by review, not by CI: the
    unit test covering the batched read was GREEN while asserting the wrong
    contract, because it pinned ``ORDER BY id`` — the very thing that broke
    ownership. A test one layer up, on ``list_sessions()`` itself, would have
    failed instead of endorsing it.

    The ids matter: the creator's uuid4 prefix sorts ABOVE its worker's, so
    ordering by ``id`` reports the worker's profile and worktree as the
    session's, while creation order reports the creator's.
    """
    session_name = "cao-owner"
    db_mod.create_terminal(
        terminal_id="f0000000",
        tmux_session=session_name,
        tmux_window="supervisor-aaaa",
        provider="kiro_cli",
        agent_profile="supervisor",
        working_directory="/repo/owner",
    )
    db_mod.create_terminal(
        terminal_id="10000000",
        tmux_session=session_name,
        tmux_window="developer-bbbb",
        provider="kiro_cli",
        agent_profile="developer",
        working_directory="/tmp/child-worktree",
    )

    backend = MagicMock()
    backend.list_sessions.return_value = [{"id": session_name, "name": session_name}]
    backend.get_pane_working_directory.side_effect = AssertionError(
        "working_directory is persisted; the pane fallback must not be reached"
    )
    monkeypatch.setattr(session_service_mod, "get_backend", lambda: backend)

    reported = list_sessions()[0]

    assert reported["agent_profile"] == "supervisor"
    assert reported["working_directory"] == "/repo/owner"
