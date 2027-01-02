"""Full tests for terminal service."""

import asyncio
import logging
import os
import threading
import time
from datetime import datetime
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

import pytest

from cli_agent_orchestrator.clients.database import (
    IdempotencyRecord,
)
from cli_agent_orchestrator.clients.database import create_terminal as db_create_terminal
from cli_agent_orchestrator.clients.database import delete_terminal as db_delete_terminal
from cli_agent_orchestrator.clients.database import get_idempotency_record
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import OutputExtractionError
from cli_agent_orchestrator.providers.codex import CodexProvider
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.terminal_service import (
    IdempotencyKeyNotFound,
    OutputMode,
    TerminalInputBlockedError,
    TerminalRecordCorruptError,
    _request_fingerprint,
    _scoped_idempotency_key,
    create_terminal,
    delete_terminal,
    get_output,
    get_terminal,
    get_working_directory,
    send_input,
)

pytestmark = pytest.mark.usefixtures("isolated_memory_db", "kiro_agent_store_not_under_test")


class TestCreateTerminal:
    """Tests for create_terminal function."""

    @pytest.mark.parametrize("registry_bound", [False, True])
    @pytest.mark.parametrize("description", [None, "", "  ", "Review\ncode", "x" * 64, "😀" * 65])
    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_new_session(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
        registry_bound,
        description,
        caplog,
        monkeypatch,
    ):
        """Test creating terminal with new session."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        mock_db_create.return_value = {"ephemeral": registry_bound}
        noted = []  # That CAO takes no telemetry from it: with a row, and beside the event loop.

        def note(*facts):
            noted.append((facts, mock_db_create.called, threading.current_thread()))

        monkeypatch.setattr(terminal_service.telemetry_launch, "note_unsupported", note)
        with caplog.at_level(logging.INFO, logger=terminal_service.__name__):
            result = await create_terminal(
                "kiro_cli",
                "developer",
                new_session=True,
                description=description,
                metadata={"ephemeral": not registry_bound, "purpose": "private purpose"},
                initial_message="private sentinel brief",
            )
        created = [
            record.getMessage()
            for record in caplog.records
            if "Created terminal:" in record.getMessage()
        ]
        assert created == [
            "Created terminal: test1234 in session: cao-session (new_session=True)"
            + (" ephemeral=true" if registry_bound else "")
        ]
        for record in caplog.records:
            assert "private sentinel brief" not in record.getMessage()
            assert "private purpose" not in record.getMessage()
            if description:
                assert description not in record.getMessage()
            assert "Developer" not in record.getMessage()
        from cli_agent_orchestrator.utils.description import normalize_description

        expected_description = normalize_description(description, truncate=True)
        assert result.description == expected_description
        assert mock_db_create.call_args.kwargs["description"] == expected_description
        assert result.ephemeral is registry_bound
        await asyncio.get_running_loop().shutdown_default_executor()
        ((facts, has_row, thread),) = noted
        assert facts == ("test1234", "kiro_cli", "developer") and has_row
        assert thread is not threading.main_thread()

        assert result.id == "test1234"
        assert result.session_incarnation_id
        assert (
            mock_db_create.call_args.kwargs["session_incarnation_id"]
            == result.session_incarnation_id
        )
        mock_tmux.create_session.assert_called_once()
        mock_provider.initialize.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_enrolls_fifo_liveness_probes(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """The FIFO liveness watchdog gets all four probes, and the two
        FIFO-side closures read StatusMonitor bound to the created terminal."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_tmux.supports_event_inbox.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.initialize.return_value = True
        mock_provider.identity_verified = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        await create_terminal("kiro_cli", "developer", new_session=True)

        kwargs = mock_fifo_manager.create_reader.call_args.kwargs
        assert set(kwargs) == {
            "pane_probe",
            "rearm",
            "fifo_buffer_probe",
            "fifo_screen_probe",
            "cold_start_check",
        }
        kwargs["fifo_buffer_probe"]()
        mock_status_monitor.get_buffer.assert_called_once_with("test1234")
        kwargs["fifo_screen_probe"]()
        mock_status_monitor.get_screen_display.assert_called_once_with("test1234")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service._schedule_deferred_init")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_forwards_deferred_launch_payload(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_schedule_deferred_init,
        mock_delete_terminals_by_session,
    ):
        """The real terminal layer sends the model to provider construction and
        the first task to the established deferred-init scheduler."""
        from cli_agent_orchestrator.services import terminal_service

        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Developer",
            model="profile-default-model",
        )
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        def assert_external_owner_fenced_before_insert(*args, **kwargs):
            del args, kwargs
            assert terminal_service._is_deferred_init_external_owner_active("test1234")

        mock_db_create.side_effect = assert_external_owner_fenced_before_insert

        result = await create_terminal(
            "codex",
            "developer",
            new_session=True,
            defer_init=True,
            initial_message="Review the current change",
            initial_message_orchestration_type=OrchestrationType.SEND_MESSAGE,
            model="gpt-5.1-codex",
        )

        assert result.status == TerminalStatus.UNKNOWN
        assert result.model == "gpt-5.1-codex"
        assert result.model_honored is True
        assert mock_provider_manager.create_provider.call_args.kwargs["model"] == ("gpt-5.1-codex")
        assert mock_db_create.call_args.kwargs["model"] == "gpt-5.1-codex"
        assert mock_db_create.call_args.kwargs["model_honored"] is True
        mock_provider.initialize.assert_not_awaited()
        mock_schedule_deferred_init.assert_called_once_with(
            mock_provider,
            "test1234",
            "Review the current change",
            OrchestrationType.SEND_MESSAGE,
            None,
            initial_caller_id=None,
            delete_on_failure=False,
            provider="codex",
            launch_uid=mock_db_create.call_args.kwargs["launch"].launch_uid,
        )
        # The scheduler is mocked in this test, so create_terminal releases the
        # process-local fences instead of leaking them into later tests.
        assert not terminal_service._is_deferred_init_external_owner_active("test1234")
        assert not terminal_service._is_identity_check_in_flight("test1234")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._schedule_deferred_init")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_session_env")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_deferred_existing_session_inherits_callback_ownership(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_window,
        mock_get_session_env,
        mock_backend,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_schedule,
    ):
        """Inherited callback env makes deferred failure CAO-owned even without explicit env_vars."""

        from cli_agent_orchestrator.services import terminal_service

        mock_gen_id.return_value = "test1234"
        mock_gen_window.return_value = "developer-abcd"
        mock_backend.session_exists.return_value = True
        mock_backend.create_window.return_value = "developer-abcd"
        mock_get_session_env.return_value = {
            terminal_service.CALLBACK_URL_ENV: "http://remote:9889",
            terminal_service.CALLBACK_TERMINAL_ID_ENV: "sup-remote",
        }
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        result = await create_terminal(
            "codex",
            "developer",
            session_name="cao-existing",
            new_session=False,
            defer_init=True,
            initial_message="Review the current change",
            initial_message_orchestration_type=OrchestrationType.ASSIGN,
        )

        assert result.status == TerminalStatus.UNKNOWN
        assert mock_db_create.call_args.kwargs["deferred_init_external_owner"] is False
        mock_schedule.assert_called_once()
        assert mock_schedule.call_args.kwargs["delete_on_failure"] is True
        mock_backend.create_window.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service._schedule_deferred_init")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_records_ignored_model_for_mock_provider(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_schedule_deferred_init,
        mock_delete_terminals_by_session,
    ):
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Developer",
            model="profile-default-model",
        )
        mock_provider_manager.create_provider.return_value = AsyncMock()
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        result = await create_terminal(
            "mock_cli",
            "developer",
            new_session=True,
            defer_init=True,
        )

        assert result.model == "profile-default-model"
        assert result.model_honored is False
        assert mock_db_create.call_args.kwargs["model"] == "profile-default-model"
        assert mock_db_create.call_args.kwargs["model_honored"] is False

    @pytest.mark.parametrize(
        ("explicit_model", "profile_model", "expected"),
        [
            ("explicit", "profile", "explicit"),
            (None, "profile", "profile"),
            (None, None, None),
        ],
    )
    def test_resolve_launch_model_uses_explicit_then_profile(
        self, explicit_model, profile_model, expected
    ):
        profile = (
            AgentProfile(name="developer", description="Developer", model=profile_model)
            if profile_model
            else None
        )

        assert terminal_service.resolve_launch_model(explicit_model, profile) == expected

    def test_resolve_launch_effort_reads_only_the_launch_plan(self):
        # #1068 C, #1083 ruling: effort has no per-call override and no profile-level
        # default read here; a provider falls back to its own profile config when None.
        from cli_agent_orchestrator.decisions.types import LaunchPlan

        assert terminal_service.resolve_launch_effort(LaunchPlan(effort="high")) == "high"
        assert terminal_service.resolve_launch_effort(LaunchPlan()) is None
        assert terminal_service.resolve_launch_effort(None) is None

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.utils.tool_mapping.resolve_allowed_tools")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_persists_resolved_allowed_tools(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_resolve_allowed,
        mock_delete_terminals_by_session,
    ):
        """Profile-derived restrictions should be persisted and used at launch."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Developer",
            allowedTools=["fs_read"],
        )
        mock_resolve_allowed.return_value = ["fs_read"]
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        result = await create_terminal("kiro_cli", "developer", new_session=True)

        assert result.allowed_tools == ["fs_read"]
        mock_db_create.assert_called_once_with(
            "test1234",
            "cao-session",
            "developer-abcd",
            "kiro_cli",
            "developer",
            ["fs_read"],
            model=None,
            model_honored=True,
            caller_id=None,
            engine="v2",
            group=None,
            metadata=None,
            description=None,
            working_directory=os.path.realpath(os.getcwd()),
            deferred_init_external_owner=False,
            session_incarnation_id=result.session_incarnation_id,
            new_session_incarnation=True,
            idempotency_key=None,
            # No key supplied, so no fingerprint is computed (review on PR #634).
            request_fingerprint=None,
            # Operator launch: the profile's own list is its delegation ceiling.
            delegate_tools=["fs_read"],
            # Every Kiro row is written unverified (#1074).
            identity_verified=False,
            launch=ANY,  # the launch record, in the same transaction (test_launch_uid.py)
        )
        assert mock_provider_manager.create_provider.call_args.args[5] == ["fs_read"]

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_explicit_model_overrides_profile_model(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """Regression: PR #501 review -- `model=model or (profile.model if
        profile else None)` in create_terminal is the line the entire
        model-override feature hangs on, and every other test mocks around
        this exact seam (API tests mock terminal_service.create_terminal
        itself, agent_step tests patch the terminal layer, MCP tests mock
        requests, provider tests construct providers directly). This is the
        one test that calls the REAL create_terminal with an explicit
        override AND a profile carrying its own (different) model, so a
        revert to the pre-PR `model=profile.model if profile else None`
        would fail this test even though the rest of the suite stays green."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer", description="Developer", model="profile-default-model"
        )
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        await create_terminal(
            "kiro_cli", "developer", new_session=True, model="explicit-override-model"
        )

        assert mock_provider_manager.create_provider.call_args.kwargs["model"] == (
            "explicit-override-model"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_falls_back_to_profile_model_when_no_override(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """The other half of the same precedence line: with no explicit
        override, the profile's own model still reaches provider creation
        (unchanged pre-PR behavior)."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer", description="Developer", model="profile-default-model"
        )
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        await create_terminal("kiro_cli", "developer", new_session=True)

        assert (
            mock_provider_manager.create_provider.call_args.kwargs["model"]
            == "profile-default-model"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_create_terminal_persists_caller_id(
        self,
        mock_caller_row,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """caller_id reaches the database row and the returned Terminal (issue #284)."""
        # The caller's stored row bounds the child; an unrestricted ceiling here
        # keeps this test about persistence (test_delegation_ceiling.py covers the rule).
        mock_caller_row.return_value = {"agent_profile": "supervisor", "delegate_tools": ["*"]}
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        result = await create_terminal(
            "kiro_cli", "developer", new_session=True, caller_id="deadbeef"
        )

        assert result.caller_id == "deadbeef"
        assert mock_db_create.call_args.kwargs.get("caller_id") == "deadbeef"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_existing_session(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """Test creating terminal in existing session."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = True
        mock_tmux.create_window.return_value = "developer-abcd"
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        result = await create_terminal("kiro_cli", "developer", session_name="cao-existing")

        assert result.id == "test1234"
        assert result.session_incarnation_id
        assert (
            mock_db_create.call_args.kwargs["session_incarnation_id"]
            == result.session_incarnation_id
        )
        mock_tmux.create_window.assert_called_once()

    def test_existing_session_incarnation_reuses_live_generation_and_ignores_old_tombstone(
        self, monkeypatch
    ):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.setattr(
            terminal_service,
            "list_terminals_by_session",
            MagicMock(
                return_value=[
                    {
                        "id": "old-failed",
                        "deferred_init_failure": {"message": "old"},
                        "deferred_init_runtime_reclaimed": True,
                        "session_incarnation_id": "inc-old",
                    },
                    {
                        "id": "live-one",
                        "deferred_init_failure": None,
                        "deferred_init_runtime_reclaimed": False,
                        "session_incarnation_id": "inc-current",
                    },
                ]
            ),
        )
        monkeypatch.setattr(
            terminal_service,
            "get_deferred_init_failure",
            MagicMock(
                side_effect=lambda terminal_id, candidate=None: (
                    {"message": "old"} if terminal_id == "old-failed" else None
                )
            ),
        )
        update = MagicMock(return_value=True)
        monkeypatch.setattr(terminal_service, "update_terminals_session_incarnation", update)

        incarnation = terminal_service._resolve_existing_session_incarnation_locked("cao-reused")

        assert incarnation == "inc-current"
        update.assert_called_once_with([], incarnation, session_name="cao-reused")

    def test_existing_session_incarnation_backfills_legacy_live_rows(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.setattr(
            terminal_service,
            "list_terminals_by_session",
            MagicMock(
                return_value=[
                    {
                        "id": "legacy-live-a",
                        "deferred_init_failure": None,
                        "deferred_init_runtime_reclaimed": False,
                        "session_incarnation_id": None,
                    },
                    {
                        "id": "legacy-live-b",
                        "deferred_init_failure": None,
                        "deferred_init_runtime_reclaimed": False,
                        "session_incarnation_id": None,
                    },
                ]
            ),
        )
        monkeypatch.setattr(
            terminal_service, "get_deferred_init_failure", MagicMock(return_value=None)
        )
        update = MagicMock(return_value=True)
        monkeypatch.setattr(terminal_service, "update_terminals_session_incarnation", update)

        incarnation = terminal_service._resolve_existing_session_incarnation_locked("cao-legacy")

        assert incarnation
        update.assert_called_once_with(
            ["legacy-live-a", "legacy-live-b"], incarnation, session_name="cao-legacy"
        )

    def test_existing_session_incarnation_conflict_fails_closed(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.setattr(
            terminal_service,
            "list_terminals_by_session",
            MagicMock(
                return_value=[
                    {
                        "id": "live-a",
                        "deferred_init_failure": None,
                        "deferred_init_runtime_reclaimed": False,
                        "session_incarnation_id": "inc-a",
                    },
                    {
                        "id": "live-b",
                        "deferred_init_failure": None,
                        "deferred_init_runtime_reclaimed": False,
                        "session_incarnation_id": "inc-b",
                    },
                ]
            ),
        )
        monkeypatch.setattr(
            terminal_service, "get_deferred_init_failure", MagicMock(return_value=None)
        )

        with pytest.raises(TerminalRecordCorruptError, match="multiple live incarnation"):
            terminal_service._resolve_existing_session_incarnation_locked("cao-corrupt")

    @pytest.mark.asyncio
    @patch(
        "cli_agent_orchestrator.services.terminal_service.get_deferred_init_failure",
        return_value=None,
    )
    @patch("cli_agent_orchestrator.services.terminal_service.list_terminals_by_session")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_existing_session_incarnation_conflict_prevents_window_creation(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_window,
        mock_backend,
        mock_list,
        _mock_failure,
    ):
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_gen_id.return_value = "test1234"
        mock_gen_window.return_value = "developer-abcd"
        mock_backend.session_exists.return_value = True
        mock_list.return_value = [
            {
                "id": "live-a",
                "deferred_init_failure": None,
                "deferred_init_runtime_reclaimed": False,
                "session_incarnation_id": "inc-a",
            },
            {
                "id": "live-b",
                "deferred_init_failure": None,
                "deferred_init_runtime_reclaimed": False,
                "session_incarnation_id": "inc-b",
            },
        ]

        with pytest.raises(TerminalRecordCorruptError, match="multiple live incarnation"):
            await create_terminal(
                "kiro_cli",
                "developer",
                session_name="cao-corrupt",
                new_session=False,
            )

        mock_backend.create_window.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_session_not_found(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_delete,
    ):
        """Test creating terminal when session not found."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")

        with pytest.raises(ValueError, match="not found"):
            await create_terminal("kiro_cli", "developer", session_name="cao-nonexistent")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_session_already_exists(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_delete,
    ):
        """Test creating terminal when session already exists."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = True
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")

        with pytest.raises(ValueError, match="already exists"):
            await create_terminal(
                "kiro_cli", "developer", session_name="cao-existing", new_session=True
            )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @pytest.mark.parametrize("provider_name", ["claude_code", "codex"])
    @patch("cli_agent_orchestrator.services.terminal_service.build_skill_catalog")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_appends_skill_catalog(
        self,
        mock_load_profile,
        mock_build_skill_catalog,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_log_dir,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
        provider_name,
        monkeypatch,
    ):
        """Interactive prompt providers receive memory and the global skill catalog once."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Developer",
            system_prompt="You are the developer.",
        )
        mock_build_skill_catalog.return_value = (
            "## Available Skills\n\n"
            "The following skills are available exclusively in this CAO orchestration context. "
            "To load a skill's full content, use the `load_skill` MCP tool provided by the "
            "CAO MCP server. These skills are not accessible through provider-native skill "
            "commands or directories.\n\n"
            "- **cao-worker-protocols**: Worker communication\n"
            "- **python-testing**: Pytest conventions"
        )
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_log_path = MagicMock()
        mock_log_dir.__truediv__.return_value = mock_log_path
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")
        memory_calls = []
        heartbeat_ticks = 0
        ticks_during_lookup = []

        async def heartbeat():
            nonlocal heartbeat_ticks
            while not ticks_during_lookup:
                heartbeat_ticks += 1
                await asyncio.sleep(0)

        def slow_memory_owner(terminal_id, task_description=""):
            before = heartbeat_ticks
            time.sleep(0.1)
            ticks_during_lookup.append(heartbeat_ticks - before)
            memory_calls.append((terminal_id, task_description))
            return "<cao-memory>start memory</cao-memory>"

        monkeypatch.setattr(
            terminal_service,
            "memory_context_for_terminal",
            slow_memory_owner,
        )
        terminal_service._memory_injected_terminals.discard("test1234")

        try:
            heartbeat_task = asyncio.create_task(heartbeat())
            await asyncio.sleep(0)
            await create_terminal(
                provider_name,
                "developer",
                new_session=True,
                inject_memory_at_start=True,
            )
            await heartbeat_task

            skill_prompt = mock_provider._skill_prompt
            assert skill_prompt == (
                "<cao-memory>start memory</cao-memory>\n\n"
                "## Available Skills\n\n"
                "The following skills are available exclusively in this CAO orchestration "
                "context. To load a skill's full content, use the `load_skill` MCP tool "
                "provided by the CAO MCP server. These skills are not accessible through "
                "provider-native skill commands or directories.\n\n"
                "- **cao-worker-protocols**: Worker communication\n"
                "- **python-testing**: Pytest conventions"
            )
            assert memory_calls == [("test1234", "")]
            assert ticks_during_lookup[0] > 0
            assert (
                terminal_service.inject_memory_context("orchestrated task", "test1234")
                == "orchestrated task"
            )
            assert memory_calls == [("test1234", "")]
        finally:
            terminal_service._memory_injected_terminals.discard("test1234")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.build_skill_catalog")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @pytest.mark.parametrize("provider_name", ["claude_code", "codex"])
    @pytest.mark.parametrize(
        ("frozen_memory", "expected"),
        [
            ("<cao-memory>FROZEN</cao-memory>", "<cao-memory>FROZEN</cao-memory>\n\ntask"),
            ("", "task"),
        ],
    )
    async def test_orchestrated_create_preserves_frozen_first_message(
        self,
        mock_load_profile,
        mock_build_skill_catalog,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_log_dir,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
        provider_name,
        frozen_memory,
        expected,
        monkeypatch,
    ):
        """Workflow and handoff creates keep memory on the frozen first-message route."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Developer",
            system_prompt="Base prompt",
        )
        mock_build_skill_catalog.return_value = ""
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_log_path = MagicMock()
        mock_log_dir.__truediv__.return_value = mock_log_path
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")
        memory_calls = []
        monkeypatch.setattr(
            terminal_service,
            "memory_context_for_terminal",
            lambda terminal_id, task_description="": memory_calls.append(
                (terminal_id, task_description)
            )
            or "<cao-memory>LIVE</cao-memory>",
        )
        terminal_service._memory_injected_terminals.discard("test1234")

        try:
            await create_terminal(provider_name, "developer", new_session=True)

            skill_prompt = mock_provider_manager.create_provider.call_args.kwargs["skill_prompt"]
            assert skill_prompt == ""
            assert memory_calls == []
            assert (
                terminal_service.inject_memory_context(
                    "task", "test1234", frozen_memory=frozen_memory
                )
                == expected
            )
            assert (
                terminal_service.inject_memory_context(
                    "second task", "test1234", frozen_memory=frozen_memory
                )
                == "second task"
            )
            assert memory_calls == []
            # No `skills` field on the profile → catalog built with no filter (None).
            mock_build_skill_catalog.assert_called_once_with(None)
        finally:
            terminal_service._memory_injected_terminals.discard("test1234")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider_name", ["kiro_cli", "copilot_cli"])
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.build_skill_catalog")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_does_not_pass_skill_prompt_to_non_runtime_provider(
        self,
        mock_load_profile,
        mock_build_skill_catalog,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_log_dir,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
        provider_name,
    ):
        """Kiro, Q, and Copilot should receive skill_prompt=None."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Developer",
            system_prompt="Base prompt",
        )
        mock_build_skill_catalog.return_value = (
            "## Available Skills\n\n"
            "The following skills are available exclusively in this CAO orchestration context. "
            "To load a skill's full content, use the `load_skill` MCP tool provided by the "
            "CAO MCP server. These skills are not accessible through provider-native skill "
            "commands or directories.\n\n"
            "- **python-testing**: Pytest conventions"
        )
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_log_path = MagicMock()
        mock_log_dir.__truediv__.return_value = mock_log_path
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        await create_terminal(provider_name, "developer", new_session=True)

        assert mock_provider_manager.create_provider.call_args.kwargs["skill_prompt"] is None

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.build_skill_catalog")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_build_skill_catalog_called_for_runtime_prompt_provider(
        self,
        mock_load_profile,
        mock_build_skill_catalog,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_log_dir,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """build_skill_catalog() is called exactly once for runtime-prompt providers."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Developer",
            system_prompt="You are the developer.",
            skills=["ads-*"],
        )
        mock_build_skill_catalog.return_value = "## Available Skills\n\n- skill-a"
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_log_dir.__truediv__.return_value = MagicMock()
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        await create_terminal("claude_code", "developer", new_session=True)

        # The profile's `skills` allowlist is threaded into the catalog builder.
        mock_build_skill_catalog.assert_called_once_with(["ads-*"])

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.build_skill_catalog")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_build_skill_catalog_called_with_empty_filter_for_deny_all(
        self,
        mock_load_profile,
        mock_build_skill_catalog,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_log_dir,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """A `skills: []` deny-all profile threads the empty list through verbatim.
        It must NOT be coerced to None — that would leak the full catalog to an
        agent meant to advertise no skills."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Developer",
            system_prompt="You are the developer.",
            skills=[],
        )
        mock_build_skill_catalog.return_value = ""
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_log_dir.__truediv__.return_value = MagicMock()
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        await create_terminal("claude_code", "developer", new_session=True)

        # [] must reach the builder as [] (deny-all), never coerced to None.
        mock_build_skill_catalog.assert_called_once_with([])

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.build_skill_catalog")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_build_skill_catalog_called_with_none_for_missing_profile_runtime_provider(
        self,
        mock_load_profile,
        mock_build_skill_catalog,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_log_dir,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """A runtime-prompt provider with no profile in the CAO store builds the
        catalog unfiltered (None). The `profile is None` guard must hold — no
        AttributeError on `profile.skills`."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.side_effect = FileNotFoundError("Agent profile not found: developer")
        mock_build_skill_catalog.return_value = "## Available Skills\n\n- skill-a"
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_log_dir.__truediv__.return_value = MagicMock()
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        await create_terminal("claude_code", "developer", new_session=True)

        # No profile → no `skills` filter; catalog built with None (full catalog).
        mock_build_skill_catalog.assert_called_once_with(None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider_name", ["opencode_cli", "kiro_cli", "copilot_cli"])
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.build_skill_catalog")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_build_skill_catalog_not_called_for_native_or_baked_provider(
        self,
        mock_load_profile,
        mock_build_skill_catalog,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_log_dir,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
        provider_name,
    ):
        """build_skill_catalog() is never called for providers that deliver skills natively or
        at install time — OpenCode (symlink), Kiro (skill:// resources), Q, Copilot."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(
            name="developer", description="Developer", system_prompt="Base prompt"
        )
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_log_dir.__truediv__.return_value = MagicMock()
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        await create_terminal(provider_name, "developer", new_session=True)

        mock_build_skill_catalog.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.TERMINAL_LOG_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_create_terminal_profile_not_found(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_log_dir,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_delete_terminals_by_session,
    ):
        """Terminal creation succeeds when agent profile is not in CAO store (e.g. JSON-only profiles)."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "my-agent-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.side_effect = FileNotFoundError("Agent profile not found: my-agent")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_log_path = MagicMock()
        mock_log_dir.__truediv__.return_value = mock_log_path
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        result = await create_terminal("kiro_cli", "my-agent", new_session=True)

        assert result.id == "test1234"
        mock_provider.initialize.assert_called_once()
        # allowed_tools should be None since profile was not found
        assert mock_provider_manager.create_provider.call_args.kwargs.get("allowed_tools") is None


class TestCreateTerminalIdempotencyKey:
    """Tests for the early-terminal-id short-circuit (review on PR #634,
    issue #616): this is what stops a retry from creating a second real
    tmux window / provider process, not just a second DB row."""

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_existing_key_returns_prior_terminal_without_any_real_work(
        self,
        mock_tmux,
        mock_provider_manager,
        mock_db_create,
        mock_lookup,
        mock_get_terminal,
    ):
        mock_lookup.return_value = _record(terminal_id="prior-terminal")
        mock_get_terminal.return_value = {
            "id": "prior-terminal",
            "name": "developer-abcd",
            "provider": "kiro_cli",
            "session_name": "cao-session",
            "agent_profile": "developer",
            "caller_id": None,
            "allowed_tools": None,
            "engine": None,
            "group": None,
            "metadata": None,
            "status": "idle",
            "last_active": datetime.now(),
        }

        result = await create_terminal(
            "kiro_cli", "developer", new_session=True, idempotency_key="retry-key-1"
        )

        assert result.id == "prior-terminal"
        mock_lookup.assert_called_once_with(
            _scoped_idempotency_key("retry-key-1", _record().request_fingerprint)
        )
        mock_get_terminal.assert_called_once_with("prior-terminal")
        # The whole point: no tmux window, no provider process, no new DB row.
        mock_tmux.session_exists.assert_not_called()
        mock_tmux.create_session.assert_not_called()
        mock_provider_manager.create_provider.assert_not_called()
        mock_db_create.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_unseen_key_creates_normally_and_forwards_to_db(
        self,
        mock_lookup,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """A key nobody has used yet takes the full create path, exactly like
        no key at all -- except the key is now forwarded to the DB layer so
        THIS attempt becomes the one a future retry finds."""
        mock_lookup.return_value = None
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        result = await create_terminal(
            "kiro_cli", "developer", new_session=True, idempotency_key="fresh-key"
        )

        assert result.id == "test1234"
        # Looked up and stored under the fingerprint-scoped key (issue #944).
        fresh_key = _scoped_idempotency_key("fresh-key", _record().request_fingerprint)
        mock_lookup.assert_called_once_with(fresh_key)
        assert mock_db_create.call_args.kwargs["idempotency_key"] == fresh_key

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    async def test_stale_mapping_falls_through_to_a_fresh_create(
        self,
        mock_status_monitor,
        mock_fifo_manager,
        mock_fifo_dir,
        mock_db_create,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_provider_manager,
        mock_lookup,
        mock_get_terminal,
    ):
        """The mapped terminal from a prior, now-torn-down job (e.g. a
        completed handoff, retried long after) is gone -- get_terminal raises
        ValueError for it. That must not crash the caller; it must create a
        fresh terminal exactly as if the key had never been used."""
        mock_lookup.return_value = _record(terminal_id="long-gone-terminal")
        mock_get_terminal.side_effect = ValueError("Terminal 'long-gone-terminal' not found")
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        result = await create_terminal(
            "kiro_cli", "developer", new_session=True, idempotency_key="stale-key"
        )

        assert result.id == "test1234"
        mock_db_create.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_stale_mapping_fresh_create_survives_the_real_insert(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """Real-DB regression test (review on PR #634).

        ``test_stale_mapping_falls_through_to_a_fresh_create`` (above) mocks
        ``db_create_terminal``, so it never runs the real INSERT that used
        to collide: the stale ``idempotency_keys`` row survived the
        terminal's deletion, so the replacement's own insert hit the same
        primary key and raised ``IntegrityError``, which tore down the
        just-allocated tmux/provider resources and surfaced as a 500. This
        test leaves ``db_create_terminal`` and
        ``get_idempotency_record`` real (module-level
        ``isolated_memory_db`` fixture) to prove the fix against an actual
        PK collision, not a mock.
        """
        # Stored under the key THIS request scopes to (issue #944), so the
        # stale row is the one its own insert would collide with.
        stale_storage_key = _scoped_idempotency_key("stale-key", _record().request_fingerprint)
        db_create_terminal(
            "long-gone-terminal",
            "cao-session",
            "window-0",
            "kiro_cli",
            "developer",
            idempotency_key=stale_storage_key,
            request_fingerprint=_record().request_fingerprint,
        )
        # orphans the key row
        assert db_delete_terminal("long-gone-terminal", end_reason="deleted") is True

        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        result = await create_terminal(
            "kiro_cli", "developer", new_session=True, idempotency_key="stale-key"
        )

        assert result.id == "test1234"
        # Not just "didn't crash" -- the replacement's OWN mapping actually
        # landed, so a future retry with this key finds test1234, not a
        # second-generation orphan.
        assert get_idempotency_record(stale_storage_key).terminal_id == "test1234"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_idempotency_key")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_unvalidatable_row_raises_instead_of_duplicating_the_job(
        self,
        mock_tmux,
        mock_provider_manager,
        mock_db_create,
        mock_lookup,
        mock_get_terminal,
        mock_delete_key,
    ):
        """A row that EXISTS but will not validate must raise, not fall through.

        Review on PR #634: pydantic's ValidationError subclasses ValueError, so
        guarding `Terminal(**get_terminal(...))` as one expression made a
        malformed row indistinguishable from an absent one -- the fallthrough
        then deleted a LIVE terminal's mapping and created a SECOND worker for
        the same key, logging "no longer exists" while doing it. That is the
        precise duplication the idempotency key exists to prevent, so the
        lookup alone is guarded and construction is allowed to fail loudly.

        The row below is shaped like the `terminals` TABLE (tmux_session /
        tmux_window / working_directory) rather than the `Terminal` MODEL
        (session_name / name, and no working_directory at all) -- the drift
        that actually happens on a column rename.
        """
        mock_lookup.return_value = _record(terminal_id="live-terminal")
        mock_get_terminal.return_value = {
            "id": "live-terminal",
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
            "working_directory": "/repo",
            "provider": "kiro_cli",
            "agent_profile": "developer",
            "status": "idle",
            "last_active": datetime.now(),
        }

        # TerminalRecordCorruptError, not the bare ValidationError: a corrupt
        # STORED row is a server fault, and ValidationError subclasses
        # ValueError, which the endpoints already map to 400/404 -- blaming the
        # caller for the server's own bad data.
        with pytest.raises(TerminalRecordCorruptError):
            await create_terminal(
                "kiro_cli", "developer", new_session=True, idempotency_key="live-key"
            )

        # The live terminal's mapping must survive, and no second worker may
        # exist: no stale-row delete, no tmux window, no provider, no new row.
        mock_delete_key.assert_not_called()
        mock_tmux.create_session.assert_not_called()
        mock_provider_manager.create_provider.assert_not_called()
        mock_db_create.assert_not_called()


class TestReplayDuringInitializationBehaviour:
    """Behavioural twin of TestIdempotentReplayWaitsForInitialization that uses
    only create_terminal itself: a real keyed synchronous create is left inside
    provider.initialize() while a replay with the same key runs."""

    @pytest.fixture(autouse=True)
    def _clean_registry(self):
        terminal_service._pending_sync_inits.clear()
        yield
        terminal_service._pending_sync_inits.clear()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_replay_does_not_return_before_original_initialization_finishes(
        self,
        mock_lookup,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_get_terminal,
    ):
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")
        replay_observed_row = asyncio.Event()
        replay_created = False

        def get_row(terminal_id):
            if replay_created:
                replay_observed_row.set()
            return dict(_PRIOR_ROW, id=terminal_id)

        mock_get_terminal.side_effect = get_row

        committed = asyncio.Event()
        release_init = asyncio.Event()
        mock_db_create.side_effect = lambda *a, **k: None

        async def initialize():
            committed.set()
            await release_init.wait()
            return True

        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.side_effect = initialize
        mock_provider_manager.create_provider.return_value = mock_provider
        # The original sees no record; once it has committed, the replay does.
        mock_lookup.side_effect = lambda key: (
            _record(terminal_id="test1234") if committed.is_set() else None
        )

        original = asyncio.ensure_future(
            create_terminal("kiro_cli", "developer", new_session=True, idempotency_key="k")
        )
        await asyncio.wait_for(committed.wait(), timeout=30)

        replay = asyncio.ensure_future(
            create_terminal("kiro_cli", "developer", new_session=True, idempotency_key="k")
        )
        replay_created = True
        await asyncio.wait_for(replay_observed_row.wait(), timeout=30)
        replay_returned_early = replay.done()

        release_init.set()
        try:
            async with asyncio.timeout(30):
                await original
        except TimeoutError:
            pytest.fail("original create did not finish within 30 seconds")
        try:
            async with asyncio.timeout(30):
                result = await replay
        except TimeoutError:
            pytest.fail("replay create did not finish within 30 seconds")

        assert not replay_returned_early, "replay returned while the provider was initializing"
        assert result.id == "test1234"
        mock_provider_manager.create_provider.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_replay_reports_an_original_that_fails_after_the_replay_started(
        self,
        mock_lookup,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_get_terminal,
    ):
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")
        replay_observed_row = asyncio.Event()
        replay_created = False

        def get_row(terminal_id):
            if replay_created:
                replay_observed_row.set()
            return dict(_PRIOR_ROW, id=terminal_id)

        mock_get_terminal.side_effect = get_row

        committed = asyncio.Event()
        release_init = asyncio.Event()
        mock_db_create.side_effect = lambda *a, **k: None

        async def initialize():
            committed.set()
            await release_init.wait()
            raise TimeoutError("Antigravity CLI initialization timed out after 180.0 seconds")

        mock_provider = AsyncMock()
        mock_provider.initialize.side_effect = initialize
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_lookup.side_effect = lambda key: (
            _record(terminal_id="test1234") if committed.is_set() else None
        )

        original = asyncio.ensure_future(
            create_terminal("kiro_cli", "developer", new_session=True, idempotency_key="k")
        )
        await asyncio.wait_for(committed.wait(), timeout=30)
        replay = asyncio.ensure_future(
            create_terminal("kiro_cli", "developer", new_session=True, idempotency_key="k")
        )
        replay_created = True
        await asyncio.wait_for(replay_observed_row.wait(), timeout=30)
        assert not replay.done()

        release_init.set()
        try:
            async with asyncio.timeout(30):
                with pytest.raises(
                    TimeoutError,
                    match="Antigravity CLI initialization timed out after 180.0 seconds",
                ):
                    await original
        except TimeoutError:
            pytest.fail("original create did not finish within 30 seconds")
        # The replay gets the original's failure as its own distinct error, and
        # no second provider is started for the key.
        try:
            async with asyncio.timeout(30):
                with pytest.raises(
                    terminal_service.IdempotentCreateFailed, match="timed out after 180"
                ):
                    await replay
        except TimeoutError:
            pytest.fail("replay create did not finish within 30 seconds")
        mock_provider_manager.create_provider.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cleanup_deferred", [True, False])
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_replay_names_the_terminal_a_deferred_cleanup_retained(
        self,
        mock_lookup,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_get_terminal,
        mock_db_delete,
        cleanup_deferred,
    ):
        """Issue #943: when the failed original's provider cleanup is deferred,
        its rollback keeps the row, and the replay's 424 must name that
        terminal so an operator can delete it. A completed cleanup deletes the
        row, and the replay names nothing: the replay only reads the row once
        the rollback has finished."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        deleted = threading.Event()
        mock_db_delete.side_effect = lambda *a, **k: deleted.set()
        replay_observed_row = asyncio.Event()
        replay_created = False

        def get_row(terminal_id):
            if replay_created:
                replay_observed_row.set()
            if deleted.is_set():
                raise ValueError(f"Terminal '{terminal_id}' not found")
            return dict(_PRIOR_ROW, id=terminal_id)

        mock_get_terminal.side_effect = get_row

        committed = asyncio.Event()
        release_init = asyncio.Event()
        mock_db_create.side_effect = lambda *a, **k: None

        async def initialize():
            committed.set()
            await release_init.wait()
            raise TimeoutError("Grok CLI initialization timed out after 180.0 seconds")

        mock_provider = AsyncMock()
        mock_provider.initialize.side_effect = initialize
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_provider_manager.cleanup_provider.return_value = False if cleanup_deferred else None
        mock_lookup.side_effect = lambda key: (
            _record(terminal_id="test1234") if committed.is_set() else None
        )

        original = asyncio.ensure_future(
            create_terminal("kiro_cli", "developer", new_session=True, idempotency_key="k")
        )
        await asyncio.wait_for(committed.wait(), timeout=30)
        replay = asyncio.ensure_future(
            create_terminal("kiro_cli", "developer", new_session=True, idempotency_key="k")
        )
        replay_created = True
        await asyncio.wait_for(replay_observed_row.wait(), timeout=30)
        release_init.set()
        try:
            async with asyncio.timeout(30):
                with pytest.raises(
                    TimeoutError, match="Grok CLI initialization timed out after 180.0 seconds"
                ):
                    await original
        except TimeoutError:
            pytest.fail("original create did not finish within 30 seconds")
        try:
            async with asyncio.timeout(30):
                with pytest.raises(terminal_service.IdempotentCreateFailed) as exc_info:
                    await replay
        except TimeoutError:
            pytest.fail("replay did not finish within 30 seconds")

        assert deleted.is_set() is not cleanup_deferred
        if cleanup_deferred:
            assert exc_info.value.terminal_id == "test1234"
            assert "retained" in str(exc_info.value)
        else:
            assert exc_info.value.terminal_id is None
            assert "retained" not in str(exc_info.value)
        assert "timed out after 180" in str(exc_info.value)
        mock_provider_manager.create_provider.assert_called_once()


_PRIOR_ROW = {
    "id": "prior-terminal",
    "name": "developer-abcd",
    "provider": "kiro_cli",
    "session_name": "cao-session",
    "agent_profile": "developer",
    "caller_id": None,
    "allowed_tools": None,
    "engine": None,
    "group": None,
    "metadata": None,
    "status": "idle",
    "last_active": datetime.now(),
}


class TestIdempotentReplayWaitsForInitialization:
    """Review on PR #773: a keyed synchronous create commits its row before it
    awaits provider.initialize(), so a replay used to hand back a terminal
    whose provider was still starting, and the caller then sent input into it.
    A replay must return only what the original returns: a ready terminal, or
    the original's failure."""

    @pytest.fixture(autouse=True)
    def _clean_registry(self):
        terminal_service._pending_sync_inits.clear()
        yield
        terminal_service._pending_sync_inits.clear()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.session_service.dispatch_plugin_event")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_session_replay_through_real_create_publishes_no_creation_event(
        self, mock_lookup, mock_get_terminal, mock_dispatch
    ):
        """Review on PR #773: the replay flag set by the real create_terminal
        reaches session_service, so a replayed session is not announced twice."""
        from cli_agent_orchestrator.services import session_service

        mock_lookup.return_value = _record(terminal_id="prior-terminal")
        mock_get_terminal.return_value = dict(_PRIOR_ROW)

        result = await session_service.create_session(
            provider="kiro_cli", agent_profile="developer", idempotency_key="k"
        )

        assert result.id == "prior-terminal"
        mock_dispatch.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replay_defer_init", [False, True])
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_replay_waits_until_original_initialization_settles(
        self, mock_lookup, mock_get_terminal, replay_defer_init
    ):
        """The replay's own defer_init does not get it past the wait: it is not
        part of the request fingerprint, and a waiter exists only when the
        original was synchronous and so owes a ready terminal."""
        mock_lookup.return_value = _record(terminal_id="prior-terminal")
        mock_get_terminal.return_value = dict(_PRIOR_ROW)
        waiter = terminal_service._SyncInitWaiter()
        terminal_service._pending_sync_inits["prior-terminal"] = waiter

        replay = asyncio.ensure_future(
            create_terminal(
                "kiro_cli",
                "developer",
                new_session=True,
                idempotency_key="k",
                defer_init=replay_defer_init,
            )
        )
        await asyncio.sleep(0.05)
        assert not replay.done(), "replay returned while the original was still initializing"

        waiter.settle()
        result = await asyncio.wait_for(replay, timeout=1)
        assert result.id == "prior-terminal"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_replay_surfaces_the_original_initialization_failure(
        self, mock_lookup, mock_get_terminal
    ):
        mock_lookup.return_value = _record(terminal_id="prior-terminal")
        mock_get_terminal.return_value = dict(_PRIOR_ROW)
        waiter = terminal_service._SyncInitWaiter()
        waiter.settle(TimeoutError("Antigravity CLI initialization timed out after 180.0 seconds"))
        terminal_service._pending_sync_inits["prior-terminal"] = waiter

        with pytest.raises(terminal_service.IdempotentCreateFailed, match="failed to initialize"):
            await create_terminal("kiro_cli", "developer", new_session=True, idempotency_key="k")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_idempotency_key")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_replay_during_the_rollback_of_a_failed_original_reports_the_failure(
        self, mock_lookup, mock_get_terminal, mock_delete_key
    ):
        """The rollback of a failed original deletes its row before the waiter
        goes away. A replay in that window must not read the row as stale,
        drop the mapping and start a second worker."""
        mock_lookup.return_value = _record(terminal_id="prior-terminal")
        mock_get_terminal.side_effect = ValueError("Terminal 'prior-terminal' not found")
        waiter = terminal_service._SyncInitWaiter()
        waiter.settle(TimeoutError("Antigravity CLI initialization timed out after 180.0 seconds"))
        terminal_service._pending_sync_inits["prior-terminal"] = waiter

        with pytest.raises(terminal_service.IdempotentCreateFailed, match="timed out after 180"):
            await create_terminal("kiro_cli", "developer", new_session=True, idempotency_key="k")

        # The fall-through to a fresh create starts by dropping the mapping.
        mock_delete_key.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_lookup_only_returns_the_committed_terminal_without_waiting(
        self, mock_lookup, mock_get_terminal
    ):
        """Identity is separate from readiness: when a bounded wait has run
        out, the caller can still learn which terminal its key committed, even
        though that terminal is still initializing."""
        mock_lookup.return_value = _record(terminal_id="prior-terminal")
        mock_get_terminal.return_value = dict(_PRIOR_ROW)
        waiter = terminal_service._SyncInitWaiter()
        terminal_service._pending_sync_inits["prior-terminal"] = waiter

        result = await asyncio.wait_for(
            create_terminal(
                "kiro_cli", "developer", new_session=True, idempotency_key="k", lookup_only=True
            ),
            timeout=1,
        )
        assert result.id == "prior-terminal"
        assert not waiter.settled.is_set()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_lookup_only_with_another_requests_key_is_not_found(
        self, mock_lookup, mock_get_terminal
    ):
        """lookup_only cannot read the terminal id of a different request that
        shares the key, nor learn that the key is in use (issue #944): the other
        request's mapping lives under its own scoped key, so this lookup misses
        and answers exactly as for an unused key."""
        other = _record(terminal_id="prior-terminal", agent_profile="someone-elses-profile")
        other_key = _scoped_idempotency_key("k", other.request_fingerprint)
        mock_lookup.side_effect = lambda key: other if key == other_key else None
        mock_get_terminal.return_value = dict(_PRIOR_ROW)

        with pytest.raises(IdempotencyKeyNotFound):
            await create_terminal(
                "kiro_cli", "developer", new_session=True, idempotency_key="k", lookup_only=True
            )
        mock_get_terminal.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    async def test_lookup_only_never_allocates_for_an_unknown_key(
        self, mock_lookup, mock_tmux, mock_db_create, mock_provider_manager
    ):
        mock_lookup.return_value = None

        with pytest.raises(terminal_service.IdempotencyKeyNotFound):
            await create_terminal(
                "kiro_cli", "developer", new_session=True, idempotency_key="k", lookup_only=True
            )

        mock_tmux.create_session.assert_not_called()
        mock_provider_manager.create_provider.assert_not_called()
        mock_db_create.assert_not_called()

    @pytest.mark.asyncio
    async def test_lookup_only_requires_a_key(self):
        with pytest.raises(ValueError, match="lookup_only requires"):
            await create_terminal("kiro_cli", "developer", new_session=True, lookup_only=True)

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    @pytest.mark.parametrize("init_fails", [False, True])
    async def test_synchronous_create_registers_waiter_during_init_and_settles_it(
        self,
        mock_lookup,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        init_fails,
    ):
        mock_lookup.return_value = None
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")
        seen = {}

        async def initialize():
            waiter = terminal_service._pending_sync_inits.get("test1234")
            seen["waiter"] = waiter
            seen["settled_during_init"] = waiter is not None and waiter.settled.is_set()
            if init_fails:
                raise TimeoutError("init timed out")
            return True

        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.side_effect = initialize
        mock_provider_manager.create_provider.return_value = mock_provider

        if init_fails:
            with pytest.raises(TimeoutError):
                await create_terminal(
                    "kiro_cli", "developer", new_session=True, idempotency_key="fresh-key"
                )
        else:
            await create_terminal(
                "kiro_cli", "developer", new_session=True, idempotency_key="fresh-key"
            )

        assert seen["waiter"] is not None, "no waiter registered while initializing"
        assert seen["settled_during_init"] is False
        assert seen["waiter"].settled.is_set()
        assert (seen["waiter"].error is not None) is init_fails
        assert "test1234" not in terminal_service._pending_sync_inits


def _record(terminal_id="prior-terminal", **overrides):
    """An IdempotencyRecord whose fingerprint matches the baseline request.

    The fingerprint is computed with the SAME helper production uses, so these
    tests assert the match/mismatch DECISION rather than re-deriving the digest
    (which would just restate the implementation and pass even if it changed).
    """
    fields = {
        "provider": "kiro_cli",
        "agent_profile": "developer",
        "session_name": None,
        "working_directory": None,
        "caller_id": None,
        "model": None,
        "use_worktree": False,
        "engine": None,
        "allowed_tools": None,
        "env_vars": None,
        "resume_session_id": None,
        "initial_message": None,
        "initial_message_orchestration_type": None,
    }
    fields.update(overrides)
    return IdempotencyRecord(
        terminal_id=terminal_id,
        request_fingerprint=_request_fingerprint(**fields),
    )


def _valid_row(terminal_id="prior-terminal"):
    """A stored row that satisfies the Terminal model."""
    return {
        "id": terminal_id,
        "name": "developer-abcd",
        "provider": "kiro_cli",
        "session_name": "cao-session",
        "agent_profile": "developer",
        "caller_id": None,
        "allowed_tools": None,
        "engine": None,
        "group": None,
        "metadata": None,
        "status": "idle",
        "last_active": datetime.now(),
    }


class TestIdempotencyKeyRequestFingerprint:
    """The key identifies a REQUEST, not just a string (review on PR #634).

    Before the fingerprint, a key meant "some earlier call anywhere on this
    server used this string": a second operator reusing a common key (`retry`,
    `job-1`) was handed the FIRST operator's terminal, and `_handoff_impl` fed
    it straight into `reuse_terminal_id` -- delivering this caller's prompt
    into someone else's running worker, then deleting it on teardown.
    """

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_identical_request_still_returns_the_same_terminal(
        self, mock_tmux, mock_provider_manager, mock_db_create, mock_lookup, mock_get_terminal
    ):
        """The already-reviewed retry-safety must not regress.

        The fingerprint is a guard on an existing behaviour, not a replacement
        for it -- same key AND same request is still a no-real-work short
        circuit.
        """
        mock_lookup.return_value = _record()
        mock_get_terminal.return_value = _valid_row()

        result = await create_terminal(
            "kiro_cli", "developer", new_session=True, idempotency_key="retry-key-1"
        )

        assert result.id == "prior-terminal"
        mock_tmux.create_session.assert_not_called()
        mock_provider_manager.create_provider.assert_not_called()
        mock_db_create.assert_not_called()

    @pytest.mark.parametrize(
        "field,value",
        [
            ("provider", "claude_code"),
            ("agent_profile", "reviewer"),
            ("session_name", "cao-other"),
            ("working_directory", "/somewhere/else"),
            ("caller_id", "supervisor-A"),
            ("model", "fable-5"),
            ("use_worktree", True),
            # Review on PR #634: both are persisted `terminals` columns and
            # both are reachable in the same call as idempotency_key, so
            # leaving either unhashed was a live escalation / validation hole.
            ("engine", "v2"),
            ("allowed_tools", ["send_message", "execute_bash"]),
            # Both reachable together with idempotency_key on POST /sessions.
            # env_vars has the sharpest precedent: RunStepRequest refuses it
            # alongside reuse_terminal_id because a silently dropped
            # RUN_ID/GENERATION fence token is the quiet identity failure
            # NFR-SEC-4 exists to prevent -- unhashed, a caller asking for one
            # workflow run was handed a terminal carrying another run's tokens.
            ("env_vars", {"CAO_WORKFLOW_RUN_ID": "run-BBB"}),
            ("resume_session_id", "01234567-89ab-cdef-0123-456789abcdef"),
            # Review on PR #634: create_terminal DELIVERS initial_message, and a
            # key hit returns above that scheduling -- so unhashed, a retry
            # carrying a different task got the old terminal and the new task
            # was discarded with no conflict and no delivery.
            ("initial_message", "a different task"),
            ("initial_message_orchestration_type", OrchestrationType.HANDOFF),
            ("inject_memory_at_start", True),
            ("stop_hook_workplace", "demo"),
        ],
    )
    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_any_differing_field_gets_its_own_slot(
        self,
        mock_tmux,
        mock_provider_manager,
        mock_db_create,
        mock_lookup,
        mock_get_terminal,
        field,
        value,
    ):
        """Each fingerprinted field, varied ALONE, must miss the baseline's slot.

        Parametrized rather than one test per field so that adding a field to
        the fingerprint without adding it here is visible as a gap. ``caller_id``
        is the one that keeps a cross-operator collision from silently handing
        over someone else's worker. Since issue #944 a miss is indistinguishable
        from an unused key: the lookup answers 404, not 409.
        """
        # The STORED record was written for the baseline request under its
        # scoped key; this call varies exactly one field, so it must look up a
        # different key and find nothing.
        baseline_key = _scoped_idempotency_key("job-1", _record().request_fingerprint)
        mock_lookup.side_effect = lambda key: _record() if key == baseline_key else None
        mock_get_terminal.return_value = _valid_row()

        kwargs = {"new_session": True, "idempotency_key": "job-1", "lookup_only": True}
        args = ["kiro_cli", "developer"]
        if field == "provider":
            args[0] = value
        elif field == "agent_profile":
            args[1] = value
        else:
            kwargs[field] = value

        with pytest.raises(IdempotencyKeyNotFound):
            await create_terminal(*args, **kwargs)

        (looked_up,) = mock_lookup.call_args.args
        assert looked_up != baseline_key
        mock_get_terminal.assert_not_called()
        mock_tmux.create_session.assert_not_called()
        mock_provider_manager.create_provider.assert_not_called()
        mock_db_create.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._schedule_deferred_init")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_second_task_under_one_key_is_not_resolved_to_the_first(
        self,
        mock_tmux,
        mock_provider_manager,
        mock_db_create,
        mock_lookup,
        mock_get_terminal,
        mock_deferred_init,
    ):
        """A key hit must not swallow a DIFFERENT task (review on PR #634).

        The reviewer's reproduction, kept verbatim as the regression: seed a key
        for task A, then retry the otherwise identical request with task B. The
        old behaviour returned A's terminal while `_schedule_deferred_init` was
        never called, so B was discarded with no conflict, no delivery and no log
        line -- the one failure mode a caller cannot detect. Since issue #944
        task B lives under its own scoped key, so it never resolves to A's
        terminal; a lookup for it finds nothing, and nothing is delivered into A.
        """
        task_a = _record(initial_message="task A")
        key_a = _scoped_idempotency_key("job-1", task_a.request_fingerprint)
        mock_lookup.side_effect = lambda key: task_a if key == key_a else None
        mock_get_terminal.return_value = _valid_row()

        with pytest.raises(IdempotencyKeyNotFound):
            await create_terminal(
                "kiro_cli",
                "developer",
                new_session=True,
                idempotency_key="job-1",
                initial_message="task B",
                lookup_only=True,
            )

        mock_get_terminal.assert_not_called()
        mock_deferred_init.assert_not_called()
        mock_db_create.assert_not_called()

    def test_env_vars_none_and_empty_dict_are_the_same_request(self):
        """`None` and `{}` deliberately share an encoding (review on PR #634).

        The opposite answer to `allowed_tools`, and it is verified rather than
        assumed: every use of `env_vars` in `create_terminal` already collapses
        them (`env_vars or {}` when merging session env, `if env_vars:` before
        persisting), so neither can produce a materially different terminal.
        Pinned because the surrounding code distinguishes `None` from `[]` for
        tools, and a reader generalising that pattern here would introduce a
        false conflict on a legitimate retry.
        """
        assert _request_fingerprint(
            "kiro_cli",
            "developer",
            None,
            None,
            None,
            None,
            False,
            None,
            None,
            None,
            None,
            None,
            None,
        ) == _request_fingerprint(
            "kiro_cli", "developer", None, None, None, None, False, None, None, {}, None, None, None
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_two_anonymous_callers_with_identical_requests_reuse(
        self, mock_tmux, mock_provider_manager, mock_db_create, mock_lookup, mock_get_terminal
    ):
        """Pins an ACCEPTED RESIDUAL, not a bug.

        Two callers both with ``caller_id=None`` and identical in all other six
        fields are indistinguishable by fingerprint, so the second reuses the
        first's terminal. That is the documented, intended outcome: by every
        property the server can observe these are the same request. Pinned so
        nobody later "fixes" it into a conflict without a decision.
        """
        mock_lookup.return_value = _record(caller_id=None)
        mock_get_terminal.return_value = _valid_row()

        result = await create_terminal(
            "kiro_cli", "developer", new_session=True, idempotency_key="job-1", caller_id=None
        )

        assert result.id == "prior-terminal"
        mock_db_create.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.delete_idempotency_key")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.get_idempotency_record")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_stale_key_with_a_different_request_does_not_conflict(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_provider_manager,
        mock_db_create,
        mock_lookup,
        mock_get_terminal,
        mock_delete_key,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """A stale mapping in this request's own slot falls through to a fresh create.

        Here the scoped key maps to a DELETED terminal, and the correct outcome
        is a fresh create. The stale row is cleared under the SCOPED key, the
        one the replacement's insert would otherwise collide with (issue #944).
        """
        mock_lookup.return_value = _record(terminal_id="long-gone")
        mock_get_terminal.side_effect = ValueError("Terminal 'long-gone' not found")
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = False
        mock_load_profile.return_value = AgentProfile(name="reviewer", description="Reviewer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        # `reviewer` vs the record's `developer`: a DIFFERENT request.
        result = await create_terminal(
            "kiro_cli", "reviewer", new_session=True, idempotency_key="stale-key"
        )

        assert result.id == "test1234"
        reviewer_fp = _request_fingerprint(
            "kiro_cli",
            "reviewer",
            None,
            None,
            None,
            None,
            False,
            None,
            None,
            None,
            None,
            None,
            None,
        )
        mock_delete_key.assert_called_once_with(
            _scoped_idempotency_key("stale-key", reviewer_fp), "long-gone"
        )
        # The replacement stores the fingerprint of the request that actually
        # created it, so a later retry of THAT request matches. Note
        # session_name is None, not the generated "cao-session": the
        # fingerprint is taken from the REQUEST, and the request did not name a
        # session. A retry re-sends the same None and matches; fingerprinting
        # the generated name would never match anything.
        assert mock_db_create.call_args.kwargs["request_fingerprint"] == _request_fingerprint(
            "kiro_cli",
            "reviewer",
            None,
            None,
            None,
            None,
            False,
            None,
            None,
            None,
            None,
            None,
            None,
        )


_REAL_CREATE_PATCHES = (
    "cli_agent_orchestrator.services.terminal_service.status_monitor",
    "cli_agent_orchestrator.services.terminal_service.fifo_manager",
    "cli_agent_orchestrator.services.terminal_service.FIFO_DIR",
    "cli_agent_orchestrator.services.terminal_service.provider_manager",
    "cli_agent_orchestrator.backends.registry._backend",
    "cli_agent_orchestrator.services.terminal_service.generate_window_name",
    "cli_agent_orchestrator.services.terminal_service.generate_session_name",
    "cli_agent_orchestrator.services.terminal_service.generate_terminal_id",
    "cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile",
)


class TestKeyedRequestsDoNotRevealKeyUse:
    """Issue #944: a keyed request must not reveal whether its key is in use.

    These run against the REAL database (module-level ``isolated_memory_db``),
    so the first request's mapping is stored however production stores it and
    the assertions are about observable behaviour only. Before the fix the
    second, different request under the same key raised
    ``IdempotencyKeyConflict`` (HTTP 409), while an unused key answered 201 or
    404, so any WRITE-scoped caller could probe for keys in use.
    """

    @pytest.fixture
    def real_create(self):
        patchers = [patch(target) for target in _REAL_CREATE_PATCHES]
        mocks = dict(
            zip(
                (
                    "status",
                    "fifo",
                    "fifo_dir",
                    "providers",
                    "tmux",
                    "window",
                    "session",
                    "terminal_id",
                    "profile",
                ),
                (p.start() for p in patchers),
            )
        )
        mocks["window"].return_value = "worker-abcd"
        mocks["status"].status_observation.return_value = MagicMock(
            status=TerminalStatus.IDLE, output_generation=None
        )
        mocks["session"].side_effect = ["cao-first", "cao-second", "cao-third"]
        mocks["terminal_id"].side_effect = ["aaaa1111", "bbbb2222", "cccc3333"]
        mocks["tmux"].session_exists.return_value = False
        mocks["profile"].side_effect = lambda name: AgentProfile(name=name, description=name)
        provider = AsyncMock()
        provider.identity_verified = True
        provider.initialize.return_value = True
        mocks["providers"].create_provider.return_value = provider
        mocks["fifo_dir"].__truediv__ = MagicMock(return_value="fake.fifo")
        yield mocks
        for p in patchers:
            p.stop()

    @pytest.mark.asyncio
    async def test_keyed_create_distinguishes_memory_packs(self, real_create):
        first_pack = {"keys": ["first"], "query": "", "access": "read_write"}
        second_pack = {"keys": ["second"], "query": "", "access": "read_write"}
        with (
            patch(
                "cli_agent_orchestrator.services.settings_service.is_memory_enabled",
                return_value=True,
            ),
            patch(
                "cli_agent_orchestrator.services.settings_service.is_memory_briefing_enabled",
                return_value=True,
            ),
            patch(
                "cli_agent_orchestrator.services.memory_gateway.remote_memory_url",
                return_value=None,
            ),
            patch(
                "cli_agent_orchestrator.services.memory_briefing.attach_briefing",
                new_callable=AsyncMock,
                return_value={"briefed": [], "dropped": [], "digest": "a" * 64},
            ),
        ):
            first = await create_terminal(
                "kiro_cli",
                "developer",
                new_session=True,
                idempotency_key="job-brief",
                memory_pack=first_pack,
            )
            second = await create_terminal(
                "kiro_cli",
                "developer",
                new_session=True,
                idempotency_key="job-brief",
                memory_pack=second_pack,
            )
            assert first.id != second.id
            assert real_create["providers"].create_provider.call_count == 2
            assert (
                await create_terminal(
                    "kiro_cli",
                    "developer",
                    new_session=True,
                    idempotency_key="job-brief",
                    memory_pack=first_pack,
                )
            ).id == first.id
            assert (
                await create_terminal(
                    "kiro_cli",
                    "developer",
                    new_session=True,
                    idempotency_key="job-brief",
                    memory_pack=second_pack,
                )
            ).id == second.id
            assert real_create["providers"].create_provider.call_count == 2

    @pytest.mark.asyncio
    async def test_keyed_create_for_a_key_held_by_another_request_creates_fresh(self, real_create):
        first = await create_terminal(
            "kiro_cli", "developer", new_session=True, idempotency_key="job-1"
        )
        # A DIFFERENT request under the same key: its own terminal, not a 409.
        second = await create_terminal(
            "kiro_cli", "reviewer", new_session=True, idempotency_key="job-1"
        )
        assert (first.id, second.id) == ("aaaa1111", "bbbb2222")
        assert real_create["providers"].create_provider.call_count == 2

        # Each request stays idempotent for its own retries.
        assert (
            await create_terminal("kiro_cli", "reviewer", new_session=True, idempotency_key="job-1")
        ).id == "bbbb2222"
        assert (
            await create_terminal(
                "kiro_cli", "developer", new_session=True, idempotency_key="job-1"
            )
        ).id == "aaaa1111"
        assert real_create["providers"].create_provider.call_count == 2

    @pytest.mark.asyncio
    async def test_lookup_only_answers_alike_for_unused_and_foreign_keys(self, real_create):
        with pytest.raises(IdempotencyKeyNotFound) as unused:
            await create_terminal(
                "kiro_cli",
                "reviewer",
                new_session=True,
                idempotency_key="job-1",
                lookup_only=True,
            )
        await create_terminal("kiro_cli", "developer", new_session=True, idempotency_key="job-1")

        # Same status and same message as before the key was claimed: the
        # caller cannot tell that another request now holds it.
        with pytest.raises(IdempotencyKeyNotFound) as foreign:
            await create_terminal(
                "kiro_cli",
                "reviewer",
                new_session=True,
                idempotency_key="job-1",
                lookup_only=True,
            )
        assert str(foreign.value) == str(unused.value)
        assert real_create["providers"].create_provider.call_count == 1

        # The owner's own lookup still resolves.
        found = await create_terminal(
            "kiro_cli", "developer", new_session=True, idempotency_key="job-1", lookup_only=True
        )
        assert found.id == "aaaa1111"


class TestCreateTerminalWorktree:
    """issue #100 Phase 1: use_worktree wiring in create_terminal.

    worktree_service itself is real-git-tested in test_worktree_service.py;
    these tests mock it to verify create_terminal's OWN wiring (call order,
    working_directory override, rollback-on-failure) without needing a real
    git repo.
    """

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.worktree_service")
    async def test_use_worktree_overrides_working_directory_for_the_new_window(
        self,
        mock_worktree_service,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        tmp_path,
    ):
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = True
        mock_tmux.create_window.return_value = "developer-abcd"
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")
        # Both directories are real: create_terminal validates the EFFECTIVE launch
        # cwd (post-worktree-override) before handing it to tmux. Using a real
        # SOURCE dir too is deliberate -- it means the assertions below fail on the
        # override semantics rather than on a synthetic path being rejected first,
        # so this test still catches a regression that resolves the cwd before the
        # worktree block instead of after it.
        source_dir = tmp_path / "some" / "subdir"
        source_dir.mkdir(parents=True)
        worktree_dir = tmp_path / "worktrees" / "test1234"
        worktree_dir.mkdir(parents=True)
        mock_worktree_service.find_repo_root.return_value = "/repo"
        mock_worktree_service.create_worktree.return_value = str(worktree_dir)

        result = await create_terminal(
            "kiro_cli",
            "developer",
            session_name="cao-existing",
            working_directory=str(source_dir),
            use_worktree=True,
        )

        assert result.id == "test1234"
        mock_worktree_service.find_repo_root.assert_called_once_with(str(source_dir))
        mock_worktree_service.create_worktree.assert_called_once_with("/repo", "test1234")
        # The worktree path -- NOT the originally-given working_directory -- is
        # what actually reaches the tmux window (create_window's 4th positional
        # arg, per its own call site in terminal_service.py).
        assert mock_tmux.create_window.call_args.args[3] == os.path.realpath(worktree_dir)
        # ...and is also what gets persisted as the terminal's working_directory,
        # so list_sessions ownership metadata points at the isolated checkout.
        assert mock_db_create.call_args.kwargs["working_directory"] == os.path.realpath(
            worktree_dir
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.worktree_service")
    async def test_use_worktree_false_never_touches_worktree_service(
        self,
        mock_worktree_service,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """Default False = today's exact behavior, unchanged."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = True
        mock_tmux.create_window.return_value = "developer-abcd"
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

        await create_terminal("kiro_cli", "developer", session_name="cao-existing")

        mock_worktree_service.find_repo_root.assert_not_called()
        mock_worktree_service.create_worktree.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.worktree_service")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    async def test_use_worktree_propagates_a_repo_resolution_failure(
        self,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_worktree_service,
    ):
        """A non-git working_directory must fail fast, before any tmux session/
        window is touched -- not silently fall back to shared-directory
        behavior, which would defeat the isolation use_worktree promises."""
        from cli_agent_orchestrator.services.worktree_service import WorktreeError

        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_worktree_service.WorktreeError = WorktreeError
        mock_worktree_service.find_repo_root.side_effect = WorktreeError("not a git repo")

        with pytest.raises(WorktreeError):
            await create_terminal("kiro_cli", "developer", new_session=True, use_worktree=True)

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.services.terminal_service.worktree_service")
    async def test_use_worktree_rolls_back_the_worktree_on_a_later_failure(
        self,
        mock_worktree_service,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        tmp_path,
    ):
        """The worktree WAS created before provider.initialize() failed later --
        the failure-cleanup path must roll it back too, or a provider-init
        timeout on a worktree-backed terminal leaves an orphan worktree/branch
        with no CAO-side record pointing at it."""
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = True
        mock_tmux.create_window.return_value = "developer-abcd"
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.side_effect = TimeoutError("provider init timed out")
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")
        # Real directory so the effective-cwd validation passes and the failure
        # under test is the provider-init timeout this test is actually about.
        worktree_dir = tmp_path / "worktrees" / "test1234"
        worktree_dir.mkdir(parents=True)
        mock_worktree_service.find_repo_root.return_value = "/repo"
        mock_worktree_service.create_worktree.return_value = str(worktree_dir)

        with pytest.raises(TimeoutError):
            await create_terminal(
                "kiro_cli",
                "developer",
                session_name="cao-existing",
                use_worktree=True,
            )

        mock_worktree_service.remove_worktree.assert_called_once_with("/repo", "test1234")


class TestCreateTerminalEnvVars:
    """Tests for env_vars handling on both session paths (issues #248/#408).

    #408 regression: the new_session=False branch previously passed only the
    persisted session env to create_window and silently DROPPED the explicit
    env_vars argument, so per-step workflow routing ids
    (CAO_WORKFLOW_RUN_ID/STEP_ID) never reached the terminal.
    """

    def _wire_happy_mocks(
        self,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_provider_manager,
        mock_fifo_dir,
        *,
        session_exists,
    ):
        mock_gen_id.return_value = "test1234"
        mock_gen_session.return_value = "cao-session"
        mock_gen_window.return_value = "developer-abcd"
        mock_tmux.session_exists.return_value = session_exists
        mock_tmux.create_window.return_value = "developer-abcd"
        mock_provider = AsyncMock()
        mock_provider.identity_verified = True
        mock_provider.initialize.return_value = True
        mock_provider_manager.create_provider.return_value = mock_provider
        mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_session_env")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_env_vars_reach_window_in_existing_session(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_get_session_env,
    ):
        """#408 happy path: explicit env_vars must reach create_window's
        extra_env on the new_session=False path (merged with session env)."""
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        self._wire_happy_mocks(
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_provider_manager,
            mock_fifo_dir,
            session_exists=True,
        )
        mock_get_session_env.return_value = {"SESSION_VAR": "from-session"}

        await create_terminal(
            "kiro_cli",
            "developer",
            session_name="cao-existing",
            new_session=False,
            env_vars={"CAO_WORKFLOW_RUN_ID": "run-1", "CAO_WORKFLOW_STEP_ID": "s1"},
        )

        extra_env = mock_tmux.create_window.call_args.kwargs["extra_env"]
        # Both the persisted session env AND the per-step vars are present.
        assert extra_env == {
            "SESSION_VAR": "from-session",
            "CAO_WORKFLOW_RUN_ID": "run-1",
            "CAO_WORKFLOW_STEP_ID": "s1",
        }

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_session_env")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_per_step_env_var_wins_over_persisted_session_var(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_get_session_env,
    ):
        """#408 conflict rule: on a same-named key the explicit per-step value
        wins over the persisted session value."""
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        self._wire_happy_mocks(
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_provider_manager,
            mock_fifo_dir,
            session_exists=True,
        )
        mock_get_session_env.return_value = {"SHARED_KEY": "session-value", "KEEP": "kept"}

        await create_terminal(
            "kiro_cli",
            "developer",
            session_name="cao-existing",
            new_session=False,
            env_vars={"SHARED_KEY": "per-step-value"},
        )

        extra_env = mock_tmux.create_window.call_args.kwargs["extra_env"]
        assert extra_env["SHARED_KEY"] == "per-step-value"  # per-step wins
        assert extra_env["KEEP"] == "kept"  # non-conflicting session var kept

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.get_session_env")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_no_env_vars_existing_session_uses_session_env_only(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_get_session_env,
    ):
        """env_vars=None on new_session=False: the window still gets exactly the
        persisted session env (pre-#408 behavior preserved)."""
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        self._wire_happy_mocks(
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_provider_manager,
            mock_fifo_dir,
            session_exists=True,
        )
        mock_get_session_env.return_value = {"SESSION_VAR": "from-session"}

        await create_terminal(
            "kiro_cli", "developer", session_name="cao-existing", new_session=False
        )

        extra_env = mock_tmux.create_window.call_args.kwargs["extra_env"]
        assert extra_env == {"SESSION_VAR": "from-session"}

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session")
    @patch("cli_agent_orchestrator.services.terminal_service.set_session_env")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_window_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_session_name")
    @patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id")
    @patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile")
    async def test_new_session_true_path_unchanged(
        self,
        mock_load_profile,
        mock_gen_id,
        mock_gen_session,
        mock_gen_window,
        mock_tmux,
        mock_db_create,
        mock_provider_manager,
        mock_fifo_dir,
        mock_fifo_manager,
        mock_status_monitor,
        mock_set_session_env,
        mock_delete_terminals_by_session,
    ):
        """new_session=True is untouched by #408: env_vars go verbatim to
        create_session's extra_env and are persisted via set_session_env."""
        mock_load_profile.return_value = AgentProfile(name="developer", description="Developer")
        self._wire_happy_mocks(
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_provider_manager,
            mock_fifo_dir,
            session_exists=False,
        )

        await create_terminal(
            "kiro_cli",
            "developer",
            new_session=True,
            env_vars={"FOO": "bar"},
        )

        assert mock_tmux.create_session.call_args.kwargs["extra_env"] == {"FOO": "bar"}
        mock_set_session_env.assert_called_once_with("cao-session", {"FOO": "bar"})
        mock_tmux.create_window.assert_not_called()


class TestGetTerminal:
    """Tests for get_terminal function."""

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_terminal_success(self, mock_get_metadata, mock_status_monitor):
        """Test getting terminal successfully."""
        from cli_agent_orchestrator.services.status_monitor import StatusObservation

        mock_get_metadata.return_value = {
            "id": "test1234",
            "tmux_window": "developer-abcd",
            "provider": "kiro_cli",
            "tmux_session": "cao-session",
            "agent_profile": "developer",
            "session_incarnation_id": "inc-current",
            "last_active": datetime.now(),
        }
        mock_status_monitor.status_observation.return_value = StatusObservation(
            TerminalStatus.IDLE, 1
        )

        result = get_terminal("test1234")

        assert result["id"] == "test1234"
        assert result["status"] == TerminalStatus.IDLE.value
        assert result["session_incarnation_id"] == "inc-current"

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_terminal_publishes_cross_node_creator_from_session_env(
        self, mock_get_metadata, mock_status_monitor
    ):
        """A worker placed here from another node has caller_id None; its
        creator is the CAO_CALLBACK_TERMINAL_ID the supervisor injected (#912)."""
        mock_get_metadata.return_value = {
            "id": "test1234",
            "tmux_window": "developer-abcd",
            "provider": "kiro_cli",
            "tmux_session": "cao-remote-ses",
            "agent_profile": "developer",
            "caller_id": None,
            "last_active": datetime.now(),
        }
        from cli_agent_orchestrator.services.status_monitor import StatusObservation

        mock_status_monitor.status_observation.return_value = StatusObservation(
            TerminalStatus.IDLE, 1
        )
        with patch(
            "cli_agent_orchestrator.services.terminal_service.get_session_env",
            return_value={
                "CAO_CALLBACK_URL": "http://supervisor:9889",
                "CAO_CALLBACK_TERMINAL_ID": "0badf00d",
            },
        ) as mock_env:
            result = get_terminal("test1234")
        mock_env.assert_called_once_with("cao-remote-ses")
        assert result["caller_id"] is None
        assert result["callback_terminal_id"] == "0badf00d"

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_terminal_callback_creator_is_none_for_local_rows(
        self, mock_get_metadata, mock_status_monitor
    ):
        mock_get_metadata.return_value = {
            "id": "test1234",
            "tmux_window": "developer-abcd",
            "provider": "kiro_cli",
            "tmux_session": "cao-session",
            "agent_profile": "developer",
            "caller_id": "abcd1234",
            "last_active": datetime.now(),
        }
        from cli_agent_orchestrator.services.status_monitor import StatusObservation

        mock_status_monitor.status_observation.return_value = StatusObservation(
            TerminalStatus.IDLE, 1
        )
        with patch(
            "cli_agent_orchestrator.services.terminal_service.get_session_env",
            return_value={"FOO": "bar"},
        ):
            result = get_terminal("test1234")
        assert result["callback_terminal_id"] is None

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_terminal_not_found(self, mock_get_metadata):
        """Test getting non-existent terminal."""
        mock_get_metadata.return_value = None

        with pytest.raises(ValueError, match="not found"):
            get_terminal("nonexistent")

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_terminal_no_provider(self, mock_get_metadata, mock_status_monitor):
        """Test getting terminal returns status from status_monitor."""
        from cli_agent_orchestrator.services.status_monitor import StatusObservation

        mock_get_metadata.return_value = {
            "id": "test1234",
            "tmux_window": "developer-abcd",
            "provider": "kiro_cli",
            "tmux_session": "cao-session",
            "agent_profile": "developer",
            "last_active": datetime.now(),
        }
        mock_status_monitor.status_observation.return_value = StatusObservation(
            TerminalStatus.UNKNOWN, 0
        )

        result = get_terminal("test1234")

        assert result["status"] == TerminalStatus.UNKNOWN.value


class TestGetWorkingDirectory:
    """Tests for get_working_directory function."""

    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_working_directory_success(self, mock_get_metadata, mock_tmux):
        """Test getting working directory successfully."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_tmux.get_pane_working_directory.return_value = "/home/user/project"

        result = get_working_directory("test1234")

        assert result == "/home/user/project"

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_working_directory_not_found(self, mock_get_metadata):
        """Test getting working directory for non-existent terminal."""
        mock_get_metadata.return_value = None

        with pytest.raises(ValueError, match="not found"):
            get_working_directory("nonexistent")


class TestSendInput:
    """Tests for send_input function."""

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_input_success(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_pm,
        mock_update,
        mock_status_monitor,
        mock_memory_service,
    ):
        """Test sending input successfully."""
        mock_memory_service.return_value.get_curated_memory_context.return_value = ""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_provider = mock_pm.get_provider.return_value
        mock_provider.paste_enter_count = 2
        mock_provider.paste_submit_delay = 0.3

        result = send_input("test1234", "test message")

        assert result is True
        mock_tmux.send_keys.assert_called_once_with(
            "cao-session",
            "developer-abcd",
            "test message",
            enter_count=2,
            force_bracketed_paste=True,
            submit_delay=0.3,
            pre_write_hook=ANY,
        )
        mock_update.assert_called_once_with("test1234")

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_input_clears_rolling_buffer_preserving_arm(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_pm,
        mock_update,
        mock_status_monitor,
        mock_memory_service,
    ):
        """send_input clears the byte buffer AFTER arming the sticky latch.

        Uses clear_rolling_buffer (byte-only) rather than reset_buffer so the
        arm set by notify_input_sent survives. Without this distinction, the
        buffer-clear would also wipe the arm, latch-blocking the subsequent
        IDLE→PROCESSING transition and causing the terminal to read IDLE for
        the entire busy turn (regression seen in test_supervisor_assign_and_
        handoff — supervisor completed real work but wait_until_status timed
        out because status never left IDLE).

        The buffer clear itself is still needed to prevent stale idle
        placeholders from the pre-task buffer combining with input_received=
        True to trigger a false COMPLETED (the handoff-worker-killed-in-8s bug).
        """
        mock_memory_service.return_value.get_curated_memory_context.return_value = ""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_provider = mock_pm.get_provider.return_value
        mock_provider.paste_enter_count = 2
        mock_provider.paste_submit_delay = 1.0
        mock_status_monitor.get_status.return_value = TerminalStatus.IDLE

        send_input("test1234", "hello worker")

        mock_provider.mark_input_received.assert_called_once()
        mock_provider.record_dispatched_message.assert_called_once_with("hello worker")
        mock_status_monitor.notify_input_sent.assert_called_once_with("test1234")
        # The active provider receives the same explicit buffer-generation
        # boundary, so stateful detectors never compare post-dispatch output
        # with the discarded rolling buffer.
        mock_status_monitor.clear_rolling_buffer.assert_called_once_with("test1234", mock_provider)
        # reset_buffer would wipe the arm — must NOT be called on send_input.
        mock_status_monitor.reset_buffer.assert_not_called()

        # Ordering guard: clear and the provider turn marker must both run
        # BEFORE send_keys. send_keys includes a submit-delay sleep during
        # which the agent can start emitting output; a post-send_keys clear or
        # marker would parse that first chunk against stale state. Attach all
        # three calls to a shared manager so we can assert their order.
        manager = MagicMock()
        manager.attach_mock(mock_status_monitor.clear_rolling_buffer, "clear")
        manager.attach_mock(mock_provider.mark_input_received, "mark_input")
        manager.attach_mock(mock_provider.record_dispatched_message, "record_message")
        manager.attach_mock(mock_tmux.send_keys, "send_keys")
        # Re-run with the manager wired in to capture ordered calls.
        mock_status_monitor.reset_mock()
        mock_provider.reset_mock()
        mock_tmux.reset_mock()
        manager.reset_mock()
        manager.attach_mock(mock_status_monitor.clear_rolling_buffer, "clear")
        manager.attach_mock(mock_provider.mark_input_received, "mark_input")
        manager.attach_mock(mock_provider.record_dispatched_message, "record_message")
        manager.attach_mock(mock_tmux.send_keys, "send_keys")
        send_input("test1234", "hello again")
        ordered = [c[0] for c in manager.mock_calls]
        assert (
            ordered.index("clear")
            < ordered.index("mark_input")
            < ordered.index("record_message")
            < ordered.index("send_keys")
        ), f"clear and mark_input must precede send_keys; got order {ordered}"

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_input_blocks_assign_when_provider_waits_for_user_answer(
        self, mock_get_metadata, mock_tmux, mock_pm, mock_update, mock_status_monitor
    ):
        """Orchestrated task text must not answer an active provider prompt."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_provider = mock_pm.get_provider.return_value
        mock_provider.blocks_orchestrated_input_while_waiting_user_answer = True
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER

        with pytest.raises(TerminalInputBlockedError, match="waiting for a user answer"):
            send_input("test1234", "new task", orchestration_type="assign")

        mock_tmux.send_keys.assert_not_called()
        mock_update.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_input_blocked_message_uses_enum_value(
        self, mock_get_metadata, mock_tmux, mock_pm, mock_update, mock_status_monitor
    ):
        """Conflict text should say 'assign', not 'OrchestrationType.ASSIGN'."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_provider = mock_pm.get_provider.return_value
        mock_provider.blocks_orchestrated_input_while_waiting_user_answer = True
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER

        with pytest.raises(TerminalInputBlockedError) as exc_info:
            send_input("test1234", "new task", orchestration_type=OrchestrationType.ASSIGN)

        assert "sending assign input" in str(exc_info.value)
        assert "OrchestrationType.ASSIGN" not in str(exc_info.value)
        mock_tmux.send_keys.assert_not_called()
        mock_update.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_input_blocks_send_message_when_provider_waits_for_user_answer(
        self, mock_get_metadata, mock_tmux, mock_pm, mock_update, mock_status_monitor
    ):
        """Inbox (send_message) text must not answer an active provider prompt either (#896).

        Before this fix the guard only covered ASSIGN/HANDOFF, so an inbox
        delivery was pasted into an open AskUserQuestion dialog: the dialog ate
        the text and the trailing Enter selected whichever option was
        highlighted, while the message was marked DELIVERED.
        """
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_provider = mock_pm.get_provider.return_value
        mock_provider.blocks_orchestrated_input_while_waiting_user_answer = True
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER

        with pytest.raises(TerminalInputBlockedError, match="waiting for a user answer") as exc:
            send_input(
                "test1234",
                "inbox message",
                orchestration_type=OrchestrationType.SEND_MESSAGE,
            )

        assert "sending send_message input" in str(exc.value)
        mock_tmux.send_keys.assert_not_called()
        mock_update.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_input_allows_manual_answer_when_provider_waits_for_user_answer(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_pm,
        mock_update,
        mock_status_monitor,
        mock_memory_service,
    ):
        """Manual input can still answer clarify/approval prompts."""
        mock_memory_service.return_value.get_curated_memory_context.return_value = ""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_provider = mock_pm.get_provider.return_value
        mock_provider.blocks_orchestrated_input_while_waiting_user_answer = True
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
        mock_provider.paste_enter_count = 1
        mock_provider.paste_submit_delay = 0.3

        result = send_input("test1234", "1")

        assert result is True
        mock_tmux.send_keys.assert_called_once_with(
            "cao-session",
            "developer-abcd",
            "1",
            enter_count=1,
            force_bracketed_paste=True,
            submit_delay=0.3,
            pre_write_hook=ANY,
        )
        mock_update.assert_called_once_with("test1234")

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_input_blocks_delivery_into_error_terminal(
        self, mock_get_metadata, mock_tmux, mock_pm, mock_update, mock_status_monitor
    ):
        """Delivery into a terminal in ERROR state must be refused (dead-terminal guard)."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "codex-abcd",
        }
        mock_provider = mock_pm.get_provider.return_value
        mock_provider.blocks_orchestrated_input_while_waiting_user_answer = False
        mock_status_monitor.get_status.return_value = TerminalStatus.ERROR

        with pytest.raises(TerminalInputBlockedError, match="ERROR state"):
            send_input("test1234", "hello worker")

        mock_tmux.send_keys.assert_not_called()
        mock_update.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_input_not_found(self, mock_get_metadata):
        """Test sending input to non-existent terminal."""
        mock_get_metadata.return_value = None

        with pytest.raises(ValueError, match="not found"):
            send_input("nonexistent", "message")


class TestGetOutput:
    """Tests for get_output function."""

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_full(self, mock_get_metadata, mock_tmux, mock_status_monitor):
        """Test getting full output."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "full terminal output"

        result = get_output("test1234", OutputMode.FULL)

        assert result == "full terminal output"

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_screen_reads_backend_visible_only(
        self, mock_get_metadata, mock_backend, mock_status_monitor
    ):
        """SCREEN reads the backend with visible_only=True, never the buffer."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_backend.get_screen.return_value = "line1\nline2\n\n\n"

        result = get_output("test1234", OutputMode.SCREEN)

        assert result == "line1\nline2"
        mock_backend.get_screen.assert_called_once_with("cao-session", "developer-abcd")
        mock_backend.get_history.assert_not_called()
        mock_status_monitor.get_buffer.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_screen_failed_read_raises(
        self, mock_get_metadata, mock_backend, mock_status_monitor
    ):
        """Copilot on #2048: a screen the backend could not read is an error, not ""."""
        from cli_agent_orchestrator.backends.base import TerminalBackendError

        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_backend.get_screen.side_effect = TerminalBackendError("pane read failed")

        with pytest.raises(TerminalBackendError):
            get_output("test1234", OutputMode.SCREEN)
        mock_status_monitor.get_buffer.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_full_does_not_use_the_screen_read(
        self, mock_get_metadata, mock_backend, mock_status_monitor
    ):
        """FULL keeps its buffer-then-get_history read; only SCREEN uses get_screen."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = ""
        mock_backend.get_history.return_value = ""

        assert get_output("test1234", OutputMode.FULL) == ""
        mock_backend.get_screen.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_screen_preserves_leading_and_inner_blanks(
        self, mock_get_metadata, mock_backend, mock_status_monitor
    ):
        """SCREEN drops trailing blank lines but keeps leading/inner layout."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_backend.get_screen.return_value = "\nheader\n\nbody\n\n"

        result = get_output("test1234", OutputMode.SCREEN)

        assert result == "\nheader\n\nbody"

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last(self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_pm):
        """Test getting last message."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "full terminal output"
        mock_provider = MagicMock()
        mock_provider.extract_last_message_from_script.return_value = "last message"
        mock_pm.get_provider.return_value = mock_provider

        result = get_output("test1234", OutputMode.LAST)

        assert result == "last message"

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_returns_empty_without_escalating(
        self, mock_get_metadata, mock_backend, mock_status_monitor, mock_pm
    ):
        """A confirmed empty Codex response must not fall back to old output."""
        from pathlib import Path

        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "older non-empty output"
        capture = (
            Path(__file__).parents[1] / "providers/fixtures/codex_empty_turn_completed.txt"
        ).read_text()
        backend = MagicMock()
        backend.get_history.return_value = "› Previous message\n› Ask Codex to do anything\n"
        mock_backend.get_history.return_value = capture

        provider = CodexProvider("test1234", "cao-session", "developer-abcd")
        provider._ends_turns_with_footer = True
        provider._codex_version = (0, 162, 1)
        with patch("cli_agent_orchestrator.providers.codex.get_backend", return_value=backend):
            provider.notify_status_buffer_reset(1)
            provider.mark_input_received()
            provider.record_dispatched_message(
                "ACK: agente disponible\n\n"
                "[Message from terminal worker. Use send_message MCP tool for any follow-up work.]"
            )
        mock_backend.get_history.return_value = capture
        mock_backend.get_history.reset_mock()
        mock_pm.get_provider.return_value = provider

        assert get_output("test1234", OutputMode.LAST) == ""
        mock_backend.get_history.assert_called_once_with(
            "cao-session", "developer-abcd", tail_lines=200
        )

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_not_found(self, mock_get_metadata):
        """Test getting output from non-existent terminal."""
        mock_get_metadata.return_value = None

        with pytest.raises(ValueError, match="not found"):
            get_output("nonexistent")

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_no_provider(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_pm
    ):
        """Test getting last message when provider not found."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "full output"
        mock_pm.get_provider.return_value = None

        with pytest.raises(ValueError, match="Provider not found"):
            get_output("test1234", OutputMode.LAST)

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_pinned_depth_extraction_failure_raises_output_extraction_error(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_pm
    ):
        """A missing response marker is not a bad reference (issue #570).

        Providers that pin ``extraction_tail_lines`` (opencode_cli, kiro_cli)
        take the retry path, which re-raises once the attempts are spent. That
        must surface as OutputExtractionError so the API boundary can tell it
        apart from an unknown-terminal ValueError and stop returning 404.
        """
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "full output"
        mock_provider = MagicMock()
        mock_provider.extraction_tail_lines = 200
        mock_provider.extraction_retries = 0
        mock_provider.extract_last_message_from_script.side_effect = ValueError(
            "No completion marker found after last user message"
        )
        mock_pm.get_provider.return_value = mock_provider

        with pytest.raises(OutputExtractionError, match="No completion marker"):
            get_output("test1234", OutputMode.LAST)

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_extraction_error_is_still_a_value_error(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_pm
    ):
        """Callers that catch ValueError keep working (issue #570)."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "full output"
        mock_provider = MagicMock()
        mock_provider.extraction_tail_lines = 200
        mock_provider.extraction_retries = 0
        mock_provider.extract_last_message_from_script.side_effect = ValueError("no marker")
        mock_pm.get_provider.return_value = mock_provider

        with pytest.raises(ValueError):
            get_output("test1234", OutputMode.LAST)

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_escalates_and_finds_marker(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_provider_manager
    ):
        """Escalating fetch: marker not found at 200 lines, found at 500."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "buffered output"
        mock_tmux.get_history.return_value = "output"
        mock_provider = MagicMock(
            spec=[
                "extract_last_message_from_script",
                "extraction_retries",
            ]
        )  # no extraction_tail_lines attribute → escalation path
        mock_provider.extract_last_message_from_script.side_effect = [
            ValueError("no marker"),  # 200-line attempt fails
            "found at 500",  # 500-line attempt succeeds
        ]
        mock_provider_manager.get_provider.return_value = mock_provider

        result = get_output("test1234", OutputMode.LAST)

        assert result == "found at 500"
        assert mock_tmux.get_history.call_count == 2

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_escalates_all_steps_then_no_response(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_provider_manager
    ):
        """Escalating fetch: marker never found, sparse buffer — returns NO RESPONSE prefix."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "buffered output"
        # Short output (few lines) — agent never produced text response
        mock_tmux.get_history.return_value = "raw tail content"
        mock_provider = MagicMock(
            spec=[
                "extract_last_message_from_script",
                "extraction_retries",
            ]
        )  # no extraction_tail_lines attribute → escalation path
        mock_provider.extract_last_message_from_script.side_effect = ValueError("no marker")
        mock_provider_manager.get_provider.return_value = mock_provider

        result = get_output("test1234", OutputMode.LAST)

        assert result.startswith("[NO RESPONSE")
        assert "agent completed without producing a text response" in result
        assert "raw tail content" in result
        # 4 escalation steps + 1 full_history attempt = 5 total
        assert mock_tmux.get_history.call_count == 5
        # Last call must use full_history=True
        _, last_kwargs = mock_tmux.get_history.call_args
        assert last_kwargs.get("full_history") is True

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_escalates_all_steps_then_partial_overflow(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_provider_manager
    ):
        """Escalating fetch: marker never found, buffer near-full — returns PARTIAL RESPONSE (overflow)."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "buffered output"
        # Simulate near-full buffer (>= 90% of 5000 = 4500 lines)
        large_output = "\n".join(f"line {i}" for i in range(4800))
        mock_tmux.get_history.return_value = large_output
        mock_provider = MagicMock(
            spec=[
                "extract_last_message_from_script",
                "extraction_retries",
            ]
        )  # no extraction_tail_lines attribute → escalation path
        mock_provider.extract_last_message_from_script.side_effect = ValueError("no marker")
        mock_provider_manager.get_provider.return_value = mock_provider

        result = get_output("test1234", OutputMode.LAST)

        assert result.startswith("[PARTIAL RESPONSE")
        assert "buffer overflow likely" in result
        assert "4800 lines retrieved" in result
        # 4 escalation steps + 1 full_history attempt = 5 total
        assert mock_tmux.get_history.call_count == 5

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_clips_the_ladder_and_threshold_to_the_backends_read_cap(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_provider_manager
    ):
        """A backend that can only return N lines per read must be classified
        against N, not against the deepest rung it can never reach (#728).

        herdr clamps every ``pane read`` to 1000 lines (herdr v0.9.5
        ``src/app/api_helpers.rs:117``). Against the fixed 4500-line threshold
        a herdr pane that overflowed its whole readable depth was reported as
        "sparse buffer -> the agent produced no text response", and the
        supervisor re-delegated a task the worker had finished.
        """
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "buffered output"
        mock_tmux.max_history_lines = 1000

        def clamped_history(*args, **kwargs):
            # The pane holds far more than the cap; herdr hands back the cap.
            requested = kwargs.get("tail_lines") or 1000
            return "\n".join(f"worker line {i}" for i in range(min(requested, 1000)))

        mock_tmux.get_history.side_effect = clamped_history
        mock_provider = MagicMock(
            spec=[
                "extract_last_message_from_script",
                "extraction_retries",
            ]
        )  # no extraction_tail_lines attribute → escalation path
        mock_provider.extract_last_message_from_script.side_effect = ValueError("no marker")
        mock_provider_manager.get_provider.return_value = mock_provider

        result = get_output("test1234", OutputMode.LAST)

        # 1000 lines is >= 90% of the 1000 the backend can serve: overflow.
        assert result.startswith("[PARTIAL RESPONSE"), result[:120]
        assert "1000 lines retrieved" in result
        assert "worker line 999" in result
        # The rung above the cap is dead weight on this backend and is skipped.
        requested = [c.kwargs.get("tail_lines") for c in mock_tmux.get_history.call_args_list]
        assert 5000 not in requested, requested
        assert requested[:3] == [200, 500, 1000], requested
        # 3 rungs within the cap + 1 full_history attempt.
        assert mock_tmux.get_history.call_count == 4
        _, last_kwargs = mock_tmux.get_history.call_args
        assert last_kwargs.get("full_history") is True

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_sparse_pane_under_the_read_cap_is_still_no_response(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_provider_manager
    ):
        """The numbers #728 reported on herdr: the 5000-line rung returned 604
        lines and the flagless full read returned 80.

        herdr serves up to 1000 lines, so a 604-line read means the pane HELD
        604 lines, with no marker among them. Read depth is not what lost that
        reply, and this code cannot recover it; the honest label is NO RESPONSE
        with the full 604 lines attached. This test documents that gap so the
        herdr half of #728 is tracked as its own defect, not claimed here.
        """
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "buffered output"
        mock_tmux.max_history_lines = 1000

        held = "\n".join(f"worker line {i}" for i in range(604))

        def herdr_like_history(*args, **kwargs):
            requested = kwargs.get("tail_lines") or 1000
            return "\n".join(held.split("\n")[-min(requested, 1000) :])

        mock_tmux.get_history.side_effect = herdr_like_history
        mock_provider = MagicMock(
            spec=[
                "extract_last_message_from_script",
                "extraction_retries",
            ]
        )  # no extraction_tail_lines attribute → escalation path
        mock_provider.extract_last_message_from_script.side_effect = ValueError("no marker")
        mock_provider_manager.get_provider.return_value = mock_provider

        result = get_output("test1234", OutputMode.LAST)

        assert result.startswith("[NO RESPONSE")
        assert "604 lines in buffer" in result
        # Everything the pane held is handed back, not a screenful of it.
        assert "worker line 0" in result and "worker line 603" in result

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_keeps_the_deepest_capture_when_the_ladder_is_not_monotonic(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_provider_manager
    ):
        """A deeper rung that reads SHALLOWER than an earlier one must not shrink
        what the supervisor receives (#728).

        Shaped like the herdr report (a capped backend whose final full read
        came back as a screenful): the rungs return the 1000-line cap, the
        full_history read returns 80 lines. Counting the final read's lines
        would report "sparse buffer -> no text response" for a worker that
        filled the whole readable depth.
        """
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "buffered output"
        mock_tmux.max_history_lines = 1000

        deep_tail = "\n".join(f"worker line {i}" for i in range(1000))

        def history_side_effect(*args, **kwargs):
            if kwargs.get("full_history"):
                # A misbehaving last rung: roughly a screenful.
                return "\n".join(f"tail line {i}" for i in range(80))
            requested = kwargs.get("tail_lines") or 1000
            return "\n".join(deep_tail.split("\n")[-min(requested, 1000) :])

        mock_tmux.get_history.side_effect = history_side_effect
        mock_provider = MagicMock(
            spec=[
                "extract_last_message_from_script",
                "extraction_retries",
            ]
        )  # no extraction_tail_lines attribute → escalation path
        mock_provider.extract_last_message_from_script.side_effect = ValueError("no marker")
        mock_provider_manager.get_provider.return_value = mock_provider

        result = get_output("test1234", OutputMode.LAST)

        # Classified from the deepest capture (1000 lines >= 900), not from the
        # 80 lines the final rung returned.
        assert result.startswith("[PARTIAL RESPONSE")
        assert "buffer overflow likely" in result
        assert "1000 lines retrieved" in result
        # And the content handed back is the deepest capture, not the shallowest.
        assert "worker line 999" in result
        assert "tail line 0" not in result

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_full_history_fallback_finds_marker(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_provider_manager
    ):
        """After all escalation steps fail, full_history=True recovers the marker."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "buffered output"
        mock_provider = MagicMock(
            spec=[
                "extract_last_message_from_script",
                "extraction_retries",
            ]
        )  # no extraction_tail_lines attribute → escalation path

        # Tail-based reads fail (marker too far back), full_history read succeeds
        def history_side_effect(*args, **kwargs):
            if kwargs.get("full_history"):
                return "full scrollback with ⏺ marker"
            return "raw tail content without marker"

        mock_tmux.get_history.side_effect = history_side_effect

        def extract_side_effect(output):
            if "full scrollback" in output:
                return "recovered response"
            raise ValueError("no marker")

        mock_provider.extract_last_message_from_script.side_effect = extract_side_effect
        mock_provider_manager.get_provider.return_value = mock_provider

        result = get_output("test1234", OutputMode.LAST)

        assert result == "recovered response"
        assert mock_tmux.get_history.call_count == 5  # 4 steps + 1 full_history
        _, last_kwargs = mock_tmux.get_history.call_args
        assert last_kwargs.get("full_history") is True

    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_get_output_last_fixed_extraction_tail_lines_skips_escalation(
        self, mock_get_metadata, mock_tmux, mock_status_monitor, mock_provider_manager
    ):
        """Providers that declare extraction_tail_lines bypass escalation entirely."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_buffer.return_value = "buffered output"
        mock_tmux.get_history.return_value = "output"
        mock_provider = MagicMock()
        mock_provider.extraction_tail_lines = 2000  # provider pins depth
        mock_provider.extraction_retries = 0
        mock_provider.extract_last_message_from_script.return_value = "found"
        mock_provider_manager.get_provider.return_value = mock_provider

        result = get_output("test1234", OutputMode.LAST)

        assert result == "found"
        # Only one history call at the fixed depth, no escalation steps
        assert mock_tmux.get_history.call_count == 1
        mock_tmux.get_history.assert_called_once_with(
            "cao-session", "developer-abcd", tail_lines=2000
        )


class TestDeleteTerminal:
    """Tests for delete_terminal function."""

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_delete_terminal_success(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_provider_manager,
        mock_db_delete,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """Test deleting terminal successfully."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_db_delete.return_value = True

        result = delete_terminal("test1234", end_reason="deleted")

        assert result is True
        mock_tmux.stop_pipe_pane.assert_called_once()
        mock_provider_manager.cleanup_provider.assert_called_once_with("test1234")

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_delete_terminal_pipe_pane_error(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_provider_manager,
        mock_db_delete,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """Test deleting terminal when stop_pipe_pane fails."""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_tmux.stop_pipe_pane.side_effect = Exception("Pipe error")
        mock_db_delete.return_value = True

        # Should not raise, just warn
        result = delete_terminal("test1234", end_reason="deleted")

        assert result is True

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_delete_terminal_retains_metadata_when_grok_cleanup_is_deferred(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_provider_manager,
        mock_db_delete,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """A retryable Grok cleanup must not be reported as a successful delete."""

        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_provider_manager.cleanup_provider.return_value = False

        assert delete_terminal("test1234", end_reason="deleted") is False
        mock_db_delete.assert_not_called()
        mock_provider_manager.cleanup_provider.assert_called_once_with("test1234")

    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_delete_terminal_no_metadata(
        self,
        mock_get_metadata,
        mock_provider_manager,
        mock_db_delete,
        mock_fifo_manager,
        mock_status_monitor,
    ):
        """Test deleting terminal when metadata not found."""
        mock_get_metadata.return_value = None
        mock_db_delete.return_value = True

        result = delete_terminal("test1234", end_reason="deleted")

        assert result is True


class TestDeleteTerminalWorktree:
    """issue #100 Phase 1: delete_terminal recognizes and removes a
    worktree-backed terminal's worktree from its own live pane cwd -- there
    is no separate CAO-side record of which terminals are worktree-backed."""

    @patch("cli_agent_orchestrator.services.terminal_service.worktree_service")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_removes_the_worktree_when_the_live_cwd_matches_the_worktree_shape(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_provider_manager,
        mock_db_delete,
        mock_fifo_manager,
        mock_status_monitor,
        mock_worktree_service,
    ):
        from cli_agent_orchestrator.services.worktree_service import (
            parse_worktree_path as real_parse_worktree_path,
        )

        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
            "caller_id": "caller12",
        }
        mock_tmux.get_pane_working_directory.return_value = "/repo/.cao/worktrees/test1234"
        mock_worktree_service.parse_worktree_path.side_effect = real_parse_worktree_path
        mock_db_delete.return_value = True

        result = delete_terminal("test1234", end_reason="deleted")

        assert result is True
        mock_worktree_service.remove_worktree.assert_called_once_with(
            "/repo", "test1234", "caller12"
        )

    @patch("cli_agent_orchestrator.services.terminal_service.worktree_service")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_does_not_remove_another_terminals_worktree(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_provider_manager,
        mock_db_delete,
        mock_fifo_manager,
        mock_status_monitor,
        mock_worktree_service,
    ):
        """Regression: worktree-backed terminal A (cwd
        .../.cao/worktrees/A) spawns non-worktree terminal B with
        working_directory explicitly set to A's cwd -- a common choice
        (handoff/assign both accept an explicit working_directory, and "here"
        is A's own directory). Deleting B must NOT force-remove A's
        still-running worktree just because B's pane cwd happens to
        path-match it; the parsed terminal_id must match the terminal
        actually being deleted (B), not A."""
        from cli_agent_orchestrator.services.worktree_service import (
            parse_worktree_path as real_parse_worktree_path,
        )

        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-bbbb",
        }
        # B's pane cwd is A's worktree root -- NOT B's own terminal_id.
        mock_tmux.get_pane_working_directory.return_value = "/repo/.cao/worktrees/terminalA"
        mock_worktree_service.parse_worktree_path.side_effect = real_parse_worktree_path
        mock_db_delete.return_value = True

        result = delete_terminal("terminalB", end_reason="deleted")

        assert result is True
        mock_worktree_service.remove_worktree.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.worktree_service")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_does_not_touch_worktree_service_for_an_ordinary_shared_directory(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_provider_manager,
        mock_db_delete,
        mock_fifo_manager,
        mock_status_monitor,
        mock_worktree_service,
    ):
        from cli_agent_orchestrator.services.worktree_service import (
            parse_worktree_path as real_parse_worktree_path,
        )

        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_tmux.get_pane_working_directory.return_value = "/home/user/some/ordinary/project"
        mock_worktree_service.parse_worktree_path.side_effect = real_parse_worktree_path
        mock_db_delete.return_value = True

        result = delete_terminal("test1234", end_reason="deleted")

        assert result is True
        mock_worktree_service.remove_worktree.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.worktree_service")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.db_delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_a_non_string_live_cwd_from_the_backend_does_not_raise(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_provider_manager,
        mock_db_delete,
        mock_fifo_manager,
        mock_status_monitor,
        mock_worktree_service,
    ):
        """Regression: an unconfigured/misbehaving backend call returning
        something other than str | None (e.g. a raw mock/object in a test
        double, or a defensive future change elsewhere) must degrade to
        'not a worktree', not propagate into a real subprocess call two
        steps downstream. This is exactly the shape every OTHER
        TestDeleteTerminal test above relies on implicitly (they never
        configure get_pane_working_directory)."""
        from cli_agent_orchestrator.services.worktree_service import (
            parse_worktree_path as real_parse_worktree_path,
        )

        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        # Deliberately NOT a string -- mock_tmux.get_pane_working_directory()
        # returns a bare MagicMock by default when unconfigured.
        mock_worktree_service.parse_worktree_path.side_effect = real_parse_worktree_path
        mock_db_delete.return_value = True

        result = delete_terminal("test1234", end_reason="deleted")  # must not raise

        assert result is True
        mock_worktree_service.remove_worktree.assert_not_called()


class TestDeferredInitFailureNotification:
    def test_recreate_purge_preserves_deferred_tombstone_and_deletes_only_stale_rows(
        self, monkeypatch
    ):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.setattr(
            terminal_service,
            "list_terminals_by_session",
            MagicMock(
                return_value=[
                    {"id": "failed001"},
                    {"id": "stale001"},
                ]
            ),
        )
        metadata = {
            "failed001": {
                "id": "failed001",
                "deferred_init_external_owner": True,
                "deferred_init_failure": {"message": "trust required"},
            },
            "stale001": {"id": "stale001"},
        }
        monkeypatch.setattr(
            terminal_service,
            "get_terminal_metadata",
            MagicMock(side_effect=lambda terminal_id: metadata[terminal_id]),
        )
        retain = MagicMock(
            side_effect=lambda terminal_id, _metadata=None: terminal_id == "failed001"
        )
        delete_row = MagicMock(return_value=True)
        monkeypatch.setattr(terminal_service, "should_retain_deferred_failure_tombstone", retain)
        monkeypatch.setattr(terminal_service, "delete_terminal_row", delete_row)

        terminal_service._purge_stale_session_rows_for_recreate("cao-reused")

        assert delete_row.call_args_list == [
            call("stale001", metadata["stale001"], registry=None, end_reason="stale_cleanup")
        ]

    """PR #390 must-fixes #1/#3: a deferred-init failure must be OBSERVABLE to
    the supervisor (assign already returned success=True), teardown must pass
    the registry (post_kill_terminal parity), and TerminalInputBlockedError
    must NOT delete the worker.
    """

    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.create_inbox_message")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_notify_enqueues_inbox_to_caller_and_deletes_with_registry(
        self, mock_meta, mock_create_inbox, mock_delete
    ):
        from cli_agent_orchestrator.services.terminal_service import (
            _notify_caller_of_deferred_failure,
        )

        mock_meta.return_value = {"caller_id": "super123"}
        registry = MagicMock()

        _notify_caller_of_deferred_failure(
            "worker99", "init failed: boom", registry, delete_worker=True
        )

        # Caller notified via inbox (sender = the failed worker, receiver = caller)
        mock_create_inbox.assert_called_once()
        _, kwargs = mock_create_inbox.call_args
        assert kwargs["receiver_id"] == "super123"
        assert kwargs["sender_id"] == "worker99"
        assert "init failed: boom" in kwargs["message"]
        # Teardown passes the registry so post_kill_terminal hooks fire.
        mock_delete.assert_called_once_with(
            "worker99", registry=registry, end_reason="launch_failed"
        )

    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.create_inbox_message")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_notify_without_delete_leaves_worker_alive(
        self, mock_meta, mock_create_inbox, mock_delete
    ):
        """delete_worker=False (the WAITING_USER_ANSWER case) must notify but
        NOT tear the worker down."""
        from cli_agent_orchestrator.services.terminal_service import (
            _notify_caller_of_deferred_failure,
        )

        mock_meta.return_value = {"caller_id": "super123"}

        with patch(
            "cli_agent_orchestrator.services.terminal_service._notify_elastic_terminal_ended"
        ) as mock_terminal_ended:
            _notify_caller_of_deferred_failure(
                "worker99", "waiting on prompt", None, delete_worker=False
            )

        mock_create_inbox.assert_called_once()
        mock_delete.assert_not_called()
        mock_terminal_ended.assert_not_called()

    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.create_inbox_message")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_notify_inbox_failure_does_not_block_teardown(
        self, mock_meta, mock_create_inbox, mock_delete
    ):
        """If the inbox enqueue fails, teardown must still happen (independent
        best-effort steps)."""
        from cli_agent_orchestrator.services.terminal_service import (
            _notify_caller_of_deferred_failure,
        )

        mock_meta.return_value = {"caller_id": "super123"}
        mock_create_inbox.side_effect = Exception("db down")

        _notify_caller_of_deferred_failure("worker99", "boom", None, delete_worker=True)

        mock_delete.assert_called_once()

    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service.create_inbox_message")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_notify_no_caller_id_is_log_only(self, mock_meta, mock_create_inbox, mock_delete):
        """No caller_id (e.g. operator-launched) → no inbox attempt, still tears
        down."""
        from cli_agent_orchestrator.services.terminal_service import (
            _notify_caller_of_deferred_failure,
        )

        mock_meta.return_value = {"caller_id": None}

        _notify_caller_of_deferred_failure("worker99", "boom", None, delete_worker=True)

        mock_create_inbox.assert_not_called()
        mock_delete.assert_called_once()

    def test_broker_notification_failure_does_not_block_local_teardown(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.setenv("CAO_ELASTIC_WORKER_ID", "deadbeef")
        monkeypatch.setenv("CAO_ELASTIC_BROKER_URL", "http://broker:9890")
        monkeypatch.setenv("CAO_ELASTIC_RELEASE_TOKEN", "release-token")

        with (
            patch.object(
                terminal_service,
                "get_terminal_metadata",
                return_value={"caller_id": "super123"},
            ),
            patch.object(terminal_service, "create_inbox_message"),
            patch.object(terminal_service, "delete_terminal") as mock_delete,
            patch.object(
                terminal_service.requests,
                "post",
                side_effect=terminal_service.requests.ConnectionError("broker unavailable"),
            ),
        ):
            terminal_service._notify_caller_of_deferred_failure(
                "worker99", "provider startup failed", None, delete_worker=True
            )

        mock_delete.assert_called_once_with("worker99", registry=None, end_reason="launch_failed")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service.delete_terminal")
    @patch("cli_agent_orchestrator.services.terminal_service._notify_elastic_terminal_ended")
    @patch("cli_agent_orchestrator.services.terminal_service.create_inbox_message")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_deferred_session_failure_reports_terminal_ended(
        self,
        mock_meta,
        mock_create_inbox,
        mock_terminal_ended,
        mock_delete,
        monkeypatch,
    ):
        """The POST /sessions deferred-init path must release its elastic lease."""
        from cli_agent_orchestrator.services import terminal_service

        async def inline_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        # Exercise the actual deferred task without leaving pytest's event-loop
        # executor alive after this focused test.
        monkeypatch.setattr(terminal_service.asyncio, "to_thread", inline_to_thread)

        mock_meta.return_value = {"caller_id": "super123"}
        provider_instance = AsyncMock()
        provider_instance.initialize.side_effect = RuntimeError("provider startup failed")

        before_tasks = set(terminal_service._deferred_init_tasks)
        terminal_service._schedule_deferred_init(
            provider_instance,
            "worker99",
            "do the task",
            OrchestrationType.ASSIGN,
            None,
            initial_caller_id="super123",
            delete_on_failure=True,
        )
        (task,) = set(terminal_service._deferred_init_tasks) - before_tasks
        await task

        mock_create_inbox.assert_called_once()
        mock_delete.assert_called_once_with("worker99", registry=None, end_reason="launch_failed")
        mock_terminal_ended.assert_called_once_with("worker99")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._surface_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.terminal_service._confirm_worker_started_or_resubmit")
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    async def test_deferred_kimi_provider_error_notifies_caller_and_tears_down(
        self, mock_monitor, mock_meta, mock_send, mock_confirm, mock_notify
    ):
        """A post-dispatch provider ERROR is not a dropped paste.

        Kimi's strict execution-evidence path may reach ERROR without ever
        showing a processing spinner (for example an invalid model alias on the
        first turn). The retry loop must stop, the assign caller must be told,
        and a stock CAO assign caller must be notified before the ordinary
        failed-worker teardown contract runs.
        """

        from cli_agent_orchestrator.services import terminal_service

        provider_instance = AsyncMock()
        provider_instance.initialize.return_value = True
        provider_instance.shell_baseline = None
        provider_instance.runtime_variant = None
        provider_instance.requires_execution_evidence = True
        mock_meta.return_value = {"caller_id": "super123"}
        mock_confirm.return_value = True
        mock_monitor.get_status.return_value = TerminalStatus.ERROR

        before_tasks = set(terminal_service._deferred_init_tasks)
        terminal_service._schedule_deferred_init(
            provider_instance,
            "worker99",
            "do the task",
            OrchestrationType.ASSIGN,
            None,
            initial_caller_id="super123",
            delete_on_failure=True,
        )
        (task,) = set(terminal_service._deferred_init_tasks) - before_tasks
        await task

        mock_send.assert_called_once()
        mock_notify.assert_awaited_once()
        assert mock_notify.call_args.kwargs["kind"] == "provider_error_after_delivery"
        assert mock_notify.call_args.kwargs["delete_on_failure"] is True
        assert "entered ERROR" in mock_notify.call_args.kwargs["message"]

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._surface_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.terminal_service._confirm_worker_started_or_resubmit")
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    async def test_deferred_kimi_provider_error_without_caller_stays_inspectable(
        self, mock_monitor, mock_meta, mock_send, mock_confirm, mock_surface, monkeypatch
    ):
        """Bridge/operator sessions have no CAO caller to receive a failure inbox.

        Keep the ERROR terminal alive so their external observer sees the
        provider failure instead of only a post-teardown 404. This exception is
        disabled on elastic workers, where teardown is required to release the
        lease.
        """

        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.delenv("CAO_ELASTIC_WORKER_ID", raising=False)
        provider_instance = AsyncMock()
        provider_instance.initialize.return_value = True
        provider_instance.shell_baseline = None
        provider_instance.runtime_variant = None
        provider_instance.requires_execution_evidence = True
        mock_meta.return_value = {"caller_id": None}
        mock_confirm.return_value = True
        mock_monitor.get_status.return_value = TerminalStatus.ERROR

        before_tasks = set(terminal_service._deferred_init_tasks)
        terminal_service._schedule_deferred_init(
            provider_instance,
            "worker99",
            "do the task",
            OrchestrationType.ASSIGN,
            None,
            initial_caller_id=None,
            delete_on_failure=False,
        )
        (task,) = set(terminal_service._deferred_init_tasks) - before_tasks
        assert terminal_service._is_deferred_init_external_owner_active("worker99")
        await task

        mock_send.assert_called_once()
        mock_surface.assert_awaited_once()
        assert not terminal_service._is_deferred_init_external_owner_active("worker99")
        assert mock_surface.call_args.kwargs["kind"] == "provider_error_after_delivery"
        assert mock_surface.call_args.kwargs["delete_on_failure"] is False

    @pytest.mark.asyncio
    async def test_deferred_failure_surface_retains_external_observer_terminal(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        persist = MagicMock(return_value={"message": "workspace trust required"})
        notify = MagicMock()
        monkeypatch.setattr(terminal_service, "_persist_deferred_init_failure", persist)
        monkeypatch.setattr(
            terminal_service, "_deferred_failure_delete_worker", MagicMock(return_value=False)
        )
        monkeypatch.setattr(terminal_service, "_notify_caller_of_deferred_failure", notify)

        deleted = await terminal_service._surface_deferred_init_failure(
            "worker99",
            kind="provider_init_error",
            message="workspace trust required",
            exception_type="ProviderError",
            registry=None,
        )

        assert deleted is False
        persist.assert_called_once()
        assert notify.call_args.args[3] is False
        assert "retained for its external lifecycle owner" in notify.call_args.args[1]

    def test_deferred_failure_delete_policy_local_cross_node_elastic_vs_external(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.delenv("CAO_ELASTIC_WORKER_ID", raising=False)
        monkeypatch.setattr(
            terminal_service,
            "get_terminal_metadata",
            MagicMock(return_value={"caller_id": None, "tmux_session": "session"}),
        )
        monkeypatch.setattr(terminal_service, "get_session_env", MagicMock(return_value={}))
        assert terminal_service._deferred_failure_delete_worker("worker99") is False

        terminal_service.get_terminal_metadata.return_value = {
            "caller_id": "super123",
            "tmux_session": "session",
        }
        assert terminal_service._deferred_failure_delete_worker("worker99") is True

        terminal_service.get_terminal_metadata.return_value = {
            "caller_id": None,
            "tmux_session": "session",
        }
        terminal_service.get_session_env.return_value = {
            terminal_service.CALLBACK_URL_ENV: "http://remote",
            terminal_service.CALLBACK_TERMINAL_ID_ENV: "super456",
        }
        assert terminal_service._deferred_failure_delete_worker("worker99") is True

        terminal_service.get_session_env.return_value = {}
        monkeypatch.setenv("CAO_ELASTIC_WORKER_ID", "elastic1")
        assert terminal_service._deferred_failure_delete_worker("worker99") is True

    def test_creation_time_deferred_failure_ownership_is_db_independent(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.delenv("CAO_ELASTIC_WORKER_ID", raising=False)
        assert terminal_service._deferred_failure_delete_from_creation(None, None) is False
        assert terminal_service._deferred_failure_delete_from_creation("super123", None) is True
        assert (
            terminal_service._deferred_failure_delete_from_creation(
                None,
                {
                    terminal_service.CALLBACK_URL_ENV: "http://remote",
                    terminal_service.CALLBACK_TERMINAL_ID_ENV: "super456",
                },
            )
            is True
        )
        monkeypatch.setenv("CAO_ELASTIC_WORKER_ID", "elastic1")
        assert terminal_service._deferred_failure_delete_from_creation(None, None) is True

    @pytest.mark.asyncio
    async def test_frozen_ownership_survives_database_read_failure(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        persist = MagicMock(side_effect=RuntimeError("database is locked"))
        notify = MagicMock()
        # If the fallback resolver were consulted this test would fail. The
        # creation-time ownership bit must be sufficient by itself.
        resolver = MagicMock(side_effect=RuntimeError("metadata read also failed"))
        monkeypatch.setattr(terminal_service, "_persist_deferred_init_failure", persist)
        monkeypatch.setattr(terminal_service, "_deferred_failure_delete_worker", resolver)
        monkeypatch.setattr(terminal_service, "_notify_caller_of_deferred_failure", notify)

        deleted = await terminal_service._surface_deferred_init_failure(
            "worker99",
            kind="provider_init_error",
            message="init failed",
            exception_type="ProviderError",
            registry=None,
            delete_on_failure=True,
        )

        assert deleted is True
        assert persist.call_count == terminal_service._DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS
        resolver.assert_not_called()
        assert notify.call_args.args[3] is True

    def test_persist_deferred_failure_uses_server_owned_state(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        update = MagicMock(return_value=True)
        monkeypatch.setattr(terminal_service, "update_terminal_deferred_init_failure", update)

        failure = terminal_service._persist_deferred_init_failure(
            "worker99",
            kind="provider_init_error",
            message="workspace trust required\x00",
            exception_type="ProviderError",
            untrusted_runtime=False,
        )

        assert failure == {
            "phase": "deferred_init",
            "kind": "provider_init_error",
            "message": "workspace trust required",
            "exception_type": "ProviderError",
            "untrusted_runtime": False,
        }
        assert update.call_args.args == ("worker99", failure)

    @pytest.mark.asyncio
    async def test_persistence_error_does_not_block_notification_or_teardown(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        persist = MagicMock(side_effect=RuntimeError("database is locked"))
        notify = MagicMock()
        monkeypatch.setattr(terminal_service, "_persist_deferred_init_failure", persist)
        monkeypatch.setattr(
            terminal_service, "_deferred_failure_delete_worker", MagicMock(return_value=True)
        )
        monkeypatch.setattr(terminal_service, "_notify_caller_of_deferred_failure", notify)

        deleted = await terminal_service._surface_deferred_init_failure(
            "worker99",
            kind="provider_init_error",
            message="init failed",
            exception_type="ProviderError",
            registry=None,
        )

        assert deleted is True
        assert persist.call_count == terminal_service._DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS
        assert notify.call_args.args[3] is True
        assert "will be torn down" in notify.call_args.args[1]

    @pytest.mark.asyncio
    async def test_external_failure_persistence_outage_uses_sidecar_and_get_recovers_error(
        self, monkeypatch, tmp_path
    ):
        from cli_agent_orchestrator.services import terminal_service

        failure_message = "Kimi Code workspace trust is required for /tmp/untrusted"
        persist = MagicMock(side_effect=RuntimeError("database is locked"))
        notify = MagicMock()
        monitor = MagicMock()
        monkeypatch.setattr(terminal_service, "TERMINAL_LOG_DIR", tmp_path)
        monkeypatch.setattr(terminal_service, "_persist_deferred_init_failure", persist)
        monkeypatch.setattr(terminal_service, "_notify_caller_of_deferred_failure", notify)
        monkeypatch.setattr(terminal_service, "status_monitor", monitor)
        metadata_read = MagicMock(side_effect=RuntimeError("database is locked"))
        monkeypatch.setattr(terminal_service, "get_terminal_metadata", metadata_read)

        deleted = await terminal_service._surface_deferred_init_failure(
            "worker99",
            kind="provider_init_error",
            message=failure_message,
            exception_type="ProviderError",
            registry=None,
            delete_on_failure=False,
        )

        assert deleted is False
        assert persist.call_count == terminal_service._DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS
        fallback = terminal_service._deferred_failure_fallback_path("worker99")
        assert fallback.is_file()

        metadata_read.side_effect = None
        metadata_read.return_value = {
            "id": "worker99",
            "tmux_window": "w",
            "provider": "kimi_cli",
            "tmux_session": "s",
            "agent_profile": "developer",
            "caller_id": None,
            "allowed_tools": None,
            "engine": None,
            "group": None,
            "metadata": {"origin": "cao-devspace-bridge"},
            "deferred_init_failure": None,
            "last_active": None,
        }

        terminal = terminal_service.get_terminal("worker99")
        assert terminal["status"] == "error"
        assert terminal["deferred_init_failure"]["message"] == failure_message
        monitor.get_status.assert_not_called()

    @pytest.mark.asyncio
    async def test_successful_deferred_init_clears_external_owner(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        update = MagicMock(return_value=True)
        monkeypatch.setattr(
            terminal_service, "update_terminal_deferred_init_external_owner", update
        )

        await terminal_service._clear_deferred_init_external_owner("worker99")

        update.assert_called_once_with("worker99", False)

    @pytest.mark.asyncio
    async def test_restart_pending_external_owner_becomes_interrupted_init_failure(
        self, monkeypatch
    ):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.setattr(
            terminal_service,
            "list_pending_deferred_init_external_owner_terminal_ids",
            MagicMock(return_value=["worker99"]),
        )
        monkeypatch.setattr(
            terminal_service,
            "get_terminal_metadata",
            MagicMock(
                return_value={
                    "id": "worker99",
                    "deferred_init_external_owner": True,
                    "deferred_init_failure": None,
                }
            ),
        )
        monkeypatch.setattr(
            terminal_service, "_has_deferred_init_complete_fallback", MagicMock(return_value=False)
        )
        surface = AsyncMock(return_value=False)
        monkeypatch.setattr(terminal_service, "_surface_deferred_init_failure", surface)

        await terminal_service.recover_interrupted_deferred_init_external_owners()

        surface.assert_awaited_once()
        assert surface.call_args.kwargs["kind"] == "interrupted_init"
        assert surface.call_args.kwargs["exception_type"] == "ServerRestart"
        assert surface.call_args.kwargs["delete_on_failure"] is False

    @pytest.mark.asyncio
    async def test_restart_recovery_reports_incomplete_scan_for_retry(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        pending = MagicMock(side_effect=RuntimeError("database is locked"))
        monkeypatch.setattr(
            terminal_service,
            "list_pending_deferred_init_external_owner_terminal_ids",
            pending,
        )

        complete = await terminal_service.recover_interrupted_deferred_init_external_owners()

        assert complete is False

    @pytest.mark.asyncio
    async def test_restart_recovery_skips_current_process_deferred_init(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.setattr(
            terminal_service,
            "list_pending_deferred_init_external_owner_terminal_ids",
            MagicMock(return_value=["worker99"]),
        )
        metadata = MagicMock(
            return_value={
                "id": "worker99",
                "deferred_init_external_owner": True,
                "deferred_init_failure": None,
            }
        )
        monkeypatch.setattr(terminal_service, "get_terminal_metadata", metadata)
        surface = AsyncMock()
        monkeypatch.setattr(terminal_service, "_surface_deferred_init_failure", surface)

        terminal_service._mark_deferred_init_external_owner_active("worker99")
        try:
            complete = await terminal_service.recover_interrupted_deferred_init_external_owners()
        finally:
            terminal_service._clear_deferred_init_external_owner_active("worker99")

        assert complete is True
        metadata.assert_not_called()
        surface.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_restart_recovery_retry_loop_retries_until_scan_succeeds(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        recover = AsyncMock(side_effect=[False, False, True])
        sleep = AsyncMock()
        monkeypatch.setattr(
            terminal_service,
            "recover_interrupted_deferred_init_external_owners",
            recover,
        )
        monkeypatch.setattr(terminal_service.asyncio, "sleep", sleep)

        await terminal_service.retry_interrupted_deferred_init_external_owners(
            initial_delay=0.01,
            max_delay=0.02,
        )

        assert recover.await_count == 3
        assert sleep.await_count == 3

    @pytest.mark.asyncio
    async def test_successful_init_missing_row_does_not_create_completion_sidecar(
        self, monkeypatch
    ):
        from cli_agent_orchestrator.services import terminal_service

        update = MagicMock(return_value=False)
        write = MagicMock(return_value=True)
        monkeypatch.setattr(
            terminal_service, "update_terminal_deferred_init_external_owner", update
        )
        monkeypatch.setattr(terminal_service, "_write_deferred_init_complete_fallback", write)

        await terminal_service._clear_deferred_init_external_owner("already-deleted")

        update.assert_called_once_with("already-deleted", False)
        write.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_row_failure_does_not_publish_orphan_sidecar(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        persist = MagicMock(return_value=None)
        fallback = MagicMock(return_value=True)
        notify = MagicMock()
        monkeypatch.setattr(terminal_service, "_persist_deferred_init_failure", persist)
        monkeypatch.setattr(terminal_service, "_write_deferred_failure_fallback", fallback)
        monkeypatch.setattr(terminal_service, "_notify_caller_of_deferred_failure", notify)

        await terminal_service._surface_deferred_init_failure(
            "already-deleted",
            kind="provider_init_error",
            message="gone",
            registry=None,
            delete_on_failure=False,
        )

        persist.assert_called_once()
        fallback.assert_not_called()

    def test_sidecar_writers_fsync_parent_directory(self, monkeypatch, tmp_path):
        from cli_agent_orchestrator.services import terminal_service

        fsync_parent = MagicMock()
        monkeypatch.setattr(terminal_service, "TERMINAL_LOG_DIR", tmp_path)
        monkeypatch.setattr(terminal_service, "_fsync_parent_directory", fsync_parent)

        assert terminal_service._write_deferred_failure_fallback(
            "worker99", {"message": "trust required"}
        )
        assert terminal_service._write_deferred_init_complete_fallback("worker99")

        assert fsync_parent.call_count == 2

    @pytest.mark.asyncio
    async def test_successful_init_clear_outage_uses_complete_sidecar_and_repairs_owner(
        self, monkeypatch, tmp_path
    ):
        from cli_agent_orchestrator.services import terminal_service

        failing_update = MagicMock(side_effect=RuntimeError("database is locked"))
        monkeypatch.setattr(terminal_service, "TERMINAL_LOG_DIR", tmp_path)
        monkeypatch.setattr(
            terminal_service, "update_terminal_deferred_init_external_owner", failing_update
        )
        monkeypatch.setattr(
            terminal_service,
            "get_terminal_metadata",
            MagicMock(side_effect=RuntimeError("database is locked")),
        )

        await terminal_service._clear_deferred_init_external_owner("worker99")

        complete = terminal_service._deferred_init_complete_fallback_path("worker99")
        assert complete.is_file()

        repair = MagicMock(return_value=True)
        monkeypatch.setattr(
            terminal_service, "update_terminal_deferred_init_external_owner", repair
        )
        retained = terminal_service.should_retain_deferred_failure_tombstone(
            "worker99",
            {
                "deferred_init_external_owner": True,
                "deferred_init_failure": None,
            },
        )

        assert retained is False
        repair.assert_called_once_with("worker99", False)
        assert not complete.exists()

    def test_complete_sidecar_never_masks_real_deferred_failure(self, monkeypatch, tmp_path):
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.setattr(terminal_service, "TERMINAL_LOG_DIR", tmp_path)
        terminal_service._write_deferred_init_complete_fallback("worker99")
        monkeypatch.setattr(
            terminal_service,
            "_read_deferred_failure_fallback",
            MagicMock(return_value={"message": "workspace trust required"}),
        )
        repair = MagicMock(return_value=True)
        monkeypatch.setattr(
            terminal_service, "update_terminal_deferred_init_external_owner", repair
        )

        assert (
            terminal_service.should_retain_deferred_failure_tombstone(
                "worker99",
                {
                    "deferred_init_external_owner": True,
                    "deferred_init_failure": None,
                },
            )
            is True
        )
        repair.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("db_recovers", [True, False])
    async def test_public_error_honors_success_sidecar_after_ownership_clear_outage(
        self, monkeypatch, tmp_path, db_recovers
    ):
        from cli_agent_orchestrator.clients import database
        from cli_agent_orchestrator.services import terminal_service

        database.create_terminal(
            "worker99", "cao-success", "w", "kimi_cli", deferred_init_external_owner=True
        )
        monkeypatch.setattr(terminal_service, "TERMINAL_LOG_DIR", tmp_path)
        failed_write = MagicMock(side_effect=RuntimeError("database is locked"))
        monkeypatch.setattr(
            terminal_service, "update_terminal_deferred_init_external_owner", failed_write
        )
        await terminal_service._clear_deferred_init_external_owner("worker99")
        complete = terminal_service._deferred_init_complete_fallback_path("worker99")
        assert complete.is_file()
        assert database.get_terminal_metadata("worker99")["deferred_init_external_owner"]

        if db_recovers:
            monkeypatch.setattr(
                terminal_service,
                "update_terminal_deferred_init_external_owner",
                database.update_terminal_deferred_init_external_owner,
            )
        from cli_agent_orchestrator.services.status_monitor import StatusObservation

        monkeypatch.setattr(
            terminal_service.status_monitor, "get_status", lambda tid: TerminalStatus.ERROR
        )
        monkeypatch.setattr(
            terminal_service.status_monitor,
            "status_observation",
            lambda tid: StatusObservation(TerminalStatus.ERROR, 1),
        )

        for _ in range(2):
            terminal = terminal_service.get_terminal("worker99")
            assert terminal["status"] == TerminalStatus.ERROR.value
            assert terminal["deferred_init_failure"] is None
        assert complete.exists() is not db_recovers
        assert (
            database.get_terminal_metadata("worker99")["deferred_init_external_owner"]
            is not db_recovers
        )

    def test_get_terminal_deferred_failure_is_durable_error_without_status_monitor(
        self, monkeypatch
    ):
        from cli_agent_orchestrator.services import terminal_service

        failure = {
            "phase": "deferred_init",
            "kind": "provider_init_error",
            "message": "workspace trust required",
            "exception_type": "ProviderError",
        }
        monitor = MagicMock()
        monkeypatch.setattr(terminal_service, "status_monitor", monitor)
        monkeypatch.setattr(
            terminal_service,
            "get_terminal_metadata",
            MagicMock(
                return_value={
                    "id": "worker99",
                    "tmux_window": "w",
                    "provider": "kimi_cli",
                    "tmux_session": "s",
                    "agent_profile": "developer",
                    "caller_id": None,
                    "allowed_tools": None,
                    "engine": None,
                    "group": None,
                    "metadata": {"origin": "cao-devspace-bridge"},
                    "deferred_init_failure": failure,
                    "last_active": None,
                }
            ),
        )

        terminal = terminal_service.get_terminal("worker99")

        assert terminal["status"] == "error"
        assert terminal["deferred_init_failure"] == failure
        assert terminal["metadata"]["origin"] == "cao-devspace-bridge"
        monitor.get_status.assert_not_called()

    def test_get_terminal_defers_external_error_until_failure_is_durable(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service
        from cli_agent_orchestrator.services.status_monitor import StatusObservation

        metadata = {
            "id": "worker99",
            "tmux_window": "w",
            "provider": "kimi_cli",
            "tmux_session": "s",
            "agent_profile": "developer",
            "caller_id": None,
            "allowed_tools": None,
            "engine": None,
            "group": None,
            "metadata": {"origin": "cao-devspace-bridge"},
            "deferred_init_external_owner": True,
            "deferred_init_failure": None,
            "last_active": None,
        }
        monitor = MagicMock()
        monitor.get_status.return_value = TerminalStatus.ERROR
        monitor.status_observation.return_value = StatusObservation(TerminalStatus.ERROR, 1)
        monkeypatch.setattr(terminal_service, "status_monitor", monitor)
        monkeypatch.setattr(
            terminal_service, "get_terminal_metadata", MagicMock(return_value=metadata)
        )

        before_persist = terminal_service.get_terminal("worker99")
        assert before_persist["status"] == TerminalStatus.UNKNOWN.value
        assert before_persist["deferred_init_failure"] is None

        metadata["deferred_init_failure"] = {
            "phase": "deferred_init",
            "kind": "provider_error_after_delivery",
            "message": 'Error: Failed to start a session: Model "bad-model" is not configured.',
        }
        after_persist = terminal_service.get_terminal("worker99")
        assert after_persist["status"] == TerminalStatus.ERROR.value
        assert "bad-model" in after_persist["deferred_init_failure"]["message"]

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._surface_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.terminal_service._confirm_worker_started_or_resubmit")
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    async def test_deferred_kimi_provider_error_persists_exact_provider_detail(
        self, mock_monitor, mock_meta, mock_send, mock_confirm, mock_surface, monkeypatch
    ):
        from cli_agent_orchestrator.providers.kimi_cli import KimiCliProvider
        from cli_agent_orchestrator.services import terminal_service

        provider_instance = KimiCliProvider("worker99", "s", "w")
        provider_instance.initialize = AsyncMock(return_value=True)
        mock_meta.return_value = {"caller_id": None}
        mock_confirm.return_value = True
        mock_monitor.get_status.return_value = TerminalStatus.ERROR
        mock_monitor.get_buffer.return_value = '   Error: Failed to start a session: Model "bad-model" is not configured in config.toml.\n'

        async def inline_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        monkeypatch.setattr(terminal_service.asyncio, "to_thread", inline_to_thread)

        before_tasks = set(terminal_service._deferred_init_tasks)
        terminal_service._schedule_deferred_init(
            provider_instance,
            "worker99",
            "do the task",
            OrchestrationType.ASSIGN,
            None,
            initial_caller_id=None,
            delete_on_failure=False,
        )
        (task,) = set(terminal_service._deferred_init_tasks) - before_tasks
        await task

        mock_send.assert_called_once()
        mock_surface.assert_awaited_once()
        assert mock_surface.call_args.kwargs["kind"] == "provider_error_after_delivery"
        assert mock_surface.call_args.kwargs["message"] == (
            'Error: Failed to start a session: Model "bad-model" is not configured in config.toml.'
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service._confirm_worker_started_or_resubmit")
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_session_env")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    async def test_deferred_kimi_cross_node_error_preserves_remote_failure_contract(
        self,
        mock_monitor,
        mock_meta,
        mock_session_env,
        mock_send,
        mock_confirm,
        mock_notify,
        monkeypatch,
    ):
        """A remote target has no local caller row but does have callback ownership."""

        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.delenv("CAO_ELASTIC_WORKER_ID", raising=False)
        provider_instance = AsyncMock()
        provider_instance.initialize.return_value = True
        provider_instance.shell_baseline = None
        provider_instance.runtime_variant = None
        provider_instance.requires_execution_evidence = True
        mock_meta.return_value = {"caller_id": None, "tmux_session": "cao-remote"}
        mock_session_env.return_value = {
            terminal_service.CALLBACK_URL_ENV: "http://supervisor:9889",
            terminal_service.CALLBACK_TERMINAL_ID_ENV: "sup-remote",
        }
        mock_confirm.return_value = True
        mock_monitor.get_status.return_value = TerminalStatus.ERROR

        before_tasks = set(terminal_service._deferred_init_tasks)
        terminal_service._schedule_deferred_init(
            provider_instance,
            "worker99",
            "do the task",
            OrchestrationType.ASSIGN,
            None,
        )
        (task,) = set(terminal_service._deferred_init_tasks) - before_tasks
        await task

        mock_send.assert_called_once()
        mock_notify.assert_called_once()
        assert mock_notify.call_args.args[3] is True


class TestDeferredInitWaitingUserAnswerSurvival:
    """PR #539 review (gutosantos82), BLOCKING test gap: "no test stubs
    initialize() to raise it and asserts _schedule_deferred_init leaves the
    worker alive (delete_worker=False)".

    Two scenarios, both ending up in _schedule_deferred_init's own
    ``except TerminalInputBlockedError`` handling — the worker must be left
    ALIVE (delete_worker=False), never torn down, when it lands on a
    recognized interactive prompt instead of genuinely failing.
    """

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_initialize_raising_it_directly_leaves_worker_alive(self, mock_meta, mock_notify):
        """Baseline: initialize() itself raising TerminalInputBlockedError (the
        outer init-timeout fallback in providers/claude_code.py's initialize())
        must not tear the worker down — it is alive and answerable via
        answer_user_prompt."""
        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
        )

        mock_meta.return_value = {"caller_id": "super123"}
        provider_instance = AsyncMock()
        provider_instance.initialize.side_effect = TerminalInputBlockedError(
            "Claude Code initialization timed out after 30s"
        )

        before_tasks = set(_deferred_init_tasks)
        _schedule_deferred_init(
            provider_instance, "worker99", "do the task", OrchestrationType.ASSIGN, None
        )
        (task,) = set(_deferred_init_tasks) - before_tasks
        await task

        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["delete_worker"] is False

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_waiting_user_answer_on_send_input_leaves_worker_alive_undelivered(
        self, mock_tmux, mock_pm, mock_status_monitor, mock_meta, mock_notify
    ):
        """The actual regression PR #539 (round 2) fixes: initialize() SUCCEEDS
        (startup landed on a recognized WAITING_USER_ANSWER choice-prompt, no
        exception), so _schedule_deferred_init proceeds to
        send_input(initial_message) exactly like it would for any other
        successful init. With ClaudeCodeProvider.
        blocks_orchestrated_input_while_waiting_user_answer now True (the
        blocking fix), send_input's own guard raises TerminalInputBlockedError
        instead of pasting the assigned task into the live Ink Select widget and
        auto-confirming whichever option is highlighted -- the exact failure
        mode both reviewers flagged. The worker must be left alive
        (delete_worker=False) with the task undelivered, and nothing must ever
        be pasted into the terminal.

        Without the blocks_orchestrated_input_while_waiting_user_answer
        override (i.e. against the un-patched provider default of False), this
        test fails: send_input's guard never fires, so no
        TerminalInputBlockedError is raised, send_keys IS called (the task gets
        pasted/auto-confirmed), and _notify_caller_of_deferred_failure is never
        invoked at all -- proving this test is a genuine regression check for
        the fix, not just a restatement of already-existing behavior.
        """
        from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
        )

        mock_meta.return_value = {
            "caller_id": "super123",
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
        # The real provider (not a generic mock) so its actual
        # blocks_orchestrated_input_while_waiting_user_answer property value is
        # what's exercised -- this is the thing under test.
        real_provider = ClaudeCodeProvider("worker99", "cao-session", "developer-abcd")
        mock_pm.get_provider.return_value = real_provider

        provider_instance = AsyncMock()
        provider_instance.initialize.return_value = True  # succeeded: WAITING_USER_ANSWER reached
        provider_instance.shell_baseline = None

        before_tasks = set(_deferred_init_tasks)
        _schedule_deferred_init(
            provider_instance, "worker99", "do the task", OrchestrationType.ASSIGN, None
        )
        (task,) = set(_deferred_init_tasks) - before_tasks
        await task

        # Nothing was ever pasted into the live terminal.
        mock_tmux.send_keys.assert_not_called()
        # The worker is left ALIVE -- never torn down -- with the failure
        # surfaced to the caller.
        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["delete_worker"] is False

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_no_orchestration_type_still_blocked_post_sessions_bypass(
        self, mock_tmux, mock_pm, mock_status_monitor, mock_meta, mock_notify
    ):
        """Round-3 review fix (call-me-ram): a raw POST /sessions caller supplying
        initial_message with NO initial_message_orchestration_type reaches
        _schedule_deferred_init with orchestration_type=None -- session_service.create_session
        never requires one. Before this fix, send_input's WAITING_USER_ANSWER guard only fires
        for OrchestrationType.ASSIGN/HANDOFF, so a None type sailed straight past it: the initial
        task text would be pasted into a live choice widget same as the round-2 bug, just via a
        different (unauthenticated-orchestration) entry point.

        _schedule_deferred_init now defaults an unstated orchestration_type to ASSIGN for guard
        purposes -- correct because every call reaching this function is by construction an
        unattended initial-task delivery, never an interactive human answer (those go through
        answer_user_prompt's own separate /terminals/{id}/input path, which never routes through
        this function at all, so this default cannot affect it).

        Without the fix (orchestration_type=None passed through unchanged to send_input): the
        guard's `orchestration_value in {ASSIGN, HANDOFF}` check is False for an empty type,
        send_keys IS called, and _notify_caller_of_deferred_failure is never invoked -- same
        failure shape as the round-2 bug this test's sibling proves.
        """
        from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
        )

        mock_meta.return_value = {
            "caller_id": None,  # POST /sessions has no supervisor caller
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
        real_provider = ClaudeCodeProvider("worker99", "cao-session", "developer-abcd")
        mock_pm.get_provider.return_value = real_provider

        provider_instance = AsyncMock()
        provider_instance.initialize.return_value = True
        provider_instance.shell_baseline = None

        before_tasks = set(_deferred_init_tasks)
        # orchestration_type=None -- exactly what session_service.create_session passes when
        # the caller doesn't set initial_message_orchestration_type.
        _schedule_deferred_init(provider_instance, "worker99", "do the task", None, None)
        (task,) = set(_deferred_init_tasks) - before_tasks
        await task

        mock_tmux.send_keys.assert_not_called()
        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["delete_worker"] is False


class TestDeferredDeliveryNotCompletableBeforeDispatch:
    """PR #566 review (haofeif), BLOCKING P1: the synchronous headless
    ``cao launch`` path must not be able to return before the initial message
    has actually been dispatched.

    ``launch``'s ``poll_until_done`` starts the moment the deferred
    ``POST /sessions`` returns, so its ``observed_working`` evidence is not
    causally downstream of the send. Provider startup on its own reports
    WAITING_USER_ANSWER (kiro-cli's consent dialog is the common case), which
    flips ``observed_working=True``; once ``initialize()`` finishes the pane
    reads IDLE while ``_schedule_deferred_init`` still has to resolve
    shell_baseline and metadata and then run ``inject_memory_context`` inside
    ``send_input`` (a curated-memory lookup widens that to seconds). Three IDLE
    samples inside that window and the CLI returns, reads empty output, and
    exits 0 with the task never delivered.

    The invariant under test is the ordering one, not a wall-clock one: while an
    initial delivery is still pending, the terminal must not report a
    *completable* status, so no number of samples taken before dispatch can
    satisfy the idle gate.
    """

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service.update_terminal_shell_command")
    @patch(
        "cli_agent_orchestrator.services.terminal_service._confirm_worker_started_or_resubmit",
        new_callable=AsyncMock,
    )
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_poll_until_done_cannot_return_before_initial_send_is_issued(
        self,
        mock_meta,
        mock_status_monitor,
        mock_send_input,
        mock_confirm_started,
        mock_update_shell,
        mock_notify,
    ):
        """The reviewer's reproduction, driven through the real reporting path.

        Real ``_schedule_deferred_init``, real ``terminal_service.get_terminal``
        (the status every client polls), and the real ``poll_until_done`` the CLI
        calls, run concurrently against one valid startup sequence:
        WAITING_USER_ANSWER while initializing, then IDLE, then PROCESSING once
        the message is dispatched.

        Against the unfixed head this fails: ``poll_until_done`` returns while
        ``dispatched`` is still False. The polling interval is compressed only to
        keep the test fast — what makes the bug reproduce is that the
        pre-dispatch IDLE window outlasts ``idle_stable_polls`` samples, which is
        exactly the real-world condition.
        """
        import asyncio
        import threading
        import time as _time

        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
            get_terminal,
        )
        from cli_agent_orchestrator.utils.terminal import poll_until_done

        TERMINAL_ID = "abcd1234"
        INIT_SECONDS = 0.10
        PRE_DISPATCH_SECONDS = 0.60
        POST_DISPATCH_WORK_SECONDS = 0.10
        POLL_INTERVAL = 0.02

        mock_meta.return_value = {
            "id": TERMINAL_ID,
            "tmux_window": "developer-abcd",
            "tmux_session": "cao-session",
            "provider": "kiro_cli",
            "agent_profile": "developer",
            "caller_id": None,
            "allowed_tools": None,
            "engine": None,
            "group": None,
            "metadata": None,
            "last_active": datetime.now(),
        }

        init_done = threading.Event()
        dispatched = threading.Event()
        dispatched_at = {}

        def fake_get_status(terminal_id):
            # One valid startup sequence, then one ordinary turn:
            #   WAITING_USER_ANSWER (consent dialog, real startup activity but
            #   NOT evidence the assigned task was picked up)
            #     -> IDLE (init finished; nothing dispatched yet)
            #       -> PROCESSING (the agent is working on the delivered task)
            #         -> IDLE (turn finished, the only legitimate exit)
            if dispatched.is_set():
                if _time.monotonic() - dispatched_at["t"] < POST_DISPATCH_WORK_SECONDS:
                    return TerminalStatus.PROCESSING
                return TerminalStatus.IDLE
            if init_done.is_set():
                return TerminalStatus.IDLE
            return TerminalStatus.WAITING_USER_ANSWER

        mock_status_monitor.get_status.side_effect = fake_get_status

        def fake_observation(terminal_id):
            from cli_agent_orchestrator.services.status_monitor import StatusObservation

            return StatusObservation(fake_get_status(terminal_id), 1)

        mock_status_monitor.status_observation.side_effect = fake_observation

        def fake_send_input(terminal_id, message, **kwargs):
            # Stands in for dispatch_input's pre-dispatch work — most of it
            # inject_memory_context — before any keystroke reaches the pane.
            _time.sleep(PRE_DISPATCH_SECONDS)
            dispatched_at["t"] = _time.monotonic()
            dispatched.set()
            return 0  # the dispatch boundary dispatch_input returns

        mock_send_input.side_effect = fake_send_input
        mock_confirm_started.return_value = True

        async def fake_initialize():
            await asyncio.sleep(INIT_SECONDS)
            init_done.set()
            return True

        provider_instance = AsyncMock()
        provider_instance.initialize.side_effect = fake_initialize
        provider_instance.shell_baseline = None

        # Route the CLI's status poll through the real server-side reporting
        # path instead of a scripted list, so this test pins the behaviour of
        # get_terminal rather than a restatement of the fixture.
        def fake_requests_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"status": get_terminal(TERMINAL_ID)["status"]}
            return resp

        before_tasks = set(_deferred_init_tasks)
        _schedule_deferred_init(
            provider_instance, TERMINAL_ID, "do the task", OrchestrationType.ASSIGN, None
        )
        (task,) = set(_deferred_init_tasks) - before_tasks

        dispatched_when_poll_returned = {}

        def run_poll():
            with patch("cli_agent_orchestrator.utils.terminal.api_http.get", fake_requests_get):
                poll_until_done(
                    TERMINAL_ID,
                    timeout=30.0,
                    polling_interval=POLL_INTERVAL,
                )
            dispatched_when_poll_returned["value"] = dispatched.is_set()

        await asyncio.gather(task, asyncio.to_thread(run_poll))

        mock_notify.assert_not_called()
        assert dispatched.is_set(), "fixture bug: the initial send never ran"
        assert dispatched_when_poll_returned["value"] is True, (
            "poll_until_done returned before the initial message was dispatched — "
            "the synchronous `cao launch` would print empty output and exit 0 "
            "with the task never delivered"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service.update_terminal_shell_command")
    @patch("cli_agent_orchestrator.services.terminal_service.redeliver_dropped_message")
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_poll_cannot_complete_on_the_stale_post_dispatch_idle(
        self, mock_meta, mock_send_input, mock_redeliver, mock_update_shell, mock_notify
    ):
        """Round-4 review (haofeif), P1: issuing the send is not evidence of it.

        An earlier revision released the mask when ``send_input()`` returned, on
        the reasoning that a keystroke had been dispatched so a poller's evidence
        was now causal. It isn't. ``send_input`` only calls
        ``notify_input_sent()``, which arms the next transition without touching
        the cached status, and no provider enables
        ``assume_processing_on_dispatch`` — so the reading right after dispatch is
        still the pre-send IDLE, for as long as it takes the agent's first output
        chunk to be detected (~1.4s measured against the real scheduler).

        This runs the REAL ``_confirm_worker_started_or_resubmit`` against a status
        fixture with that post-dispatch IDLE lag, and fails on the head that
        released at the dispatch boundary: ``poll_until_done`` returned 0.93s
        before the first PROCESSING signal ever appeared.
        """
        import asyncio
        import threading
        import time as _time

        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
            get_terminal,
        )
        from cli_agent_orchestrator.utils.terminal import poll_until_done

        TERMINAL_ID = "abcd1234"
        INIT_SECONDS = 0.10
        PRE_DISPATCH_SECONDS = 0.20
        POST_DISPATCH_IDLE_LAG = 0.60
        POST_DISPATCH_WORK_SECONDS = 3.00
        POLL_INTERVAL = 0.02

        mock_meta.return_value = {
            "id": TERMINAL_ID,
            "tmux_window": "developer-abcd",
            "tmux_session": "cao-session",
            "provider": "kiro_cli",
            "agent_profile": "developer",
            "caller_id": None,
            "allowed_tools": None,
            "engine": None,
            "group": None,
            "metadata": None,
            "last_active": datetime.now(),
        }

        init_done = threading.Event()
        dispatched = threading.Event()
        dispatched_at = {}
        first_processing_at = {}

        def fake_get_status(terminal_id):
            if dispatched.is_set():
                elapsed = _time.monotonic() - dispatched_at["t"]
                if elapsed < POST_DISPATCH_IDLE_LAG:
                    return TerminalStatus.IDLE  # the stale pre-send reading
                if elapsed < POST_DISPATCH_IDLE_LAG + POST_DISPATCH_WORK_SECONDS:
                    first_processing_at.setdefault("t", _time.monotonic())
                    return TerminalStatus.PROCESSING
                return TerminalStatus.IDLE
            if init_done.is_set():
                return TerminalStatus.IDLE
            return TerminalStatus.WAITING_USER_ANSWER

        fake_monitor = MagicMock()
        fake_monitor.get_status.side_effect = fake_get_status

        # Round-9 review (gutosantos82): the generation gate must be exercised with
        # real integers, not an unconfigured MagicMock (``MagicMock() > 0`` is
        # truthy). The fake stamps a reading with 1 only once it is a status the
        # worker EARNED after dispatch; the stale pre-send IDLE keeps stamp 0, the
        # same shape the real monitor produces.
        def fake_observation(terminal_id):
            from cli_agent_orchestrator.services.status_monitor import StatusObservation

            status = fake_get_status(terminal_id)
            earned = dispatched.is_set() and status in (
                TerminalStatus.PROCESSING,
                TerminalStatus.COMPLETED,
                TerminalStatus.WAITING_USER_ANSWER,
            )
            return StatusObservation(status, 1 if earned else 0)

        fake_monitor.status_observation.side_effect = fake_observation
        fake_monitor.output_generation.side_effect = lambda terminal_id: (
            1 if dispatched.is_set() else 0
        )

        def fake_send_input(terminal_id, message, **kwargs):
            _time.sleep(PRE_DISPATCH_SECONDS)
            dispatched_at["t"] = _time.monotonic()
            dispatched.set()
            return 0  # the dispatch boundary dispatch_input returns

        mock_send_input.side_effect = fake_send_input
        mock_redeliver.return_value = False

        async def fake_initialize():
            await asyncio.sleep(INIT_SECONDS)
            init_done.set()
            return True

        provider_instance = AsyncMock()
        provider_instance.initialize.side_effect = fake_initialize
        provider_instance.shell_baseline = None

        def fake_requests_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"status": get_terminal(TERMINAL_ID)["status"]}
            return resp

        poll_returned_at = {}

        def run_poll():
            with patch("cli_agent_orchestrator.utils.terminal.api_http.get", fake_requests_get):
                poll_until_done(TERMINAL_ID, timeout=30.0, polling_interval=POLL_INTERVAL)
            poll_returned_at["t"] = _time.monotonic()

        # wait_until_status imports the singleton at call time, so patching
        # terminal_service.status_monitor alone would not reach the confirm loop.
        with (
            patch("cli_agent_orchestrator.services.status_monitor.status_monitor", fake_monitor),
            patch("cli_agent_orchestrator.services.terminal_service.status_monitor", fake_monitor),
        ):
            before_tasks = set(_deferred_init_tasks)
            _schedule_deferred_init(
                provider_instance, TERMINAL_ID, "do the task", OrchestrationType.ASSIGN, None
            )
            (task,) = set(_deferred_init_tasks) - before_tasks
            await asyncio.gather(task, asyncio.to_thread(run_poll))

        assert dispatched.is_set(), "fixture bug: the initial send never ran"
        assert (
            "t" in first_processing_at
        ), "fixture bug: the agent never reached PROCESSING, so the test proves nothing"
        assert poll_returned_at["t"] > first_processing_at["t"], (
            "poll_until_done returned before the first post-dispatch PROCESSING signal — "
            "it completed on the stale pre-send IDLE that survives send_input()'s return, "
            "so `cao launch` exits 0 with empty output while the agent is about to start"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service.update_terminal_shell_command")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.redeliver_dropped_message_with_boundary"
    )
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_a_genuine_early_completion_is_not_hidden_by_the_mask(
        self,
        mock_meta,
        mock_send_input,
        mock_redeliver_with_boundary,
        mock_update_shell,
        mock_notify,
    ):
        """The mirror-image regression, pinned with the REAL confirm loop.

        Replaces an earlier test that asserted the mask had to be released at the
        dispatch boundary. That test's premise was a fixture artifact: it mocked
        ``_confirm_worker_started_or_resubmit`` as a flat 1.5s sleep that returned
        True regardless of status, so holding the mark across it necessarily
        stranded the poller. The real function's first action is
        ``_wait_for_post_dispatch_start`` over ``_DEFERRED_STARTED_STATUSES``
        (polling every 0.5s), and that set contains COMPLETED — so it returns as
        soon as a completion EARNED AFTER the dispatch boundary is visible, and
        the mark lifts with it. Round-9 review (gutosantos82): this used to patch
        ``send_input`` while ``_run`` dispatches via ``dispatch_input``, so the
        real call raised (no tmux), the mask cleared in ``finally`` and the
        scenario was never exercised; it now patches the function ``_run`` calls.

        Here a turn finishes without the pipeline ever publishing PROCESSING
        (IDLE -> COMPLETED directly), which is the case that release point existed
        to protect. The poll must still return promptly rather than sit out the
        confirm window.
        """
        import asyncio
        import threading
        import time as _time

        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
            get_terminal,
        )
        from cli_agent_orchestrator.utils.terminal import poll_until_done

        TERMINAL_ID = "beef5678"
        INIT_SECONDS = 0.10
        COMPLETION_LAG = 0.30
        POLL_INTERVAL = 0.02

        mock_meta.return_value = {
            "id": TERMINAL_ID,
            "tmux_window": "developer-beef",
            "tmux_session": "cao-session",
            "provider": "kiro_cli",
            "agent_profile": "developer",
            "caller_id": None,
            "allowed_tools": None,
            "engine": None,
            "group": None,
            "metadata": None,
            "last_active": datetime.now(),
        }

        init_done = threading.Event()
        dispatched = threading.Event()
        completion_observed = threading.Event()
        dispatched_at = {}
        saw_processing = {"value": False}

        def fake_get_status(terminal_id):
            if dispatched.is_set():
                if _time.monotonic() - dispatched_at["t"] < COMPLETION_LAG:
                    return TerminalStatus.IDLE
                completion_observed.set()
                return TerminalStatus.COMPLETED  # never PROCESSING
            if init_done.is_set():
                return TerminalStatus.IDLE
            return TerminalStatus.WAITING_USER_ANSWER

        fake_monitor = MagicMock()
        fake_monitor.get_status.side_effect = fake_get_status

        # Round-9 review (gutosantos82): the generation gate must be exercised with
        # real integers, not an unconfigured MagicMock (``MagicMock() > 0`` is
        # truthy). The fake stamps a reading with 1 only once it is a status the
        # worker EARNED after dispatch; the stale pre-send IDLE keeps stamp 0, the
        # same shape the real monitor produces.
        def fake_observation(terminal_id):
            from cli_agent_orchestrator.services.status_monitor import StatusObservation

            status = fake_get_status(terminal_id)
            earned = dispatched.is_set() and status in (
                TerminalStatus.PROCESSING,
                TerminalStatus.COMPLETED,
                TerminalStatus.WAITING_USER_ANSWER,
            )
            return StatusObservation(status, 1 if earned else 0)

        fake_monitor.status_observation.side_effect = fake_observation
        fake_monitor.output_generation.side_effect = lambda terminal_id: (
            1 if dispatched.is_set() else 0
        )

        def fake_send_input(terminal_id, message, **kwargs):
            dispatched_at["t"] = _time.monotonic()
            dispatched.set()
            return 0  # the dispatch boundary dispatch_input returns

        mock_send_input.side_effect = fake_send_input
        mock_redeliver_with_boundary.return_value = (True, None)

        async def fake_initialize():
            await asyncio.sleep(INIT_SECONDS)
            init_done.set()
            return True

        provider_instance = AsyncMock()
        provider_instance.initialize.side_effect = fake_initialize
        provider_instance.shell_baseline = None

        def fake_requests_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            status = get_terminal(TERMINAL_ID)["status"]
            if status == TerminalStatus.PROCESSING.value:
                saw_processing["value"] = True
            resp.json.return_value = {"status": status}
            return resp

        poll_returned_after_completion = {}

        def run_poll():
            with patch("cli_agent_orchestrator.utils.terminal.api_http.get", fake_requests_get):
                poll_until_done(TERMINAL_ID, timeout=30.0, polling_interval=POLL_INTERVAL)
            poll_returned_after_completion["value"] = completion_observed.is_set()

        with (
            patch("cli_agent_orchestrator.services.status_monitor.status_monitor", fake_monitor),
            patch("cli_agent_orchestrator.services.terminal_service.status_monitor", fake_monitor),
        ):
            before_tasks = set(_deferred_init_tasks)
            _schedule_deferred_init(
                provider_instance, TERMINAL_ID, "do the task", OrchestrationType.ASSIGN, None
            )
            (task,) = set(_deferred_init_tasks) - before_tasks
            await asyncio.gather(task, asyncio.to_thread(run_poll))

        assert (
            saw_processing["value"] is False
        ), "fixture bug: this must exercise the no-PROCESSING path"
        assert completion_observed.is_set(), "fixture bug: the turn never reached COMPLETED"
        assert mock_redeliver_with_boundary.call_count == 0, (
            "post-dispatch COMPLETED was hidden until the initial confirmation timed out "
            "and entered the redelivery path"
        )
        assert (
            poll_returned_after_completion["value"] is True
        ), "poll_until_done returned before post-dispatch COMPLETED was observed"


class TestListSiblingsMasksPendingDelivery:
    """#566: the masking WIRING in list_siblings, not ``reported_status`` alone.

    The existing sibling tests use empty sibling lists, so deleting the
    ``reported_status`` call left 130 tests passing (gutosantos82's mutation
    check). ``list_siblings`` is one of the three outward surfaces, and it is the
    one a supervisor reads to decide whether a sibling is finished -- an unmasked
    IDLE there invites a caller to treat an undelivered worker as done.
    """

    @patch("cli_agent_orchestrator.services.terminal_service.list_siblings_by_group_prefix")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_pending_delivery_is_masked_for_siblings(self, mock_meta, mock_by_prefix):
        from cli_agent_orchestrator.services import terminal_service
        from cli_agent_orchestrator.services.terminal_service import list_siblings

        mock_meta.return_value = {"group": ["root", "child"], "tmux_session": "cao-session"}
        mock_by_prefix.return_value = [
            {"id": "pend1234", "group": ["root", "child"], "metadata": None},
            {"id": "free5678", "group": ["root", "child"], "metadata": None},
        ]

        fake_monitor = MagicMock()
        fake_monitor.get_status.return_value = TerminalStatus.COMPLETED

        with (
            patch.object(terminal_service, "_pending_initial_delivery", {"pend1234"}),
            patch.object(terminal_service, "status_monitor", fake_monitor),
        ):
            siblings = list_siblings("caller99")

        by_id = {s["id"]: s["status"] for s in siblings}
        assert by_id["pend1234"] == TerminalStatus.UNKNOWN.value, (
            "list_siblings reported COMPLETED for a sibling whose initial message has "
            "not been dispatched -- a supervisor would treat an undelivered worker as "
            "finished"
        )
        assert (
            by_id["free5678"] == TerminalStatus.COMPLETED.value
        ), "masking leaked to a sibling with no pending delivery; it is per-terminal"


class TestConfirmationRequiresPostDispatchEvidence:
    """Round-6 and round-9 reviews (haofeif), P1: a cached pre-dispatch COMPLETED is not evidence.

    Provider startup output can legitimately parse as COMPLETED, which then latches
    (``_STICKY_READY_STATUSES``), and ``send_input`` only ARMS the next transition
    without touching the cached value. Confirmation therefore used to succeed
    instantly on a status earned BEFORE the send -- measured at 0.008s on an exact
    head -- releasing the pending-delivery mask before the task emitted anything.

    Round 9 closed the second half: reading the status and the GLOBAL output
    generation as two values let any unrelated post-boundary frame pair with the
    sticky COMPLETED. The gate now reads one ``status_observation`` -- the status
    and the generation it was EARNED at -- and compares that stamp with the
    boundary. These tests drive the gate through that observation.
    """

    @staticmethod
    def _monitor(status, earned_at):
        from cli_agent_orchestrator.services.status_monitor import StatusObservation

        fake_monitor = MagicMock()
        fake_monitor.status_observation.return_value = StatusObservation(status, earned_at)
        fake_monitor.get_status.return_value = status
        return fake_monitor

    @pytest.mark.asyncio
    async def test_pre_dispatch_completed_does_not_confirm_the_send(self):
        """The reviewer's case: COMPLETED earned before dispatch, no new output."""
        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        fake_monitor = self._monitor(TerminalStatus.COMPLETED, earned_at=7)
        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", fake_monitor):
            confirmed = await _wait_for_post_dispatch_start(
                "abcd1234", dispatch_generation=7, timeout=0.25, polling_interval=0.05
            )

        assert confirmed is False, (
            "confirmation accepted a COMPLETED earned before dispatch, so the send read as "
            "started and the delivery mask would clear on the previous turn's result"
        )

    @pytest.mark.asyncio
    async def test_unrelated_post_boundary_output_does_not_launder_a_stale_completed(self):
        """Round-9 P1 exactly: the counter moved, the COMPLETED's own stamp did not."""
        from cli_agent_orchestrator.services.status_monitor import StatusObservation
        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        fake_monitor = MagicMock()
        # A spinner redraw landed after the boundary (the global counter reads 9)
        # but the cached COMPLETED was earned at 7, before the dispatch at 7.
        fake_monitor.status_observation.return_value = StatusObservation(
            TerminalStatus.COMPLETED, 7
        )
        fake_monitor.get_status.return_value = TerminalStatus.COMPLETED
        fake_monitor.output_generation.return_value = 9

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", fake_monitor):
            confirmed = await _wait_for_post_dispatch_start(
                "abcd1234", dispatch_generation=7, timeout=0.25, polling_interval=0.05
            )

        assert confirmed is False, (
            "an unrelated post-boundary frame bumped the global generation and the gate "
            "paired it with a COMPLETED earned before the send: a swallowed Enter would be "
            "confirmed as delivered and the previous response returned as this task's"
        )
        fake_monitor.output_generation.assert_not_called()

    @pytest.mark.asyncio
    async def test_post_dispatch_output_does_confirm(self):
        """The discriminating half: the status itself was earned after the boundary."""
        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        fake_monitor = self._monitor(TerminalStatus.COMPLETED, earned_at=8)
        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", fake_monitor):
            confirmed = await _wait_for_post_dispatch_start(
                "abcd1234", dispatch_generation=7, timeout=0.25, polling_interval=0.05
            )

        assert confirmed is True, (
            "a COMPLETED earned after the boundary IS this turn's completion and must "
            "confirm -- otherwise a genuine fast turn burns every resubmit and the worker "
            "is torn down"
        )

    @pytest.mark.asyncio
    async def test_event_inbox_backends_are_judged_by_transition_not_generation(self):
        """herdr runs no FIFO reader, so no output generation ever advances for it.

        Gating it on the generation would make confirmation unsatisfiable and tear
        down working workers, so ``dispatch_generation=None``. Round 9 named the
        old unconditional pass as a bypass -- ``get_native_status`` can keep
        reporting the PREVIOUS turn's COMPLETED until the new inbox event lands --
        so the recency check for them is a transition from the status sampled
        immediately before dispatch.
        """
        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        # Pre-dispatch IDLE, now COMPLETED: a transition, confirmed.
        fake_monitor = self._monitor(TerminalStatus.COMPLETED, earned_at=None)
        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", fake_monitor):
            confirmed = await _wait_for_post_dispatch_start(
                "abcd1234",
                dispatch_generation=None,
                timeout=0.25,
                polling_interval=0.05,
                pre_dispatch_status=TerminalStatus.IDLE,
            )
        assert (
            confirmed is True
        ), "a herdr worker whose native status changed was gated on a generation it can never advance"

    @pytest.mark.asyncio
    async def test_event_inbox_stale_completed_from_the_previous_turn_does_not_confirm(self):
        """Round-9 P1, herdr half: the same COMPLETED before and after dispatch is not evidence."""
        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        fake_monitor = self._monitor(TerminalStatus.COMPLETED, earned_at=None)
        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", fake_monitor):
            confirmed = await _wait_for_post_dispatch_start(
                "abcd1234",
                dispatch_generation=None,
                timeout=0.25,
                polling_interval=0.05,
                pre_dispatch_status=TerminalStatus.COMPLETED,
            )
        assert confirmed is False, (
            "herdr's native status still reported the previous turn's COMPLETED and the "
            "gate accepted it before the task started"
        )

    @pytest.mark.asyncio
    async def test_event_inbox_processing_is_always_live_evidence(self):
        """herdr's ``working`` is a live state, never a retained verdict."""
        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        fake_monitor = self._monitor(TerminalStatus.PROCESSING, earned_at=None)
        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", fake_monitor):
            confirmed = await _wait_for_post_dispatch_start(
                "abcd1234",
                dispatch_generation=None,
                timeout=0.25,
                polling_interval=0.05,
                pre_dispatch_status=TerminalStatus.PROCESSING,
            )
        assert confirmed is True


class TestConfirmationIsCausalOnTheRealMonitor:
    """The round-9 P1 reproduced against the REAL ``StatusMonitor``, not a fake.

    Sequence: provider startup output parses as COMPLETED and latches; the send
    arms the monitor, clears the buffer and samples the boundary; then output
    lands that re-parses as the SAME COMPLETED (a full-screen repaint) -- the
    global generation advances, the status does not change. The previous head's
    two-read gate confirmed that; the stamped observation must not.
    """

    def _monitor_with_sticky_startup_completed(self, provider):
        from cli_agent_orchestrator.services.status_monitor import StatusMonitor

        sm = StatusMonitor()
        provider.get_status.return_value = TerminalStatus.COMPLETED
        sm._process_chunk("t1", "Welcome. Previous session restored.\n> ")
        assert sm.get_status("t1") == TerminalStatus.COMPLETED
        assert sm.status_observation("t1").output_generation == 1
        # The dispatch boundary, exactly as dispatch_input samples it.
        sm.notify_input_sent("t1")
        sm.clear_rolling_buffer("t1")
        boundary = sm.output_generation("t1")
        assert boundary == 1
        return sm, boundary

    @staticmethod
    def _tmux_backend():
        backend = MagicMock()
        backend.supports_event_inbox.return_value = False
        return backend

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_stale_completed_plus_unrelated_output_is_not_confirmed(
        self, mock_pm, mock_settings, mock_backend
    ):
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm, boundary = self._monitor_with_sticky_startup_completed(provider)

        # Post-boundary frame that is NOT the task: the repaint re-parses as the
        # same COMPLETED. Global counter moves; the applied status does not.
        sm._process_chunk("t1", "\x1b[2J\x1b[H(previous answer) ✓ Done\n> ")
        assert sm.output_generation("t1") == boundary + 1
        observation = sm.status_observation("t1")
        assert observation.status == TerminalStatus.COMPLETED
        assert (
            observation.output_generation == 1
        ), "an unchanged re-detection re-stamped a ready status"

        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", sm):
            confirmed = asyncio.run(
                _wait_for_post_dispatch_start("t1", boundary, timeout=0.2, polling_interval=0.05)
            )
        assert confirmed is False, (
            "the real monitor's cached startup COMPLETED was confirmed as this task "
            "starting because an unrelated frame advanced the output generation"
        )

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_completable_flap_after_dispatch_does_not_restamp_the_completed(
        self, mock_pm, mock_settings, mock_backend
    ):
        """Round-10 (pre-push review): a ready-to-ready flap is not new evidence.

        The arm set by ``notify_input_sent`` lets COMPLETED -> IDLE through (the
        latch only blocks that downgrade when unarmed), and IDLE -> COMPLETED is a
        change too. So with the Enter swallowed: the paste's echo frame parses
        IDLE (composer holding the text, completion box scrolled), then a repaint
        composites the previous turn's completion box and parses COMPLETED again.
        Both are changes of the applied status; if either re-stamps, the old
        COMPLETED carries a post-boundary stamp and confirms a send that never
        happened. A completable status reached from another completable status
        is the same reading flapping, not a status the worker earned.
        """
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm, boundary = self._monitor_with_sticky_startup_completed(provider)

        # Echo frame: the pasted text sits in the composer, no completion box.
        provider.get_status.return_value = TerminalStatus.IDLE
        sm._process_chunk("t1", "> do the task")
        assert sm.get_status("t1") == TerminalStatus.IDLE
        # Repaint: the previous turn's completion box is back on screen.
        provider.get_status.return_value = TerminalStatus.COMPLETED
        sm._process_chunk("t1", "\x1b[2J\x1b[H(previous answer) ✓ Done\n> do the task")
        assert sm.output_generation("t1") == boundary + 2

        observation = sm.status_observation("t1")
        assert observation.status == TerminalStatus.COMPLETED
        assert observation.output_generation == 1, (
            "the IDLE->COMPLETED flap re-stamped the previous turn's COMPLETED past the "
            "dispatch boundary; a swallowed Enter would now be confirmed as delivered"
        )

        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", sm):
            confirmed = asyncio.run(
                _wait_for_post_dispatch_start("t1", boundary, timeout=0.2, polling_interval=0.05)
            )
        assert confirmed is False

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_completable_flap_is_still_refused_after_a_full_redelivery(
        self, mock_pm, mock_settings, mock_backend
    ):
        """#566 post-merge P3 (haofeif): the flap guard must survive a re-send.

        Same frames as the flap test, but the Enter is swallowed on the FIRST
        attempt, so the deferred path re-sends the whole task: ``dispatch_input``
        arms the monitor again and samples a new boundary. The repaint of the
        startup completion box lands after that. ``notify_input_sent`` used to
        clear the "IDLE reached from COMPLETED" marker on every arm, so this
        IDLE -> COMPLETED no longer counted as the return trip of a flap, was
        stamped past the redelivery boundary, and confirmed a task that never
        ran. For every provider except Codex a redelivery is a full re-send, so
        this was the default path after one swallowed Enter.
        """
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm, boundary = self._monitor_with_sticky_startup_completed(provider)

        # Attempt 1: echo frame parses IDLE, nothing else arrives; the wait refuses.
        provider.get_status.return_value = TerminalStatus.IDLE
        sm._process_chunk("t1", "> do the task")
        assert sm.get_status("t1") == TerminalStatus.IDLE

        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", sm):
            assert (
                asyncio.run(
                    _wait_for_post_dispatch_start(
                        "t1", boundary, timeout=0.2, polling_interval=0.05
                    )
                )
                is False
            )

        # Attempt 2: a full re-send, exactly as dispatch_input samples it.
        sm.notify_input_sent("t1")
        sm.clear_rolling_buffer("t1")
        redelivery_boundary = sm.output_generation("t1")
        assert redelivery_boundary == boundary + 1

        # The Enter is swallowed again; a repaint shows the startup box.
        provider.get_status.return_value = TerminalStatus.COMPLETED
        sm._process_chunk("t1", "\x1b[2J\x1b[H(previous answer) ✓ Done\n> do the task")

        observation = sm.status_observation("t1")
        assert observation.status == TerminalStatus.COMPLETED
        assert observation.output_generation == 1, (
            "the re-send's arm cleared the flap marker, so the repaint of the "
            "startup COMPLETED was stamped past the redelivery boundary and would "
            "confirm a task that never ran"
        )

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", sm):
            confirmed = asyncio.run(
                _wait_for_post_dispatch_start(
                    "t1", redelivery_boundary, timeout=0.2, polling_interval=0.05
                )
            )
        assert confirmed is False

    def _monitor_with_post_init_idle(self, provider):
        """A fresh worker: init output parses IDLE and that is the pre-dispatch status."""
        from cli_agent_orchestrator.services.status_monitor import StatusMonitor

        sm = StatusMonitor()
        provider.get_status.return_value = TerminalStatus.IDLE
        sm._process_chunk("t1", "Welcome.\n> ")
        assert sm.get_status("t1") == TerminalStatus.IDLE
        assert sm.status_observation("t1").output_generation == 1
        sm.notify_input_sent("t1")
        sm.clear_rolling_buffer("t1")
        boundary = sm.output_generation("t1")
        assert boundary == 1
        return sm, boundary

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_first_completion_from_post_init_idle_is_earned(
        self, mock_pm, mock_settings, mock_backend
    ):
        """Round-10 review (haofeif), P2: a fresh worker sits at IDLE after init, no
        provider enables ``assume_processing_on_dispatch``, and a fast turn can land
        spinner and answer in one chunk (or the rising-edge frame is composited
        before the spinner draws). The first status detected after dispatch is then
        COMPLETED with no PROCESSING in between. That IDLE -> COMPLETED is this task's
        completion and must carry a stamp past the boundary, or the worker is re-sent
        the task three times and failed as task_not_started."""
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm, boundary = self._monitor_with_post_init_idle(provider)

        provider.get_status.return_value = TerminalStatus.COMPLETED
        sm._process_chunk("t1", "⠋ Thinking… (answer) ✓ Done\n> ")

        observation = sm.status_observation("t1")
        assert observation.status == TerminalStatus.COMPLETED
        assert observation.output_generation == boundary + 1, (
            "a genuine first completion reached from post-init IDLE kept the pre-dispatch "
            "stamp; the fast worker would be resubmitted to and failed"
        )

        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", sm):
            confirmed = asyncio.run(
                _wait_for_post_dispatch_start("t1", boundary, timeout=0.2, polling_interval=0.05)
            )
        assert confirmed is True

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_pre_dispatch_eviction_to_idle_fails_toward_resubmission(
        self, mock_pm, mock_settings, mock_backend
    ):
        """A previous COMPLETED evicted to IDLE while armed, then a new dispatch
        whose first detected status is COMPLETED with no PROCESSING in between.

        At the status level this is indistinguishable from the flap a swallowed
        Enter produces (COMPLETED -> echo IDLE -> repaint COMPLETED), and the
        marker that tells them apart is not cleared by the arm any more (see
        ``test_completable_flap_is_still_refused_after_a_full_redelivery``). So
        this round trip keeps the old stamp and the gate refuses it: the
        documented residual, which fails toward one resubmission rather than
        toward confirming a task that never ran. A fresh worker is unaffected --
        its post-init IDLE never carries the marker
        (``test_first_completion_from_post_init_idle_is_earned``) -- and a turn
        that shows PROCESSING, or any other transition, clears it."""
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm, _ = self._monitor_with_sticky_startup_completed(provider)

        # Previous turn: armed eviction of the completion box.
        provider.get_status.return_value = TerminalStatus.IDLE
        sm._process_chunk("t1", "> ")
        assert sm.get_status("t1") == TerminalStatus.IDLE

        # New dispatch from that IDLE, then a one-chunk completion.
        sm.notify_input_sent("t1")
        sm.clear_rolling_buffer("t1")
        boundary = sm.output_generation("t1")
        provider.get_status.return_value = TerminalStatus.COMPLETED
        sm._process_chunk("t1", "(answer) ✓ Done\n> ")

        observation = sm.status_observation("t1")
        assert observation.status == TerminalStatus.COMPLETED
        assert observation.output_generation == 1

        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", sm):
            confirmed = asyncio.run(
                _wait_for_post_dispatch_start("t1", boundary, timeout=0.2, polling_interval=0.05)
            )
        assert confirmed is False

        # The turn's own PROCESSING frame clears the marker, so a completion
        # reached through it is earned as usual.
        provider.get_status.return_value = TerminalStatus.PROCESSING
        sm._process_chunk("t1", "⠋ Thinking…")
        provider.get_status.return_value = TerminalStatus.COMPLETED
        sm._process_chunk("t1", "(answer) ✓ Done\n> ")
        assert sm.status_observation("t1").output_generation > boundary

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_completable_status_reached_from_processing_is_still_earned(
        self, mock_pm, mock_settings, mock_backend
    ):
        """The flap rule must not swallow a real turn: PROCESSING then COMPLETED
        after the boundary is this task's completion and carries a fresh stamp."""
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm, boundary = self._monitor_with_sticky_startup_completed(provider)

        provider.get_status.return_value = TerminalStatus.PROCESSING
        sm._process_chunk("t1", "⠋ Thinking…")
        provider.get_status.return_value = TerminalStatus.COMPLETED
        sm._process_chunk("t1", "(new answer) ✓ Done\n> ")

        observation = sm.status_observation("t1")
        assert observation.status == TerminalStatus.COMPLETED
        assert observation.output_generation == boundary + 2

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_status_earned_from_post_boundary_output_is_confirmed(
        self, mock_pm, mock_settings, mock_backend
    ):
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm, boundary = self._monitor_with_sticky_startup_completed(provider)

        provider.get_status.return_value = TerminalStatus.PROCESSING
        sm._process_chunk("t1", "⠋ Thinking…")
        observation = sm.status_observation("t1")
        assert observation.status == TerminalStatus.PROCESSING
        assert observation.output_generation == boundary + 1

        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", sm):
            confirmed = asyncio.run(
                _wait_for_post_dispatch_start("t1", boundary, timeout=0.2, polling_interval=0.05)
            )
        assert confirmed is True

    @patch("cli_agent_orchestrator.backends.registry.get_backend")
    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    def test_optimistic_dispatch_latch_is_not_evidence_but_real_processing_is(
        self, mock_pm, mock_settings, mock_backend
    ):
        """``assume_processing_on_dispatch`` latches PROCESSING at the send; that is a
        guess, stamped at the pre-send generation, and must not confirm. The first
        real PROCESSING detection afterwards re-earns the (unchanged) status and must."""
        mock_backend.return_value = self._tmux_backend()
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = MagicMock()
        provider.supports_screen_detection = False
        mock_pm.get_provider.return_value = provider
        sm, _ = self._monitor_with_sticky_startup_completed(provider)

        sm.notify_input_sent("t1", assume_processing=True)
        sm.clear_rolling_buffer("t1")
        boundary = sm.output_generation("t1")
        optimistic = sm.status_observation("t1")
        assert optimistic.status == TerminalStatus.PROCESSING
        assert (
            optimistic.output_generation <= boundary
        ), "the optimistic latch was stamped as if earned"

        provider.get_status.return_value = TerminalStatus.PROCESSING
        sm._process_chunk("t1", "⠋ Working…")
        earned = sm.status_observation("t1")
        assert earned.status == TerminalStatus.PROCESSING
        assert earned.output_generation == boundary + 1, (
            "real PROCESSING evidence on an already-PROCESSING terminal did not move the "
            "stamp, so a long task could never confirm and would be resubmitted"
        )


class TestPendingMarkNeverLeaks:
    """Only ``_run``'s finally releases the mark, so a ``create_task`` that raises
    would leave it set with nothing left to clear it.

    Scope, stated honestly because the tempting version of this claim is false:
    the trigger is NOT a closed loop. ``get_running_loop()`` only succeeds on the
    loop thread, so reaching ``create_task`` means we are the running loop, and
    closing a running loop raises. The reachable triggers are ``_run()`` not being
    a coroutine, MemoryError, or a KeyboardInterrupt in the gap. This pins the
    invariant rather than any one of them.

    Not covered, by choice: after ``loop.stop()`` ``create_task`` succeeds and the
    coroutine never runs, leaking the mark with nothing raised. That is
    loop-teardown only, and this is module state that dies with the process.
    """

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_create_task_raising_does_not_leak_the_mark(self, mock_meta):
        import asyncio

        from cli_agent_orchestrator.services.terminal_service import (
            _schedule_deferred_init,
            initial_delivery_pending,
        )

        TERMINAL_ID = "1eak1eak"
        mock_meta.return_value = None

        captured = {}

        class RefusingLoop:
            """Stands in for any create_task failure, not for a closed loop.

            Deliberately does NOT close the coroutine: a real loop doesn't either,
            and the production guard is what has to close it. Leaving that to the
            fake would hide an un-awaited-coroutine warning in real use. The
            coroutine is captured so the assertion below can check production
            closed it, rather than inferring that from a GC-timed warning.
            """

            def create_task(self, coro):
                captured["coro"] = coro
                raise RuntimeError("create_task refused")

        provider_instance = AsyncMock()
        provider_instance.shell_baseline = None

        assert not initial_delivery_pending(TERMINAL_ID)
        with patch.object(asyncio, "get_running_loop", return_value=RefusingLoop()):
            with pytest.raises(RuntimeError, match="create_task refused"):
                _schedule_deferred_init(
                    provider_instance,
                    TERMINAL_ID,
                    "do the task",
                    OrchestrationType.ASSIGN,
                    None,
                )
        # A closed coroutine has cr_frame is None; a never-started, never-closed one
        # does not. Deterministic, unlike asserting on the un-awaited RuntimeWarning
        # that pytest only surfaces as a non-failing PytestUnraisableExceptionWarning
        # at GC -- which is why deleting production's coro.close() used to fail
        # nothing (gutosantos82).
        assert captured["coro"].cr_frame is None, (
            "the orphaned coroutine was left open: create_task raised after _run() was "
            "constructed, so nothing will ever await it and the interpreter warns "
            "'coroutine was never awaited' when it is collected"
        )
        assert not initial_delivery_pending(TERMINAL_ID), (
            "the pending mark leaked: create_task raised after the mark was set, so "
            "_run never ran and its finally never released it, leaving this "
            "terminal_id reporting UNKNOWN with nothing able to clear it"
        )


class TestReportedStatusMasking:
    """The masking matrix ``reported_status`` documents, pinned.

    Which statuses are masked is the whole safety argument: mask too little and
    the #566 P1 is back; mask too much and a pane parked on a real prompt, or a
    dead provider, becomes invisible to the operator who has to act on it.
    """

    def _pending(self, terminal_id):
        from cli_agent_orchestrator.services import terminal_service

        return patch.object(terminal_service, "_pending_initial_delivery", {terminal_id})

    @pytest.mark.parametrize(
        "raw",
        [TerminalStatus.IDLE, TerminalStatus.COMPLETED],
    )
    def test_completable_statuses_are_masked_while_delivery_pending(self, raw):
        from cli_agent_orchestrator.services.terminal_service import reported_status

        with self._pending("aaaa1111"):
            assert reported_status("aaaa1111", raw) is TerminalStatus.UNKNOWN

    @pytest.mark.parametrize(
        "raw",
        [
            TerminalStatus.WAITING_USER_ANSWER,
            TerminalStatus.PROCESSING,
            TerminalStatus.ERROR,
            TerminalStatus.UNKNOWN,
        ],
    )
    def test_actionable_statuses_are_never_masked(self, raw):
        """WAITING_USER_ANSWER in particular: masking it would hide the one state
        an operator must see to unblock the pane, and send_input's own guard
        converts it into a TerminalInputBlockedError that releases the mark."""
        from cli_agent_orchestrator.services.terminal_service import reported_status

        with self._pending("aaaa1111"):
            assert reported_status("aaaa1111", raw) is raw

    @pytest.mark.parametrize(
        "raw",
        [
            TerminalStatus.IDLE,
            TerminalStatus.COMPLETED,
            TerminalStatus.WAITING_USER_ANSWER,
            TerminalStatus.PROCESSING,
            TerminalStatus.ERROR,
            TerminalStatus.UNKNOWN,
        ],
    )
    def test_nothing_is_masked_once_no_delivery_is_pending(self, raw):
        """The mask is scoped to the pending window only — the ordinary steady
        state of every terminal must be reported verbatim."""
        from cli_agent_orchestrator.services.terminal_service import reported_status

        assert reported_status("aaaa1111", raw) is raw

    def test_mask_is_per_terminal_not_global(self):
        """A pending delivery on one terminal must not mask a sibling's IDLE."""
        from cli_agent_orchestrator.services.terminal_service import reported_status

        with self._pending("aaaa1111"):
            assert reported_status("aaaa1111", TerminalStatus.IDLE) is TerminalStatus.UNKNOWN
            assert reported_status("bbbb2222", TerminalStatus.IDLE) is TerminalStatus.IDLE


class TestDispatchBoundaryIsSampledBeforeKeys:
    """Round-8 review (haofeif), P1: the boundary must be captured inside the send.

    ``send_keys`` includes the provider's submit delay, and a fast worker can emit
    and complete inside it. A baseline sampled by the CALLER after ``send_input``
    returned therefore contained that output, so ``_wait_for_post_dispatch_start``
    rejected a genuine completion, resubmitted, and could delete a worker that had
    done the task. ``dispatch_input`` now returns the generation sampled between
    arming the monitor and sending the first key.
    """

    def _metadata(self):
        return {"tmux_session": "cao-session", "tmux_window": "developer-abcd"}

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_output_emitted_during_send_keys_is_not_inside_the_boundary(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_pm,
        mock_update,
        mock_status_monitor,
        mock_memory_service,
    ):
        from cli_agent_orchestrator.services.terminal_service import dispatch_input

        mock_memory_service.return_value.get_curated_memory_context.return_value = ""
        mock_get_metadata.return_value = self._metadata()
        mock_provider = mock_pm.get_provider.return_value
        mock_provider.paste_enter_count = 1
        mock_provider.paste_submit_delay = 0.0
        mock_provider.assume_processing_on_dispatch = False
        mock_provider.blocks_orchestrated_input_while_waiting_user_answer = False
        mock_status_monitor.get_status.return_value = TerminalStatus.IDLE

        generation = {"n": 3}
        mock_status_monitor.output_generation.side_effect = lambda terminal_id: generation["n"]

        def worker_emits_and_completes_during_the_submit_delay(*args, **kwargs):
            # The FIFO reader lands the worker's first (and last) chunk while
            # send_keys is still blocking on the submit delay.
            generation["n"] += 1

        mock_tmux.send_keys.side_effect = worker_emits_and_completes_during_the_submit_delay

        boundary = dispatch_input("test1234", "a task the worker finishes instantly")

        assert boundary == 3, (
            "the boundary must be the generation BEFORE any key was sent; a value of 4 "
            "means it was sampled after send_keys and contains this task's own output"
        )
        # The old caller-side sample, taken after the send returned, would have
        # been 4 -- equal to the current generation -- and would have rejected
        # the completion.
        assert mock_status_monitor.output_generation("test1234") == 4
        # Ordering: armed and cleared BEFORE the sample, keys AFTER it.
        mock_status_monitor.notify_input_sent.assert_called_once()
        mock_status_monitor.clear_rolling_buffer.assert_called_once()
        order = [name for name, _args, _kwargs in mock_status_monitor.mock_calls]
        assert order.index("clear_rolling_buffer") < order.index("output_generation")

    @pytest.mark.asyncio
    async def test_fast_completion_during_send_confirms_with_the_inner_boundary(self):
        """The reviewer's schedule, end to end through the confirmation gate."""
        from cli_agent_orchestrator.services.status_monitor import StatusObservation
        from cli_agent_orchestrator.services.terminal_service import (
            _wait_for_post_dispatch_start,
        )

        fake_monitor = MagicMock()
        # After the send: the worker emitted once (3 -> 4) and completed; nothing
        # further will ever arrive. The completion was EARNED at 4.
        fake_monitor.status_observation.return_value = StatusObservation(
            TerminalStatus.COMPLETED, 4
        )
        fake_monitor.get_status.return_value = TerminalStatus.COMPLETED
        fake_monitor.output_generation.return_value = 4
        inner_boundary = 3  # what dispatch_input returned
        post_send_sample = 4  # what the caller used to sample after send_input

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", fake_monitor):
            with_inner = await _wait_for_post_dispatch_start(
                "abcd1234", dispatch_generation=inner_boundary, timeout=0.25, polling_interval=0.05
            )
            with_post_send = await _wait_for_post_dispatch_start(
                "abcd1234",
                dispatch_generation=post_send_sample,
                timeout=0.25,
                polling_interval=0.05,
            )

        assert with_inner is True, (
            "a worker that completed during the submit delay is a genuine completion and "
            "must confirm; rejecting it burns every resubmit and deletes a worker that did "
            "the task"
        )
        assert with_post_send is False, (
            "documents the defect: a baseline sampled after the send contains the task's "
            "own output and can never be exceeded by a worker that emits nothing more"
        )

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_send_input_keeps_its_bool_contract(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_pm,
        mock_update,
        mock_status_monitor,
        mock_memory_service,
    ):
        """POST /terminals/{id}/input echoes this value as {"success": ...}."""
        mock_memory_service.return_value.get_curated_memory_context.return_value = ""
        mock_get_metadata.return_value = self._metadata()
        # A first-ever dispatch has boundary 0; the wrapper must still say True.
        mock_status_monitor.output_generation.return_value = 0
        mock_status_monitor.get_status.return_value = TerminalStatus.IDLE
        mock_pm.get_provider.return_value.blocks_orchestrated_input_while_waiting_user_answer = (
            False
        )

        assert send_input("test1234", "hello") is True
        mock_tmux.send_keys.assert_called_once()


class TestEventInboxWiringInTheDeferredRun:
    """Round-9 review (gutosantos82, minor 9): the ``None if supports_event_inbox()``
    branch of ``_run``'s confirmation wiring was only ever exercised on the
    ``else`` side. This drives the event-inbox side through the real scheduler and
    pins that the herdr recency rule is wired, not just defined: no generation,
    and the pre-dispatch status sampled BEFORE ``dispatch_input`` ran.
    """

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._persist_initial_delivery")
    @patch("cli_agent_orchestrator.services.terminal_service.update_terminal_shell_command")
    @patch(
        "cli_agent_orchestrator.services.terminal_service._clear_deferred_init_external_owner",
        new_callable=AsyncMock,
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service._confirm_worker_started_or_resubmit",
        new_callable=AsyncMock,
    )
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_backend")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_event_inbox_backend_confirms_by_transition_from_the_pre_dispatch_status(
        self,
        mock_meta,
        mock_monitor,
        mock_backend,
        mock_dispatch,
        mock_confirm,
        mock_clear_owner,
        mock_update_shell,
        mock_persist,
    ):
        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
        )

        mock_meta.return_value = {"caller_id": None}
        mock_backend.return_value.supports_event_inbox.return_value = True
        # herdr's on-demand status before anything is sent: the previous turn's
        # COMPLETED. If dispatch_input had run first this would be unobservable.
        order = []
        mock_monitor.get_status.side_effect = lambda tid: (
            order.append("sample") or TerminalStatus.COMPLETED
        )
        mock_dispatch.side_effect = lambda *a, **k: order.append("dispatch") or 5
        mock_confirm.return_value = True
        provider_instance = AsyncMock()
        provider_instance.initialize.return_value = True
        provider_instance.shell_baseline = None
        provider_instance.requires_execution_evidence = False

        before = set(_deferred_init_tasks)
        _schedule_deferred_init(
            provider_instance, "herd1234", "task", OrchestrationType.ASSIGN, None
        )
        (task,) = set(_deferred_init_tasks) - before
        await task

        assert order[:2] == ["sample", "dispatch"], "pre-dispatch status was sampled after the send"
        kwargs = mock_confirm.call_args.kwargs
        assert kwargs["dispatch_generation"] is None, "herdr was gated on an output generation"
        assert kwargs["pre_dispatch_status"] == TerminalStatus.COMPLETED
        mock_persist.assert_any_call("herd1234", "delivered")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._persist_initial_delivery")
    @patch("cli_agent_orchestrator.services.terminal_service.update_terminal_shell_command")
    @patch(
        "cli_agent_orchestrator.services.terminal_service._clear_deferred_init_external_owner",
        new_callable=AsyncMock,
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service._confirm_worker_started_or_resubmit",
        new_callable=AsyncMock,
    )
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_backend")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_pipe_pane_backend_passes_the_inner_boundary_and_no_pre_status(
        self,
        mock_meta,
        mock_monitor,
        mock_backend,
        mock_dispatch,
        mock_confirm,
        mock_clear_owner,
        mock_update_shell,
        mock_persist,
    ):
        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
        )

        mock_meta.return_value = {"caller_id": None}
        mock_backend.return_value.supports_event_inbox.return_value = False
        mock_dispatch.return_value = 11
        mock_confirm.return_value = True
        provider_instance = AsyncMock()
        provider_instance.initialize.return_value = True
        provider_instance.shell_baseline = None
        provider_instance.requires_execution_evidence = False

        before = set(_deferred_init_tasks)
        _schedule_deferred_init(
            provider_instance, "tmux1234", "task", OrchestrationType.ASSIGN, None
        )
        (task,) = set(_deferred_init_tasks) - before
        await task

        kwargs = mock_confirm.call_args.kwargs
        assert kwargs["dispatch_generation"] == 11
        assert kwargs["pre_dispatch_status"] is None
        mock_monitor.get_status.assert_not_called()


class TestGetTerminalMasksPendingDelivery:
    """Round-9 review (gutosantos82, nit 15): the ``GET /terminals/{id}`` surface
    had no dedicated wiring test mirroring get_session/list_siblings."""

    @pytest.mark.parametrize("raw", [TerminalStatus.IDLE, TerminalStatus.COMPLETED])
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_completable_status_reads_unknown_while_delivery_is_pending(self, mock_meta, raw):
        from cli_agent_orchestrator.services import terminal_service
        from cli_agent_orchestrator.services.status_monitor import StatusObservation

        mock_meta.return_value = {
            "id": "pend5678",
            "tmux_window": "developer-pend",
            "tmux_session": "cao-session",
            "provider": "kiro_cli",
            "agent_profile": "developer",
            "metadata": None,
            "deferred_init_failure": None,
            "initial_delivery": {"state": "pending"},
            "last_active": datetime.now(),
        }
        fake_monitor = MagicMock()
        fake_monitor.get_status.return_value = raw
        fake_monitor.status_observation.return_value = StatusObservation(raw, 1)
        with (
            patch.object(terminal_service, "_pending_initial_delivery", {"pend5678"}),
            patch.object(terminal_service, "status_monitor", fake_monitor),
        ):
            payload = terminal_service.get_terminal("pend5678")
        assert payload["status"] == TerminalStatus.UNKNOWN.value
        assert payload["initial_delivery"] == {"state": "pending"}

    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_status_is_unmasked_once_delivery_is_settled(self, mock_meta):
        from cli_agent_orchestrator.services import terminal_service
        from cli_agent_orchestrator.services.status_monitor import StatusObservation

        mock_meta.return_value = {
            "id": "done5678",
            "tmux_window": "developer-done",
            "tmux_session": "cao-session",
            "provider": "kiro_cli",
            "agent_profile": "developer",
            "metadata": None,
            "deferred_init_failure": None,
            "initial_delivery": {"state": "delivered"},
            "last_active": datetime.now(),
        }
        fake_monitor = MagicMock()
        fake_monitor.get_status.return_value = TerminalStatus.COMPLETED
        fake_monitor.status_observation.return_value = StatusObservation(
            TerminalStatus.COMPLETED, 1
        )
        with (
            patch.object(terminal_service, "_pending_initial_delivery", set()),
            patch.object(terminal_service, "status_monitor", fake_monitor),
        ):
            payload = terminal_service.get_terminal("done5678")
        assert payload["status"] == TerminalStatus.COMPLETED.value
        assert payload["initial_delivery"] == {"state": "delivered"}


class TestInitialDeliveryIsDurable:
    """Round-9 review (haofeif), P1: ``--async`` success needs an observable durable
    outcome. The deferred task settles ``initial_delivery`` on the terminal row.
    """

    def _provider(self):
        provider_instance = AsyncMock()
        provider_instance.initialize.return_value = True
        provider_instance.shell_baseline = None
        provider_instance.requires_execution_evidence = False
        return provider_instance

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._persist_initial_delivery")
    @patch("cli_agent_orchestrator.services.terminal_service.update_terminal_shell_command")
    @patch(
        "cli_agent_orchestrator.services.terminal_service._clear_deferred_init_external_owner",
        new_callable=AsyncMock,
    )
    @patch(
        "cli_agent_orchestrator.services.terminal_service._confirm_worker_started_or_resubmit",
        new_callable=AsyncMock,
    )
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_delivered_is_persisted_before_the_mask_lifts(
        self,
        mock_meta,
        mock_backend,
        mock_dispatch,
        mock_confirm,
        mock_clear,
        mock_shell,
        mock_persist,
    ):
        from cli_agent_orchestrator.services import terminal_service
        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
        )

        mock_meta.return_value = {"caller_id": None}
        mock_backend.return_value.supports_event_inbox.return_value = False
        mock_dispatch.return_value = 0
        mock_confirm.return_value = True
        masked_at_persist = {}

        def record(terminal_id, state, **kwargs):
            masked_at_persist[state] = terminal_service.initial_delivery_pending(terminal_id)
            return True

        mock_persist.side_effect = record

        before = set(_deferred_init_tasks)
        _schedule_deferred_init(self._provider(), "dur1234", "task", OrchestrationType.ASSIGN, None)
        (task,) = set(_deferred_init_tasks) - before
        await task

        mock_persist.assert_called_once_with("dur1234", "delivered")
        assert masked_at_persist["delivered"] is True, (
            "the in-memory mask lifted before the durable verdict was written, so a client "
            "could read an unmasked status before `delivered`"
        )
        assert terminal_service.initial_delivery_pending("dur1234") is False

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service._persist_initial_delivery")
    @patch("cli_agent_orchestrator.services.terminal_service.update_terminal_shell_command")
    @patch(
        "cli_agent_orchestrator.services.terminal_service._clear_deferred_init_external_owner",
        new_callable=AsyncMock,
    )
    @patch("cli_agent_orchestrator.services.terminal_service.dispatch_input")
    @patch("cli_agent_orchestrator.services.terminal_service.get_backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    async def test_startup_prompt_settles_failed_waiting_user_answer_without_teardown(
        self,
        mock_meta,
        mock_backend,
        mock_dispatch,
        mock_clear,
        mock_shell,
        mock_persist,
        mock_notify,
    ):
        from cli_agent_orchestrator.models.terminal import TerminalInputBlockedError
        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
        )

        mock_meta.return_value = {"caller_id": None}
        mock_backend.return_value.supports_event_inbox.return_value = False
        mock_dispatch.side_effect = TerminalInputBlockedError("waiting for a user answer")

        before = set(_deferred_init_tasks)
        _schedule_deferred_init(self._provider(), "blk1234", "task", OrchestrationType.ASSIGN, None)
        (task,) = set(_deferred_init_tasks) - before
        await task

        args, kwargs = mock_persist.call_args
        assert args == ("blk1234", "failed")
        assert kwargs["kind"] == "waiting_user_answer"
        assert "not delivered" in kwargs["message"]
        # Alive and answerable: notified, not torn down.
        assert mock_notify.call_args.kwargs.get("delete_worker") is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("typed", [None, False, True], ids=["omitted", "False", "True"])
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service._persist_initial_delivery")
    @patch("cli_agent_orchestrator.services.terminal_service._persist_deferred_init_failure")
    async def test_surfacing_a_deferred_failure_settles_the_delivery_too(
        self, mock_persist_failure, mock_persist_delivery, mock_notify, typed
    ):
        from cli_agent_orchestrator.services.terminal_service import (
            _surface_deferred_init_failure,
        )

        mock_persist_failure.return_value = {"phase": "deferred_init", "kind": "task_not_started"}
        await _surface_deferred_init_failure(
            "fail1234",
            kind="task_not_started",
            message="never started",
            registry=None,
            delete_on_failure=True,
            **({} if typed is None else {"typed": typed}),
        )
        # ``typed`` reaches the row so restart recovery can word its notice (#882).
        mock_persist_delivery.assert_called_once_with(
            "fail1234",
            "failed",
            kind="task_not_started",
            message="never started",
            typed=bool(typed),
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._persist_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service._persist_initial_delivery")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.list_pending_initial_delivery_terminal_ids"
    )
    async def test_restart_sweep_settles_stranded_pending_rows_as_interrupted(
        self, mock_list, mock_persist_delivery, mock_meta, mock_persist_failure
    ):
        """A restart loses the in-memory task; the row must not stay pending forever."""
        from cli_agent_orchestrator.services import terminal_service

        mock_list.return_value = ["old1234", "live5678"]
        mock_persist_delivery.return_value = True
        mock_meta.return_value = {"deferred_init_failure": None}

        with patch.object(terminal_service, "_pending_initial_delivery", {"live5678"}):
            complete = await terminal_service.recover_interrupted_initial_deliveries()

        assert complete is True
        # The current-process delivery is left alone; the stranded one is settled.
        settled = [c.args[0] for c in mock_persist_delivery.call_args_list]
        assert settled == ["old1234"]
        assert mock_persist_delivery.call_args.args[1] == "failed"
        assert mock_persist_delivery.call_args.kwargs["kind"] == "interrupted"
        # The keys may have gone out before the restart, so the operator is told to look
        # at the terminal first, not to re-send blind and run the task twice (#882 item 3).
        message = mock_persist_delivery.call_args.kwargs["message"]
        assert "may already have reached the worker" in message
        assert "check the terminal before you re-send" in message
        mock_persist_failure.assert_called_once()
        assert mock_persist_failure.call_args.args == ("old1234",)
        assert mock_persist_failure.call_args.kwargs["kind"] == "interrupted_init"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._persist_deferred_init_failure")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service._persist_initial_delivery")
    @patch(
        "cli_agent_orchestrator.services.terminal_service.list_pending_initial_delivery_terminal_ids"
    )
    async def test_restart_sweep_keeps_an_existing_failure_marker(
        self, mock_list, mock_persist_delivery, mock_meta, mock_persist_failure
    ):
        from cli_agent_orchestrator.services import terminal_service

        mock_list.return_value = ["old1234"]
        mock_persist_delivery.return_value = True
        mock_meta.return_value = {
            "deferred_init_failure": {"phase": "deferred_init", "kind": "provider_init_error"}
        }
        with patch.object(terminal_service, "_pending_initial_delivery", set()):
            assert await terminal_service.recover_interrupted_initial_deliveries() is True
        mock_persist_failure.assert_not_called()

    def test_persist_helper_only_settles_a_pending_row(self):
        from cli_agent_orchestrator.services import terminal_service

        with patch.object(
            terminal_service, "update_terminal_initial_delivery", return_value=False
        ) as upd:
            assert (
                terminal_service._persist_initial_delivery("x", "failed", kind="k", message="m")
                is False
            )
        payload = upd.call_args.args[1]
        assert payload == {"state": "failed", "kind": "k", "message": "m"}
        assert upd.call_args.kwargs == {"only_if_pending": True}


class TestDispatchLatchDeclaredOnAProvider:
    """``assume_processing_on_dispatch`` declared on a provider, end to end.

    No shipped provider sets the flag, so the ``is True`` branch in
    ``dispatch_input`` was reachable only by calling the monitor directly, and
    that call is what every earlier test did (review of PR #998). Here a
    provider class declares it, ``dispatch_input`` reads it and arms the REAL
    monitor, and the turn's chunks then go through ``_process_chunk``: the
    optimistic latch is PROCESSING without a stamp, the mid-burst probe still
    runs (#814), and once it has seen the spinner it stops.
    """

    class _LatchingCodex(CodexProvider):
        assume_processing_on_dispatch = True

    @patch("cli_agent_orchestrator.services.status_monitor.get_server_settings")
    @patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    @patch("cli_agent_orchestrator.services.terminal_service.update_last_active")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    def test_declared_flag_reaches_the_monitor_and_the_probe_still_runs(
        self,
        mock_get_metadata,
        mock_tmux,
        mock_pm,
        mock_update,
        mock_memory_service,
        mock_sm_pm,
        mock_settings,
    ):
        from cli_agent_orchestrator.services.status_monitor import StatusMonitor
        from cli_agent_orchestrator.services.terminal_service import dispatch_input

        mock_memory_service.return_value.get_curated_memory_context.return_value = ""
        mock_get_metadata.return_value = {
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_tmux.supports_event_inbox.return_value = False
        mock_tmux.get_native_status.return_value = None  # tmux: no native status
        mock_settings.return_value = {"state_buffer_max": 32768}
        provider = self._LatchingCodex(
            terminal_id="t1", session_name="cao-session", window_name="developer-abcd"
        )
        assert provider.assume_processing_on_dispatch is True
        provider.probe_processing_from_screen = MagicMock(
            wraps=provider.probe_processing_from_screen
        )
        mock_pm.get_provider.return_value = provider
        mock_sm_pm.get_provider.return_value = provider

        sm = StatusMonitor()
        sm._loop = MagicMock()  # edge-debounced path, as in production
        sm._arm_quiesce_timer = lambda *a, **k: None
        sm._cancel_quiesce_handle = lambda *a, **k: None
        sm._detect_screen = lambda tid, prov: TerminalStatus.UNKNOWN  # torn rising edge
        sm._last_status["t1"] = TerminalStatus.COMPLETED  # the previous turn

        with patch("cli_agent_orchestrator.services.terminal_service.status_monitor", sm):
            dispatch_input("t1", "next task")

        # The declared flag took the ``is True`` branch: PROCESSING is published
        # at the send, as an optimistic latch with no evidence stamp.
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
        assert "t1" not in sm._processing_generation
        assert sm._dispatch_generation["t1"] == sm._capture_generation["t1"]

        sm._process_chunk("t1", "\x1b[H(torn frame)")  # rising edge: no evidence
        assert provider.probe_processing_from_screen.call_count == 0
        sm._process_chunk("t1", "\x1b[2J\x1b[H› next task\r\n• Working (1s • esc to interrupt)")
        assert provider.probe_processing_from_screen.call_count == 1  # #814: probed
        assert sm._processing_generation["t1"] > sm._dispatch_generation["t1"]
        sm._midburst_probe_at.pop("t1")  # > PYTE_MIDBURST_PROBE_S later
        sm._process_chunk("t1", "\x1b[H• Working (2s • esc to interrupt)")
        assert provider.probe_processing_from_screen.call_count == 1  # observed: skip
        assert sm._last_status["t1"] == TerminalStatus.PROCESSING
