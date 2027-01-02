"""Issue #1082: create_terminal writes one launch record per launch (also when
a terminal id is reused), a finalize failure never fails or alters a teardown,
target_kind is classified correctly (installed / ephemeral / workflow), and no
task text reaches the record. ``test_launch_uid.py`` covers when the record is
written and what a failed write does."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.services.terminal_service import create_terminal

# kiro_cli with the made-up profile "developer" stands in for any provider, so
# the Kiro agent-store check (#1074) is skipped and the double reports a passed
# identity check.
pytestmark = pytest.mark.usefixtures("isolated_memory_db", "kiro_agent_store_not_under_test")


def _patch_create_terminal_collaborators(test_fn):
    """Shared decorator stack for a successful create_terminal call, mirroring
    TestCreateTerminal in test_terminal_service_full.py. The ``db_create_terminal``
    mock writes the real terminal row and launch record (``_wire_common_mocks``)
    to the per-test DB of ``isolated_memory_db``."""
    decorators = [
        patch("cli_agent_orchestrator.services.terminal_service.delete_terminals_by_session"),
        patch("cli_agent_orchestrator.services.terminal_service.status_monitor"),
        patch("cli_agent_orchestrator.services.terminal_service.fifo_manager"),
        patch("cli_agent_orchestrator.services.terminal_service.FIFO_DIR"),
        patch("cli_agent_orchestrator.services.terminal_service.provider_manager"),
        patch("cli_agent_orchestrator.services.terminal_service.db_create_terminal"),
        patch("cli_agent_orchestrator.backends.registry._backend"),
        patch("cli_agent_orchestrator.services.terminal_service.generate_window_name"),
        patch("cli_agent_orchestrator.services.terminal_service.generate_session_name"),
        patch("cli_agent_orchestrator.services.terminal_service.generate_terminal_id"),
        patch("cli_agent_orchestrator.services.terminal_service.agent_profiles.load_agent_profile"),
    ]
    for decorator in reversed(decorators):
        test_fn = decorator(test_fn)
    return test_fn


def _wire_common_mocks(
    mock_load_profile,
    mock_gen_id,
    mock_gen_session,
    mock_gen_window,
    mock_tmux,
    mock_db_create,
    mock_provider_manager,
    mock_fifo_dir,
    *,
    profile=None,
):
    mock_gen_id.return_value = "test1234"
    mock_gen_session.return_value = "cao-session"
    mock_gen_window.return_value = "developer-abcd"
    mock_tmux.session_exists.return_value = False
    mock_load_profile.return_value = profile or AgentProfile(
        name="developer", description="Developer"
    )
    mock_provider = AsyncMock()
    mock_provider.initialize.return_value = True
    mock_provider.identity_verified = True
    mock_provider_manager.create_provider.return_value = mock_provider
    mock_fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")
    # The real row, with its launch record.
    mock_db_create.side_effect = _real_db_create_terminal


def _real_db_create_terminal(*args, **kwargs):
    from cli_agent_orchestrator.clients import database

    return database.create_terminal(*args, **kwargs)


class TestLaunchRecordOnCreate:
    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_installed_profile_gets_launch_record(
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
        from cli_agent_orchestrator.clients import database

        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )

        result = await create_terminal("kiro_cli", "developer", new_session=True)

        record = database.get_launch_record(result.id)
        assert record is not None
        assert record["session_name"] == "cao-session"
        assert record["provider"] == "kiro_cli"
        assert record["target_name"] == "developer"
        assert record["target_kind"] == "installed"
        assert record["ended_at"] is None

    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_the_launch_record_exists_before_a_synchronous_init(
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
        """Usage counts from the record's start, so requests made during init are not lost."""
        from cli_agent_orchestrator.clients import database

        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )
        at_init = []

        async def initialize(*args, **kwargs):
            at_init.append(database.get_launch_record(mock_gen_id.return_value))
            return True

        mock_provider_manager.create_provider.return_value.initialize.side_effect = initialize

        await create_terminal("kiro_cli", "developer", new_session=True)

        assert at_init[0] is not None

    @pytest.mark.parametrize("extra", [{}, {"stop_hook_workplace": "demo"}])
    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_the_stop_hook_reaches_the_provider_only_when_set(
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
        extra,
    ):
        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )

        await create_terminal("claude_code", "developer", new_session=True, **extra)

        sent = mock_provider_manager.create_provider.call_args.kwargs
        assert {k: v for k, v in sent.items() if k == "stop_hook_workplace"} == extra

    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_workflow_env_var_classifies_as_workflow(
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
        """Mutation guard: target_kind must come from CAO_WORKFLOW_RUN_ID presence,
        not merely from being an installed profile."""
        from cli_agent_orchestrator.clients import database

        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )

        result = await create_terminal(
            "kiro_cli",
            "developer",
            new_session=True,
            env_vars={"CAO_WORKFLOW_RUN_ID": "run-1", "CAO_WORKFLOW_STEP_ID": "step-1"},
        )

        record = database.get_launch_record(result.id)
        assert record["target_kind"] == "workflow"

    def test_classify_launch_target_kind_ephemeral(self):
        """Unit test of the classifier create_terminal calls (full ephemeral
        launch requires registry binding well beyond this issue's scope;
        see ``test_ephemeral_service.py`` for that flow)."""
        from cli_agent_orchestrator.services.terminal_service import (
            _classify_launch_target_kind,
        )
        from cli_agent_orchestrator.utils import agent_profiles

        assert (
            _classify_launch_target_kind(agent_profiles.ProfileSource.EPHEMERAL, None)
            == "ephemeral"
        )

    def test_classify_launch_target_kind_workflow_beats_ephemeral(self):
        """Mutation guard: the workflow signal must be checked FIRST -- a
        workflow-step terminal using an ephemeral profile is still 'workflow'."""
        from cli_agent_orchestrator.services.terminal_service import (
            _classify_launch_target_kind,
        )
        from cli_agent_orchestrator.utils import agent_profiles

        assert (
            _classify_launch_target_kind(
                agent_profiles.ProfileSource.EPHEMERAL, {"CAO_WORKFLOW_RUN_ID": "run-1"}
            )
            == "workflow"
        )

    def test_classify_launch_target_kind_installed_default(self):
        from cli_agent_orchestrator.services.terminal_service import (
            _classify_launch_target_kind,
        )
        from cli_agent_orchestrator.utils import agent_profiles

        assert (
            _classify_launch_target_kind(agent_profiles.ProfileSource.INSTALLED, None)
            == "installed"
        )
        assert (
            _classify_launch_target_kind(agent_profiles.ProfileSource.INSTALLED, {}) == "installed"
        )

    def test_an_unknown_target_kind_is_recorded_as_no_kind(self, caplog):
        """The create checks the classifier's result against LAUNCH_TARGET_KINDS.
        An unknown kind is logged and stored as no kind (None)."""
        import logging

        from cli_agent_orchestrator.services.terminal_service import _known_launch_target_kind

        with caplog.at_level(logging.WARNING):
            assert _known_launch_target_kind("not-a-real-kind") is None
            assert _known_launch_target_kind("workflow") == "workflow"

        assert [r.message for r in caplog.records if "not-a-real-kind" in r.message]


class TestLaunchRecordOnTeardown:
    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_delete_terminal_finalizes_launch_record(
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
        from cli_agent_orchestrator.clients import database

        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )
        result = await create_terminal("kiro_cli", "developer", new_session=True)

        assert database.delete_terminal(result.id, end_reason="deleted") is True

        record = database.get_launch_record(result.id)
        assert record is not None  # survives deletion of the terminal row
        assert record["ended_at"] is not None
        assert record["end_reason"] == "deleted"

    def test_finalize_failure_never_fails_delete_terminal(self):
        """AC: a recording failure must never fail or alter teardown.
        ``delete_terminal`` calls ``finalize_launch_records`` through its own
        ``_finalize_launch_records_best_effort`` wrapper (double-wrapped, same
        convention as ``_bind_decision_launch`` around ``bind_launch``) -- patch
        ``finalize_launch_records`` itself to raise, bypassing ITS internal
        try/except entirely, and confirm the outer wrapper still absorbs it so
        the terminal row delete reports success."""
        from cli_agent_orchestrator.clients import database

        with database.SessionLocal() as db:
            db.add(
                database.TerminalModel(
                    id="t-teardown",
                    tmux_session="s",
                    tmux_window="w",
                    provider="kiro_cli",
                )
            )
            db.commit()

        with patch.object(
            database, "finalize_launch_records", side_effect=RuntimeError("db is down")
        ):
            assert database.delete_terminal("t-teardown", end_reason="deleted") is True

        with database.SessionLocal() as db:
            assert db.query(database.TerminalModel).filter_by(id="t-teardown").first() is None

    def test_finalize_best_effort_wrapper_absorbs_exception(self):
        """Direct unit test of the defense-in-depth wrapper itself."""
        from cli_agent_orchestrator.clients import database

        with patch.object(
            database, "finalize_launch_records", side_effect=RuntimeError("db is down")
        ):
            database._finalize_launch_records_best_effort(["x"], "deleted")  # must not raise


class TestTeardownDuringCreate:
    """A teardown runs on a worker thread and does not wait for a create. The
    record exists as soon as the row does, so the teardown stamps its own reason."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider", ["claude_code", "codex"])
    @_patch_create_terminal_collaborators
    async def test_teardown_during_sync_init_finalizes_the_record(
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
        provider,
    ):
        """The window closes during ``initialize()``, which still returns True
        (e.g. Claude Code's input-ready check gives up on a failed capture)."""
        from cli_agent_orchestrator.clients import database

        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )
        provider_double = mock_provider_manager.create_provider.return_value
        torn_down = []

        async def initialize_while_torn_down():
            torn_down.append(database.delete_terminal("test1234", end_reason="deleted"))
            return True

        provider_double.initialize.side_effect = initialize_while_torn_down

        result = await create_terminal(provider, "developer", new_session=True)

        assert torn_down == [True]
        assert database.get_terminal_metadata(result.id) is None
        record = database.get_launch_record(result.id)
        assert record["provider"] == provider
        assert record["ended_at"] is not None
        assert record["end_reason"] == "deleted"


class TestReusedTerminalId:
    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_reused_id_gets_its_own_record_and_teardown(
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
        monkeypatch,
    ):
        """Surrogate-key test 1: ``generate_terminal_id`` repeats an id after
        the first terminal is torn down. Both launches are recorded, and the
        second teardown closes only the second record."""
        from datetime import datetime, timedelta, timezone

        from cli_agent_orchestrator.clients import database

        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )
        t0 = datetime(2026, 10, 1, tzinfo=timezone.utc)
        clock = {"now": t0}
        monkeypatch.setattr(database, "_utcnow", lambda: clock["now"])

        first = await create_terminal("kiro_cli", "developer", new_session=True, model="m-first")
        clock["now"] = t0 + timedelta(seconds=100)
        assert database.delete_terminal(first.id, end_reason="deleted") is True

        clock["now"] = t0 + timedelta(seconds=200)
        second = await create_terminal("kiro_cli", "developer", new_session=True, model="m-second")
        assert second.id == first.id  # the repeated id
        clock["now"] = t0 + timedelta(seconds=300)
        assert database.delete_terminal(second.id, end_reason="pane_closed") is True

        with database.SessionLocal() as db:
            rows = [
                database._launch_record_dict(r)
                for r in db.query(database.LaunchRecordModel)
                .filter_by(terminal_id=first.id)
                .order_by(database.LaunchRecordModel.id.asc())
            ]
        assert [r["launched_model"] for r in rows] == ["m-first", "m-second"]
        assert (rows[0]["ended_at"], rows[0]["end_reason"]) == (
            t0 + timedelta(seconds=100),
            "deleted",
        )
        assert (rows[1]["ended_at"], rows[1]["end_reason"]) == (
            t0 + timedelta(seconds=300),
            "pane_closed",
        )
        assert database.get_launch_record(first.id)["launched_model"] == "m-second"


class TestLaunchRecordPrivacy:
    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_task_text_never_reaches_either_table(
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
        """AC: a spy with a synthetic canary finds no prompt, brief, message
        or output in the record. The canary goes through the REAL create path
        in every free-text input a launch has: the initial message, the
        terminal description and metadata, an env value, and the profile's
        description and system prompt. Then both tables are dumped whole."""
        from cli_agent_orchestrator.clients import database
        from cli_agent_orchestrator.models.terminal import TerminalStatus
        from cli_agent_orchestrator.services import status_monitor
        from cli_agent_orchestrator.services.status_monitor import StatusMonitor

        canary = "synthetic-canary-7b4e02"
        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
            profile=AgentProfile(
                name="developer",
                description=f"profile {canary}",
                system_prompt=f"system {canary}",
            ),
        )

        result = await create_terminal(
            "claude_code",
            "developer",
            new_session=True,
            initial_message=f"do the task {canary}",
            description=f"desc {canary}",
            metadata={"note": canary},
            env_vars={"PROBE_VALUE": canary},
        )
        with patch("cli_agent_orchestrator.backends.registry.get_backend") as mock_get_backend:
            mock_get_backend.return_value.supports_event_inbox.return_value = False
            StatusMonitor()._apply_detection(result.id, TerminalStatus.PROCESSING)
        # On the event loop the transition is only queued: wait for the
        # writer thread (one FIFO worker) to finish everything queued so far.
        status_monitor._status_event_executor().submit(lambda: None).result(timeout=10)
        database.finalize_launch_records([result.id], "deleted")

        with database.SessionLocal() as db:
            records = db.query(database.LaunchRecordModel).all()
            events = db.query(database.LaunchStatusEventModel).all()
            dumped = [
                {c.name: getattr(row, c.name) for c in row.__table__.columns}
                for row in [*records, *events]
            ]
        # Count only this launch's event: another test's queued write can land late.
        assert len(records) == 1
        assert [e.terminal_id for e in events if e.terminal_id == result.id] == [result.id]
        for row in dumped:
            for column, value in row.items():
                assert canary not in str(value), f"canary leaked into {column!r}"


class TestClaudeCodeProviderSessionId:
    """Issue #1082: create_terminal generates and stores a fresh Claude Code
    session id, and never does so on a resumed launch."""

    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_fresh_claude_code_launch_generates_session_id(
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
        import uuid as uuid_mod

        from cli_agent_orchestrator.clients import database

        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )

        result = await create_terminal("claude_code", "developer", new_session=True)

        session_id = mock_provider_manager.create_provider.call_args.kwargs["session_id"]
        assert session_id is not None
        uuid_mod.UUID(session_id)  # well-formed uuid
        assert mock_provider_manager.create_provider.call_args.kwargs["resume_session_id"] is None
        assert database.get_launch_record(result.id)["provider_session_id"] == session_id

    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_resumed_claude_code_launch_never_generates_a_session_id(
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
        """AC: 'Given a resumed launch, then it still uses --resume, as today.'
        Mutation guard: session_id must stay None, not merely be ignored."""
        from cli_agent_orchestrator.clients import database

        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )

        result = await create_terminal(
            "claude_code",
            "developer",
            new_session=True,
            resume_session_id="11d55034-bb41-46ca-8686-59a9dbff16b5",
        )

        assert mock_provider_manager.create_provider.call_args.kwargs["session_id"] is None
        assert (
            mock_provider_manager.create_provider.call_args.kwargs["resume_session_id"]
            == "11d55034-bb41-46ca-8686-59a9dbff16b5"
        )
        assert (
            database.get_launch_record(result.id)["provider_session_id"]
            == "11d55034-bb41-46ca-8686-59a9dbff16b5"
        )

    @pytest.mark.asyncio
    @_patch_create_terminal_collaborators
    async def test_non_claude_code_provider_never_gets_a_session_id(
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
        """Mutation guard: the uuid generation is gated on provider == claude_code,
        not a bare 'resume_session_id is falsy' check."""
        from cli_agent_orchestrator.clients import database

        _wire_common_mocks(
            mock_load_profile,
            mock_gen_id,
            mock_gen_session,
            mock_gen_window,
            mock_tmux,
            mock_db_create,
            mock_provider_manager,
            mock_fifo_dir,
        )

        result = await create_terminal("kiro_cli", "developer", new_session=True)

        assert mock_provider_manager.create_provider.call_args.kwargs["session_id"] is None
        assert database.get_launch_record(result.id)["provider_session_id"] is None
