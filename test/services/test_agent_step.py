"""Tests for the shared agent-step substrate (issue #312, unit N0).

Mocks the terminal layer (create/send/wait/extract/delete) and asserts the
canonical sequence + the reliability contract: run_agent_step returns ONLY on
success and RAISES on every failure mode (RD-2.1) — it never returns a falsy
success.
"""

import asyncio
import contextlib
import tempfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator.backends.base import InputNotSentError
from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.models.terminal import (
    AgentStepResult,
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.services.agent_step import (
    StepExecutionError,
    _best_effort_teardown,
    run_agent_step,
)
from cli_agent_orchestrator.services.terminal_service import OutputMode

_MODULE = "cli_agent_orchestrator.services.agent_step"


def _fake_terminal(terminal_id="abc12345"):
    t = MagicMock()
    t.id = terminal_id
    return t


def _patch_terminal_layer(
    *,
    created_id="abc12345",
    ready=True,
    status_sequence=None,
    final_status=TerminalStatus.COMPLETED,
    output="the answer",
    get_wd_return=None,
    get_wd_side_effect=None,
):
    """Context-manager bundle patching the terminal layer for run_agent_step.

    ``ready`` is the bool the readiness ``wait_until_status`` returns (only
    consulted on the created-here path). The post-input completion wait polls
    ``status_monitor.get_status`` directly (issue #409): pass ``status_sequence``
    (a side_effect list of TerminalStatus values, one per poll) to script the
    completion loop, or rely on ``final_status`` as a constant return.
    """
    create = patch(
        f"{_MODULE}.terminal_service.create_terminal",
        new=AsyncMock(return_value=_fake_terminal(created_id)),
    )
    send = patch(f"{_MODULE}.terminal_service.send_input", return_value=True)
    delete = patch(f"{_MODULE}.terminal_service.delete_terminal", return_value=True)
    get_output = patch(f"{_MODULE}.terminal_service.get_output", return_value=output)
    exit_cli = patch(f"{_MODULE}.terminal_service.exit_terminal_cli", return_value=None)
    wait = patch(f"{_MODULE}.wait_until_status", new=AsyncMock(return_value=ready))
    if status_sequence is not None:
        status = patch(f"{_MODULE}.status_monitor.get_status", side_effect=list(status_sequence))
    else:
        status = patch(f"{_MODULE}.status_monitor.get_status", return_value=final_status)
    get_wd = patch(
        f"{_MODULE}.terminal_service.get_working_directory",
        return_value=get_wd_return,
        side_effect=get_wd_side_effect,
    )
    return create, send, delete, get_output, exit_cli, get_wd, wait, status


class TestHappyPath:
    def test_receipt_flag_is_sampled_once_before_reused_step(self, isolated_memory_db):
        from cli_agent_orchestrator.services import memory_write_receipt, settings_service

        memory_write_receipt.record_after_store("reuse99", "previous", "global", "created", None)
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch.object(
                settings_service, "is_memory_receipt_enabled", side_effect=[False, True]
            ) as flag,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            result = asyncio.run(
                run_agent_step("kiro_cli", "dev", "x", reuse_terminal_id="reuse99")
            )
        assert flag.call_count == 1
        assert result.memory_written is None

    def test_watermark_read_failure_preserves_step_and_teardown(self, isolated_memory_db, caplog):
        from cli_agent_orchestrator.services import memory_write_receipt, settings_service

        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send as send_input,
            delete as delete_terminal,
            get_output,
            exit_cli,
            wait,
            status,
            patch.object(settings_service, "is_memory_receipt_enabled", return_value=True),
            patch.object(memory_write_receipt, "latest_event_id", side_effect=OSError("locked")),
            patch(f"{_MODULE}.upsert_handoff_result") as persist,
        ):
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x", job_id="job-one"))
        assert result.memory_receipt_error == "memory_receipt_unavailable"
        send_input.assert_called_once()
        delete_terminal.assert_called_once()
        assert persist.call_args.kwargs["memory_receipt_error"] == "memory_receipt_unavailable"
        assert "memory receipt watermark unavailable for abc12345: oserror" in caplog.text.lower()

    def test_reuse_with_two_earlier_writes_reports_only_second_step(self, isolated_memory_db):
        from cli_agent_orchestrator.services import memory_write_receipt, settings_service

        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        writes = iter((("earlier-one", "earlier-two"), ("current",)))

        def write_during_step(*args, **kwargs):
            for key in next(writes):
                memory_write_receipt.record_after_store("reuse99", key, "global", "created", None)
            return True

        with (
            create,
            send as send_input,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch.object(settings_service, "is_memory_receipt_enabled", return_value=True),
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            send_input.side_effect = write_during_step
            first = asyncio.run(run_agent_step("kiro_cli", "dev", "x", reuse_terminal_id="reuse99"))
            second = asyncio.run(
                run_agent_step("kiro_cli", "dev", "y", reuse_terminal_id="reuse99")
            )
        assert [item["key"] for item in first.memory_written] == ["earlier-one", "earlier-two"]
        assert [item["key"] for item in second.memory_written] == ["current"]

    def test_receipt_is_per_step_and_persisted_before_teardown(self, isolated_memory_db):
        from cli_agent_orchestrator.services import memory_write_receipt, settings_service

        worker_id = "abc12345"
        memory_write_receipt.record_after_store(worker_id, "previous", "global", "created", None)
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()

        def write_during_step(*args, **kwargs):
            memory_write_receipt.record_after_store(worker_id, "current", "global", "created", None)
            return True

        with (
            create,
            send as send_input,
            delete as delete_terminal,
            get_output,
            exit_cli,
            wait,
            status,
            patch.object(settings_service, "is_memory_receipt_enabled", return_value=True),
            patch(f"{_MODULE}.upsert_handoff_result") as persist,
        ):
            send_input.side_effect = write_during_step
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x", job_id="job-one"))

        assert result.memory_written == [{"key": "current", "scope": "global", "op": "created"}]
        assert persist.call_args.kwargs["memory_written"] == result.memory_written
        delete_terminal.assert_called_once()

    def test_receipt_watermark_is_read_off_event_loop(self, isolated_memory_db):
        from cli_agent_orchestrator.services import settings_service

        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch.object(settings_service, "is_memory_receipt_enabled", return_value=True),
            patch(f"{_MODULE}.asyncio.to_thread", wraps=asyncio.to_thread) as to_thread,
        ):
            asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert any(
            getattr(call.args[0], "__name__", "") == "read_watermark"
            for call in to_thread.call_args_list
        )

    def test_receipt_read_failure_does_not_lose_handoff(self, isolated_memory_db):
        from cli_agent_orchestrator.services import memory_write_receipt, settings_service

        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send,
            delete as delete_terminal,
            get_output,
            exit_cli,
            wait,
            status,
            patch.object(settings_service, "is_memory_receipt_enabled", return_value=True),
            patch.object(memory_write_receipt, "read_receipt", side_effect=OSError("locked")),
            patch(f"{_MODULE}.upsert_handoff_result") as persist,
        ):
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x", job_id="job-one"))

        assert result.memory_written is None
        assert result.memory_receipt_error == "memory_receipt_unavailable"
        assert persist.call_args.kwargs["memory_receipt_error"] == "memory_receipt_unavailable"
        persist.assert_called_once()
        delete_terminal.assert_called_once()

    def test_reused_terminal_receipt_is_only_current_step(self, isolated_memory_db):
        from cli_agent_orchestrator.services import memory_write_receipt, settings_service

        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        writes = iter(("first-step", "second-step"))

        def write_during_step(*args, **kwargs):
            memory_write_receipt.record_after_store(
                "reuse99", next(writes), "global", "created", None
            )
            return True

        with (
            create,
            send as send_input,
            delete as delete_terminal,
            get_output,
            exit_cli,
            wait,
            status,
            patch.object(settings_service, "is_memory_receipt_enabled", return_value=True),
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            send_input.side_effect = write_during_step
            first = asyncio.run(run_agent_step("kiro_cli", "dev", "x", reuse_terminal_id="reuse99"))
            second = asyncio.run(
                run_agent_step("kiro_cli", "dev", "y", reuse_terminal_id="reuse99")
            )

        assert [item["key"] for item in first.memory_written] == ["first-step"]
        assert [item["key"] for item in second.memory_written] == ["second-step"]
        delete_terminal.assert_not_called()

    def test_restart_memory_mismatch_refuses_before_create(self):
        from cli_agent_orchestrator.services.frozen_run_memory import MemoryChangedError

        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create as mocked_create,
            send,
            delete,
            get_output,
            exit_cli,
            get_wd,
            wait,
            status,
            patch(f"{_MODULE}.launch_guard.check"),
            patch(
                f"{_MODULE}.frozen_run_memory.check_before_create",
                side_effect=MemoryChangedError("Run admission memory changed after restart"),
            ),
            pytest.raises(StepExecutionError, match="memory changed"),
        ):
            asyncio.run(
                run_agent_step(
                    "kiro_cli", "dev", "task", env_vars={"CAO_WORKFLOW_RUN_ID": "script"}
                )
            )
        mocked_create.assert_not_awaited()

    def test_memory_mismatch_never_writes_spawn_edge(self, isolated_memory_db):
        from cli_agent_orchestrator.clients import database
        from cli_agent_orchestrator.clients.database import SpawnEdgeInput
        from cli_agent_orchestrator.services.frozen_run_memory import MemoryChangedError

        async def create_with_spawn_edge(*args, **kwargs):
            assert kwargs["spawn_primitive"] == "workflow_step"
            assert kwargs["lineage_run_id"] == "script"
            database.create_launch_record(
                terminal_id="unexpected-edge",
                session_name="session",
                provider="kiro_cli",
                target_name="dev",
                target_kind="installed",
                launched_model=None,
                model_honored=None,
                spawn_edge=SpawnEdgeInput(
                    "workflow_step",
                    "root",
                    None,
                    None,
                    "workflow",
                    "script",
                    "a" * 32,
                    "b" * 16,
                    None,
                ),
            )
            return _fake_terminal("unexpected-edge")

        with (
            patch(
                f"{_MODULE}.terminal_service.create_terminal",
                new=AsyncMock(side_effect=create_with_spawn_edge),
            ) as create,
            patch(f"{_MODULE}.launch_guard.check"),
            patch(
                f"{_MODULE}.frozen_run_memory.check_before_create",
                side_effect=MemoryChangedError("Run admission memory changed after restart"),
            ),
            pytest.raises(StepExecutionError, match="memory changed"),
        ):
            asyncio.run(
                run_agent_step(
                    "kiro_cli",
                    "dev",
                    "task",
                    env_vars={"CAO_WORKFLOW_RUN_ID": "script"},
                    spawn_primitive="workflow_step",
                    lineage_run_id="script",
                )
            )
        assert database.list_spawn_edges() == []
        create.assert_not_awaited()

    def test_an_empty_frozen_block_is_passed_to_suppress_live_memory(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send as m_send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(f"{_MODULE}.frozen_run_memory.frozen_memory_for", return_value=""),
        ):
            asyncio.run(
                run_agent_step(
                    "kiro_cli",
                    "dev",
                    "x",
                    env_vars={"CAO_WORKFLOW_RUN_ID": "run-frozen"},
                )
            )

        m_send.assert_called_once_with("abc12345", "x", frozen_memory="", is_task=True)

    def test_frozen_memory_resolution_is_offloaded_from_the_event_loop(self):
        """A polling frozen-memory resolver must leave the server loop schedulable."""
        block = "<cao-memory>frozen</cao-memory>"
        resolution_started = threading.Event()
        resolution_finished = threading.Event()
        release_resolution = threading.Event()
        resolver_thread_ids = []

        async def _run():
            event_loop_thread_id = threading.get_ident()
            sentinel_ran = asyncio.Event()

            def _resolve(run_id, terminal_id, prompt):
                resolver_thread_ids.append(threading.get_ident())
                resolution_started.set()
                release_resolution.wait(timeout=1)
                resolution_finished.set()
                return block

            async def _sentinel():
                sentinel_ran.set()

            create, send, delete, get_output, exit_cli, get_wd, wait, status = (
                _patch_terminal_layer()
            )
            with (
                create,
                send as m_send,
                delete,
                get_output,
                exit_cli,
                wait,
                status,
                patch(
                    f"{_MODULE}.frozen_run_memory.frozen_memory_for",
                    side_effect=_resolve,
                ),
            ):
                step = asyncio.create_task(
                    run_agent_step(
                        "kiro_cli",
                        "dev",
                        "x",
                        env_vars={"CAO_WORKFLOW_RUN_ID": "run-frozen"},
                    )
                )
                await asyncio.to_thread(resolution_started.wait)
                asyncio.create_task(_sentinel())
                await asyncio.sleep(0)
                assert sentinel_ran.is_set()
                assert not resolution_finished.is_set()
                release_resolution.set()
                await step

            m_send.assert_called_once_with("abc12345", "x", frozen_memory=block, is_task=True)
            return event_loop_thread_id

        event_loop_thread_id = asyncio.run(_run())
        assert len(resolver_thread_ids) == 1
        assert resolver_thread_ids[0] != event_loop_thread_id

    def test_create_per_call_runs_full_sequence_and_tears_down(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create as m_create,
            send as m_send,
            delete as m_delete,
            get_output as m_out,
            exit_cli as m_exit,
            wait,
            status,
        ):
            result = asyncio.run(
                run_agent_step(
                    "kiro_cli", "developer", "do the task", description="Review implementation"
                )
            )

        assert isinstance(result, AgentStepResult)
        assert result.terminal_id == "abc12345"
        assert result.last_message == "the answer"
        assert result.status == TerminalStatus.COMPLETED
        # Canonical sequence: created, prompt sent, output extracted in LAST mode.
        m_create.assert_awaited_once()
        assert m_create.call_args.kwargs["description"] == "Review implementation"
        m_send.assert_called_once_with("abc12345", "do the task", is_task=True)
        m_out.assert_called_once_with("abc12345", OutputMode.LAST)
        # Created-here + teardown default -> graceful exit THEN delete.
        m_exit.assert_called_once_with("abc12345")
        m_delete.assert_called_once_with("abc12345", registry=None, end_reason="deleted")

    def test_teardown_false_skips_delete(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send,
            delete as m_delete,
            get_output,
            exit_cli as m_exit,
            wait,
            status,
        ):
            asyncio.run(run_agent_step("kiro_cli", "dev", "x", teardown=False))
        m_delete.assert_not_called()
        m_exit.assert_not_called()

    def test_reuse_terminal_skips_create_and_delete(self):
        # Reuse: no readiness wait, no create/delete; completion polls COMPLETED.
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create as m_create,
            send as m_send,
            delete as m_delete,
            get_output,
            exit_cli as m_exit,
            wait,
            status,
            patch(f"{_MODULE}.terminal_service.update_description") as update_description,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            result = asyncio.run(
                run_agent_step(
                    "kiro_cli",
                    "dev",
                    "x",
                    reuse_terminal_id="reuse99",
                    description="Do not overwrite",
                )
            )
        assert result.terminal_id == "reuse99"
        m_create.assert_not_awaited()
        update_description.assert_not_called()
        m_delete.assert_not_called()
        # A reused terminal is owned by the caller — no graceful exit either.
        m_exit.assert_not_called()
        m_send.assert_called_once_with("reuse99", "x", is_task=True)

    @pytest.mark.parametrize("engine", [KiroEngine.V2, "v2"])
    def test_reuse_matching_explicit_v2(self, engine):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create as m_create,
            send as m_send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            result = asyncio.run(
                run_agent_step(
                    "kiro_cli",
                    "dev",
                    "x",
                    reuse_terminal_id="reuse99",
                    engine=engine,
                )
            )

        assert result.terminal_id == "reuse99"
        m_create.assert_not_awaited()
        m_send.assert_called_once_with("reuse99", "x", is_task=True)

    def test_reuse_with_kas_against_a_v2_terminal_is_a_mismatch_before_send(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create as m_create,
            send as m_send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
            pytest.raises(ValueError, match="requested 'v3', persisted 'v2'"),
        ):
            asyncio.run(
                run_agent_step(
                    "kiro_cli",
                    "dev",
                    "x",
                    reuse_terminal_id="reuse99",
                    engine=KiroEngine.KAS,
                )
            )

        m_create.assert_not_awaited()
        m_send.assert_not_called()

    def test_reuse_rejects_engine_for_non_kiro_terminal_before_send(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send as m_send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "codex", "engine": None},
            ),
            pytest.raises(ValueError, match="only valid for provider 'kiro_cli'"),
        ):
            asyncio.run(
                run_agent_step(
                    "codex",
                    "dev",
                    "x",
                    reuse_terminal_id="reuse99",
                    engine=KiroEngine.V2,
                )
            )

        m_send.assert_not_called()

    def test_reuse_rejects_provider_mismatch_before_send(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send as m_send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "codex", "engine": None},
            ),
            pytest.raises(ValueError, match="Provider mismatch"),
        ):
            asyncio.run(run_agent_step("kiro_cli", "dev", "x", reuse_terminal_id="reuse99"))

        m_send.assert_not_called()

    def test_working_directory_forwarded_to_create(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with create as m_create, send, delete, get_output, exit_cli, wait, status:
            asyncio.run(run_agent_step("kiro_cli", "dev", "x", working_directory="/tmp/wd"))
        assert m_create.await_args.kwargs["working_directory"] == "/tmp/wd"

    def test_model_forwarded_to_create(self):
        """handoff's own `model` parameter reaches terminal_service.create_terminal
        for a freshly created terminal."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with create as m_create, send, delete, get_output, exit_cli, wait, status:
            asyncio.run(run_agent_step("kiro_cli", "dev", "x", model="fable-5"))
        assert m_create.await_args.kwargs["model"] == "fable-5"

    def test_omitted_model_forwards_none_to_create(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with create as m_create, send, delete, get_output, exit_cli, wait, status:
            asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert m_create.await_args.kwargs["model"] is None

    def test_reused_terminal_never_passes_model_to_create(self):
        """Reusing a terminal skips create_terminal entirely -- model has
        nothing to apply to and must not be silently expected to retarget an
        already-running provider."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create as m_create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            asyncio.run(
                run_agent_step("kiro_cli", "dev", "x", reuse_terminal_id="reuse99", model="fable-5")
            )
        m_create.assert_not_awaited()

    def test_no_session_name_creates_new_session(self):
        """Regression: session_name=None must create a NEW tmux session
        (new_session=True). Otherwise create_terminal auto-generates a name and
        then fails with 'Session not found' because it tries to add a window to
        a session that does not exist yet."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with create as m_create, send, delete, get_output, exit_cli, wait, status:
            asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert m_create.await_args.kwargs["new_session"] is True
        assert m_create.await_args.kwargs["session_name"] is None

    def test_session_name_adds_to_existing_session(self):
        """A supplied session_name adds a window to that EXISTING session
        (new_session=False) — the handoff same-session path."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with create as m_create, send, delete, get_output, exit_cli, wait, status:
            asyncio.run(run_agent_step("kiro_cli", "dev", "x", session_name="cao-sup"))
        assert m_create.await_args.kwargs["new_session"] is False
        assert m_create.await_args.kwargs["session_name"] == "cao-sup"

    def test_caller_id_and_allowed_tools_forwarded_to_create(self):
        """caller_id (#284 callback routing) and inherited allowed_tools must
        reach create_terminal for handoff workers."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create as m_create,
            send,
            delete,
            get_output,
            exit_cli,
            get_wd,
            wait,
            status,
        ):
            asyncio.run(
                run_agent_step(
                    "kiro_cli",
                    "dev",
                    "x",
                    session_name="cao-sup",
                    caller_id="sup-123",
                    allowed_tools=["fs_read", "fs_write"],
                )
            )
        assert m_create.await_args.kwargs["caller_id"] == "sup-123"
        assert m_create.await_args.kwargs["allowed_tools"] == ["fs_read", "fs_write"]

    def test_registry_threaded_to_delete_on_teardown(self):
        """The plugin registry passed to run_agent_step must reach delete_terminal
        so post_kill_terminal hooks dispatch (parity with the DELETE endpoint)."""
        from cli_agent_orchestrator.plugins import PluginRegistry

        sentinel = PluginRegistry()
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with create, send, delete as m_delete, get_output, exit_cli, wait, status:
            asyncio.run(run_agent_step("kiro_cli", "dev", "x", registry=sentinel))
        m_delete.assert_called_once_with("abc12345", registry=sentinel, end_reason="deleted")

    def test_explicit_wd_wins_over_caller_inheritance(self):
        """An explicit working_directory takes precedence even when caller_id
        is present — the inheritance path must not overwrite it."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create as m_create,
            send,
            delete,
            get_output,
            exit_cli,
            get_wd as m_get_wd,
            wait,
            status,
        ):
            asyncio.run(
                run_agent_step(
                    "kiro_cli",
                    "dev",
                    "x",
                    working_directory="/explicit/wd",
                    caller_id="sup-123",
                )
            )
        assert m_create.await_args.kwargs["working_directory"] == "/explicit/wd"
        m_get_wd.assert_not_called()

    def test_no_caller_id_skips_wd_inheritance(self):
        """Without caller_id the inheritance path is skipped entirely — no
        get_working_directory call, no mutation of working_directory."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create as m_create,
            send,
            delete,
            get_output,
            exit_cli,
            get_wd as m_get_wd,
            wait,
            status,
        ):
            asyncio.run(run_agent_step("kiro_cli", "dev", "x", working_directory=None))
        assert m_create.await_args.kwargs["working_directory"] is None
        m_get_wd.assert_not_called()

    def test_wd_inherited_from_caller(self):
        """When working_directory is None and caller_id is set, run_agent_step
        resolves CWD from the caller's terminal and forwards it to create_terminal."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            get_wd_return="/projects/my-app"
        )
        with (
            create as m_create,
            send,
            delete,
            get_output,
            exit_cli,
            get_wd,
            wait,
            status,
        ):
            asyncio.run(
                run_agent_step(
                    "kiro_cli",
                    "dev",
                    "x",
                    working_directory=None,
                    caller_id="sup-123",
                )
            )
        assert m_create.await_args.kwargs["working_directory"] == "/projects/my-app"

    def test_wd_inheritance_failure_falls_back(self):
        """A failure resolving the caller CWD is best-effort — the step must
        still succeed with working_directory=None (server default)."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            get_wd_side_effect=ValueError("pane not found")
        )
        with (
            create as m_create,
            send,
            delete,
            get_output,
            exit_cli,
            get_wd,
            wait,
            status,
        ):
            result = asyncio.run(
                run_agent_step(
                    "kiro_cli",
                    "dev",
                    "x",
                    working_directory=None,
                    caller_id="sup-123",
                )
            )
        assert m_create.await_args.kwargs["working_directory"] is None
        assert result.status == TerminalStatus.COMPLETED


class TestFailureRaises:
    def test_completion_timeout_raises(self):
        """A terminal that never settles (stays PROCESSING) must RAISE a timeout,
        never return a falsy success (the key reliability contract, RD-2.1)."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.PROCESSING,  # never reaches a done signal
        )
        with create, send, delete, get_output, exit_cli, wait, status:
            with pytest.raises(StepExecutionError, match="did not complete") as exc_info:
                # timeout=0 so the poll loop hits its deadline on the first pass.
                asyncio.run(run_agent_step("kiro_cli", "dev", "x", timeout=0))
        # Timeout (ran long), with the live terminal carried structurally.
        assert exc_info.value.kind == "timeout"
        assert exc_info.value.terminal_id == "abc12345"

    def test_readiness_timeout_raises(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            ready=False,  # readiness times out before any input
        )
        with create, send as m_send, delete, get_output, exit_cli, wait, status:
            with pytest.raises(StepExecutionError, match="ready status") as exc_info:
                asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        # Fail-fast: no prompt sent if the terminal never became ready.
        m_send.assert_not_called()
        assert exc_info.value.kind == "timeout"
        assert exc_info.value.terminal_id == "abc12345"

    def test_error_end_state_raises_with_error_kind(self):
        """A terminal at ERROR during the completion poll -> kind='error' (worker
        CRASHED), distinct from a plain timeout, with terminal_id."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.ERROR,
        )
        with create, send, delete, get_output, exit_cli, wait, status:
            with pytest.raises(StepExecutionError, match="ERROR status") as exc_info:
                asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert exc_info.value.kind == "error"
        assert exc_info.value.terminal_id == "abc12345"

    def test_error_mid_poll_stops_before_output(self):
        """An ERROR observed during the completion poll must raise (kind='error')
        and must NOT extract output — a crashed step is never a success."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.ERROR,
        )
        with create, send, delete, get_output as m_out, exit_cli, wait, status:
            with pytest.raises(StepExecutionError, match="ERROR status") as exc_info:
                asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        # No output extraction once ERROR is detected.
        m_out.assert_not_called()
        assert exc_info.value.kind == "error"

    def test_create_failure_propagates(self):
        """A terminal-create failure is surfaced (ValueError), never swallowed."""
        create = patch(
            f"{_MODULE}.terminal_service.create_terminal",
            new=AsyncMock(side_effect=ValueError("session not found")),
        )
        with create:
            with pytest.raises(ValueError, match="session not found"):
                asyncio.run(run_agent_step("kiro_cli", "dev", "x"))


class TestTeardownOutcome:
    """Issue #1203: the step result says whether run_agent_step deleted the worker."""

    def test_best_effort_teardown_returns_true_when_delete_succeeds(self):
        with (
            patch(f"{_MODULE}.terminal_service.exit_terminal_cli", return_value=None),
            patch(f"{_MODULE}.terminal_service.delete_terminal", return_value=True),
        ):
            assert asyncio.run(_best_effort_teardown("abc12345", None)) is True

    def test_best_effort_teardown_returns_false_when_delete_is_deferred(self):
        """delete_terminal returns False (no raise) when cleanup is deferred and the
        row is retained for a retry. The terminal is not gone, so not torn down."""
        with (
            patch(f"{_MODULE}.terminal_service.exit_terminal_cli", return_value=None),
            patch(f"{_MODULE}.terminal_service.delete_terminal", return_value=False),
        ):
            assert asyncio.run(_best_effort_teardown("abc12345", None)) is False

    def test_best_effort_teardown_returns_false_when_delete_raises(self):
        with (
            patch(f"{_MODULE}.terminal_service.exit_terminal_cli", return_value=None),
            patch(
                f"{_MODULE}.terminal_service.delete_terminal",
                side_effect=RuntimeError("tmux gone"),
            ),
        ):
            assert asyncio.run(_best_effort_teardown("abc12345", None)) is False

    def test_step_that_deletes_its_terminal_reports_torn_down(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with create, send, delete, get_output, exit_cli, wait, status:
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert result.torn_down is True

    def test_failed_delete_after_successful_step_reports_not_torn_down(self):
        create, send, _delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        delete = patch(
            f"{_MODULE}.terminal_service.delete_terminal",
            side_effect=Exception("kill failed"),
        )
        with create, send, delete, get_output, exit_cli, wait, status:
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert result.status == TerminalStatus.COMPLETED
        assert result.torn_down is False

    def test_teardown_disabled_reports_not_torn_down(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with create, send, delete as m_delete, get_output, exit_cli, wait, status:
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x", teardown=False))
        m_delete.assert_not_called()
        assert result.torn_down is False

    def test_reused_terminal_reports_not_torn_down(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.COMPLETED,
        )
        with (
            create,
            send,
            delete as m_delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            result = asyncio.run(
                run_agent_step("kiro_cli", "dev", "x", reuse_terminal_id="reuse99")
            )
        m_delete.assert_not_called()
        assert result.torn_down is False


class TestTimeoutAndErrorKeepWorker:
    """Issue #1203: a worker that timed out or errored is left alive, and its output
    is not persisted. Pins existing behavior that the handoff messages now describe."""

    @pytest.mark.parametrize(
        "final_status,kind",
        [(TerminalStatus.PROCESSING, "timeout"), (TerminalStatus.ERROR, "error")],
    )
    def test_worker_is_not_torn_down_and_nothing_is_persisted(self, final_status, kind):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=final_status,
        )
        with (
            create,
            send,
            delete as m_delete,
            get_output,
            exit_cli as m_exit,
            wait,
            status,
            patch(f"{_MODULE}.upsert_handoff_result") as m_upsert,
        ):
            with pytest.raises(StepExecutionError) as exc_info:
                asyncio.run(
                    run_agent_step("kiro_cli", "dev", "x", timeout=0, job_id="cafe1234" * 4)
                )
        assert exc_info.value.kind == kind
        assert exc_info.value.terminal_id == "abc12345"
        m_delete.assert_not_called()
        m_exit.assert_not_called()
        m_upsert.assert_not_called()


class TestDurablePersistenceBeforeTeardown:
    """Issue #447 / PR #453 review finding 2: the durable result must be
    written BEFORE teardown, not after run_agent_step returns — a crash
    during teardown must not be able to lose an already-extracted result."""

    def test_job_id_persists_completed_before_delete(self):
        """upsert_handoff_result must be called, and its call must be
        observed to happen strictly before delete_terminal — proving the
        ordering, not just that both happened."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        order = []
        upsert = patch(
            f"{_MODULE}.upsert_handoff_result",
            side_effect=lambda *a, **kw: order.append(("upsert", a, kw)),
        )
        with (
            create,
            send,
            delete as m_delete,
            get_output,
            exit_cli,
            get_wd,
            wait,
            status,
            upsert,
        ):
            m_delete.side_effect = lambda *a, **kw: order.append(("delete", a, kw))
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x", job_id="cafe1234" * 4))

        assert result.status == TerminalStatus.COMPLETED
        assert [step for step, _, _ in order] == ["upsert", "delete"]
        upsert_call = order[0]
        assert upsert_call[1][0] == "cafe1234" * 4
        assert upsert_call[1][1] == "completed"
        assert upsert_call[2]["terminal_id"] == "abc12345"
        assert upsert_call[2]["last_message"] == "the answer"

    def test_no_job_id_skips_persistence(self):
        """Without job_id (e.g. the run engine's in-process caller), no
        persistence call is made — behavior unchanged from before #447."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            get_wd,
            wait,
            status,
            patch(f"{_MODULE}.upsert_handoff_result") as m_upsert,
        ):
            asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        m_upsert.assert_not_called()

    def test_persistence_failure_does_not_fail_successful_step(self):
        """A DB write failure during the pre-teardown persist must be logged,
        not raised — the step already succeeded and must still return."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with (
            create,
            send,
            delete as m_delete,
            get_output,
            exit_cli,
            get_wd,
            wait,
            status,
            patch(f"{_MODULE}.upsert_handoff_result", side_effect=Exception("db boom")),
        ):
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x", job_id="a" * 32))
        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == "the answer"
        # Teardown must still proceed after a persistence failure.
        m_delete.assert_called_once()


class TestTeardownIsBestEffort:
    def test_teardown_failure_does_not_fail_successful_step(self):
        """A delete failure after a successful step is logged, not raised — the
        work is done and captured."""
        create, send, _delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        delete = patch(
            f"{_MODULE}.terminal_service.delete_terminal",
            side_effect=Exception("kill failed"),
        )
        with create, send, delete, get_output, exit_cli, wait, status:
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == "the answer"

    def test_graceful_exit_failure_does_not_fail_step_and_still_deletes(self):
        """A failure sending the graceful exit must be logged, not raised, and
        must NOT prevent the subsequent delete (best-effort exit-then-delete)."""
        create, send, delete, get_output, _exit, get_wd, wait, status = _patch_terminal_layer()
        exit_cli = patch(
            f"{_MODULE}.terminal_service.exit_terminal_cli",
            side_effect=Exception("exit boom"),
        )
        with create, send, delete as m_delete, get_output, exit_cli, wait, status:
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert result.status == TerminalStatus.COMPLETED
        # Exit failed but delete still ran.
        m_delete.assert_called_once_with("abc12345", registry=None, end_reason="deleted")

    def test_on_step_terminal_ready_callback_failure_does_not_fail_step(self):
        """F9(b): a raising ``on_step_terminal_ready`` callback (BR-31 sweep
        bookkeeping + issue #583's durable RUNNING row) must never propagate into
        ``run_agent_step`` — it is best-effort, logged and swallowed, and the step
        still completes.

        Renamed from ``on_terminal_created`` by issue #583's ``settlement-rewire``:
        the hook now fires on the terminal-REUSE path too, which made the old name
        false, and it now carries a second argument (the call fingerprint).
        """
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()

        def _boom_callback(terminal_id, call_fingerprint):
            raise RuntimeError("sweep bookkeeping boom")

        with create, send, delete, get_output, exit_cli, wait, status:
            result = asyncio.run(
                run_agent_step("kiro_cli", "dev", "x", on_step_terminal_ready=_boom_callback)
            )
        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == "the answer"


class TestIdleCompletionSignal:
    """#409a: a post-input IDLE (after the agent worked) resolves as done, so a
    provider that settles IDLE instead of emitting COMPLETED no longer hangs."""

    def test_idle_after_working_resolves_as_completed(self):
        """codex-style: PROCESSING (working) then stable IDLE -> COMPLETED,
        not a hang. The step must extract output and succeed."""
        # readiness IDLE is NOT part of this sequence — the readiness wait is the
        # patched wait_until_status(True); get_status is only the completion poll.
        seq = [
            TerminalStatus.PROCESSING,  # observed working
            TerminalStatus.IDLE,  # 1st idle
            TerminalStatus.IDLE,  # 2nd idle
            TerminalStatus.IDLE,  # 3rd idle -> stable -> done
        ]
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            status_sequence=seq,
        )
        with create, send, delete, get_output as m_out, exit_cli, wait, status:
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == "the answer"
        m_out.assert_called_once_with("abc12345", OutputMode.LAST)

    def test_completed_marker_still_resolves_immediately(self):
        """A COMPLETED marker resolves on the first poll (no observed-working
        gate needed) — the original completion signal is preserved."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.COMPLETED,
        )
        with create, send, delete, get_output, exit_cli, wait, status:
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert result.status == TerminalStatus.COMPLETED

    def test_idle_before_any_work_does_not_resolve_early(self):
        """A bare IDLE with NO prior working state is the pre-pickup window, not
        done: it must NOT resolve. Here IDLE persists but the agent was never
        observed working, so the wait times out rather than returning empty."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.IDLE,  # idle forever, never worked
        )
        with create, send, delete, get_output, exit_cli, wait, status:
            with pytest.raises(StepExecutionError, match="did not complete") as exc_info:
                asyncio.run(run_agent_step("kiro_cli", "dev", "x", timeout=0))
        assert exc_info.value.kind == "timeout"

    def test_error_still_raises_even_after_working(self):
        """ERROR during the poll still raises kind='error' (not masked by the new
        IDLE path) even once the agent had been observed working."""
        seq = [TerminalStatus.PROCESSING, TerminalStatus.ERROR]
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            status_sequence=seq,
        )
        with create, send, delete, get_output, exit_cli, wait, status:
            with pytest.raises(StepExecutionError, match="ERROR status") as exc_info:
                asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        assert exc_info.value.kind == "error"

    def test_completion_poll_dispatches_get_status_via_to_thread(self):
        """#558: status_monitor.get_status() can shell out to a real tmux capture-pane
        subprocess (the stale-PROCESSING fallback); calling it inline in
        _wait_for_completion's poll loop would fork tmux ON the event loop every poll.
        Pin the asyncio.to_thread wrapping directly -- every other test here mocks
        status_monitor.get_status itself, which cannot see HOW it was called, so a
        regression back to a bare synchronous call would stay green."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.COMPLETED,
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(f"{_MODULE}.asyncio.to_thread", wraps=asyncio.to_thread) as mock_to_thread,
        ):
            from cli_agent_orchestrator.services.agent_step import status_monitor

            asyncio.run(run_agent_step("kiro_cli", "dev", "x"))

            # Captured while still inside the patch context -- status_monitor.get_status
            # is the active mock here (patched by `status` above); comparing against it
            # after the patches unwind would compare against the restored, unpatched
            # method instead.
            get_status_calls = [
                c for c in mock_to_thread.call_args_list if c.args[0] == status_monitor.get_status
            ]
        assert get_status_calls, "status_monitor.get_status was never dispatched via to_thread"
        assert all(c.args[1] == "abc12345" for c in get_status_calls)


class TestPromptDeliveryVerification:
    """#562: a prompt dropped at send (worker idle, never picked up) is
    re-delivered via the shared confirm/redeliver helper instead of letting
    the worker sit unprompted for the whole step budget."""

    @pytest.mark.parametrize("failure", [TimeoutError("no response"), OSError("broken pipe")])
    def test_uncertain_send_identifies_the_live_worker(self, failure):
        """Preserve refusals and identify the worker when delivery becomes uncertain.

        :param failure: Transport failure after the first possible write.
        """
        create, send, delete, _, _, _, wait, _ = _patch_terminal_layer(created_id="worker")
        options = dict(orchestration_type=OrchestrationType.HANDOFF)
        with create, send as dispatch, delete as teardown, wait:
            dialog = TerminalInputBlockedError(
                "dialog", reason=TerminalInputBlockedReason.WAITING_USER_ANSWER
            )
            for refusal in (dialog, InputNotSentError("not ready")):
                dispatch.side_effect = refusal
                with pytest.raises(type(refusal)) as caught:
                    asyncio.run(run_agent_step("claude_code", "dev", "task", **options))
                assert caught.value is refusal
                if refusal is dialog:
                    assert caught.value.terminal_id == "worker"
            dispatch.side_effect = failure
            with pytest.raises(StepExecutionError, match="uncertain prompt delivery") as error:
                asyncio.run(run_agent_step("claude_code", "dev", "task", **options))
        assert error.value.kind == "error" and error.value.terminal_id == "worker"
        cause = error.value.__cause__
        if isinstance(failure, TimeoutError):
            # asyncio.to_thread recreates TimeoutError on Python 3.11 and 3.12.
            assert isinstance(cause, TimeoutError) and cause.args == failure.args
        else:
            assert cause is failure
        teardown.assert_not_called()

    def test_handoff_redelivery_keeps_the_dialog_guard(self):
        """Forward the handoff type through the initial send and dropped-paste recovery."""
        create, send, delete, output, exit_cli, _, wait, status = _patch_terminal_layer(
            status_sequence=[TerminalStatus.IDLE, TerminalStatus.COMPLETED]
        )
        with (
            create,
            send as dispatch,
            delete,
            output,
            exit_cli,
            wait,
            status,
            patch(f"{_MODULE}._PROMPT_PICKUP_GRACE", 0),
            patch(f"{_MODULE}._COMPLETION_POLL_INTERVAL", 0),
            patch(f"{_MODULE}.terminal_service.redeliver_dropped_message") as retry,
        ):
            kind = OrchestrationType.HANDOFF
            asyncio.run(run_agent_step("claude_code", "dev", "task", orchestration_type=kind))
        assert dispatch.call_args.kwargs["orchestration_type"] is kind
        retry.assert_called_once_with(
            "abc12345", "task", 1, full_resend_requires_probe=True, orchestration_type=kind
        )

    def test_dropped_prompt_is_redelivered_and_step_completes(self):
        """The terminal reads IDLE with no pickup evidence until the
        redelivery lands, then works and completes — the reporter's scenario,
        minus the timeout burn."""

        def _idle_until_redelivered():
            delivered = {"again": False}

            def _get_status(_terminal_id):
                return TerminalStatus.COMPLETED if delivered["again"] else TerminalStatus.IDLE

            def _redeliver(_terminal_id, _message, _attempt, **_kwargs):
                delivered["again"] = True
                return False  # a redelivery was attempted, not a started probe

            return _get_status, _redeliver

        get_status, redeliver = _idle_until_redelivered()
        create, send, delete, get_output, exit_cli, get_wd, wait, _ = _patch_terminal_layer()
        with (
            create,
            send as m_send,
            delete,
            get_output,
            exit_cli,
            wait,
            patch(f"{_MODULE}.status_monitor.get_status", side_effect=get_status),
            patch(f"{_MODULE}._COMPLETION_POLL_INTERVAL", 0.01),
            patch(f"{_MODULE}._PROMPT_PICKUP_GRACE", 0.0),
            patch(
                f"{_MODULE}.terminal_service.redeliver_dropped_message",
                side_effect=redeliver,
            ) as m_redeliver,
        ):
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x", timeout=5))

        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == "the answer"
        m_redeliver.assert_called_once_with("abc12345", "x", 1, full_resend_requires_probe=True)
        # The original send still happened exactly once; only the dropped
        # copy is re-delivered.
        m_send.assert_called_once_with("abc12345", "x", is_task=True)

    def test_redelivery_failure_does_not_break_the_raises_contract(self):
        """The redelivery performs tmux I/O and can raise (blocked input,
        vanished pane). A failed RECOVERY attempt is not a step failure:
        the exception must be swallowed so the wait keeps its documented
        contract — the step classifies via its own deadline, ending in
        StepExecutionError(kind="timeout"), never the raw exception."""

        def _raise_blocked(_terminal_id, _message, _attempt, **_kwargs):
            from cli_agent_orchestrator.models.terminal import TerminalInputBlockedError

            raise TerminalInputBlockedError("worker is blocked on a prompt")

        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.IDLE,  # idle forever: no pickup, no work
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(f"{_MODULE}._COMPLETION_POLL_INTERVAL", 0.01),
            patch(f"{_MODULE}._PROMPT_PICKUP_GRACE", 0.0),
            patch(
                f"{_MODULE}.terminal_service.redeliver_dropped_message",
                side_effect=_raise_blocked,
            ) as m_redeliver,
        ):
            with pytest.raises(StepExecutionError, match="did not complete") as exc_info:
                asyncio.run(run_agent_step("kiro_cli", "dev", "x", timeout=0.5))

        assert exc_info.value.kind == "timeout"
        # The failure did not stop recovery attempts: capped retries continue.
        from cli_agent_orchestrator.services.agent_step import _PROMPT_REDELIVER_MAX

        assert m_redeliver.call_count == _PROMPT_REDELIVER_MAX

    def test_redelivery_is_capped_when_worker_never_picks_up(self):
        """A worker that never accepts the task is redelivered at most
        _PROMPT_REDELIVER_MAX times, then the step still times out (bounded
        redelivery, not an endless resend loop)."""
        from cli_agent_orchestrator.services.agent_step import _PROMPT_REDELIVER_MAX

        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.IDLE,  # idle forever, never worked
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(f"{_MODULE}._COMPLETION_POLL_INTERVAL", 0.01),
            patch(f"{_MODULE}._PROMPT_PICKUP_GRACE", 0.0),
            patch(
                f"{_MODULE}.terminal_service.redeliver_dropped_message",
                return_value=False,
            ) as m_redeliver,
        ):
            with pytest.raises(StepExecutionError, match="did not complete") as exc_info:
                asyncio.run(run_agent_step("kiro_cli", "dev", "x", timeout=0.5))

        assert exc_info.value.kind == "timeout"
        assert m_redeliver.call_count == _PROMPT_REDELIVER_MAX

    def test_started_probe_does_not_complete_early_under_lagging_status(self):
        """The helper's direct probe finding the worker already running
        (lagging cached status, #496) ends redelivery but proves delivery
        only, never completion: while the cached status stays IDLE and no
        working state is ever observed, the step must NOT settle on the idle
        exit and extract output mid-turn — it burns the budget and times
        out, exactly like the pre-patch wait."""

        def _idle_forever(_terminal_id):
            return TerminalStatus.IDLE

        create, send, delete, get_output, exit_cli, get_wd, wait, _ = _patch_terminal_layer()
        with (
            create,
            send,
            delete,
            get_output as m_out,
            exit_cli,
            wait,
            patch(f"{_MODULE}.status_monitor.get_status", side_effect=_idle_forever),
            patch(f"{_MODULE}._COMPLETION_POLL_INTERVAL", 0.01),
            patch(f"{_MODULE}._PROMPT_PICKUP_GRACE", 0.0),
            patch(
                f"{_MODULE}.terminal_service.redeliver_dropped_message",
                return_value=True,  # probe: already started, nothing sent
            ) as m_redeliver,
        ):
            with pytest.raises(StepExecutionError, match="did not complete") as exc_info:
                asyncio.run(run_agent_step("kiro_cli", "dev", "x", timeout=0.5))

        assert exc_info.value.kind == "timeout"
        # Delivery confirmed once by the probe; no re-send loop after it.
        m_redeliver.assert_called_once()
        m_out.assert_not_called()


class TestUserWaitingTimeout:
    @staticmethod
    def _wait(samples, *, timeout_excludes_waiting=False, max_waiting=None):
        from cli_agent_orchestrator.services.agent_step import _wait_for_completion

        now = 0.0

        def get_status(_terminal_id):
            nonlocal now
            now, status = next(samples)
            return status

        with (
            patch(f"{_MODULE}.time") as clock,
            patch(f"{_MODULE}.status_monitor.get_status", side_effect=get_status),
            patch(f"{_MODULE}._COMPLETION_POLL_INTERVAL", 0),
        ):
            clock.monotonic.side_effect = lambda: now
            return asyncio.run(
                _wait_for_completion(
                    "worker",
                    timeout=5,
                    timeout_excludes_waiting=timeout_excludes_waiting,
                    max_waiting=max_waiting,
                )
            )

    def test_long_wait_is_excluded_only_when_enabled(self):
        samples = [
            (0, TerminalStatus.PROCESSING),
            (1, TerminalStatus.WAITING_USER_ANSWER),
            (7, TerminalStatus.WAITING_USER_ANSWER),
            (8, TerminalStatus.PROCESSING),
            (9, TerminalStatus.COMPLETED),
        ]

        assert self._wait(iter(samples), timeout_excludes_waiting=True) == 7
        with pytest.raises(StepExecutionError, match="did not complete within 5s") as error:
            self._wait(iter(samples))
        assert error.value.kind == "timeout"

    def test_waiting_cap_is_cumulative_across_prompts(self):
        samples = iter(
            [
                (0, TerminalStatus.PROCESSING),
                (2, TerminalStatus.WAITING_USER_ANSWER),
                (3, TerminalStatus.PROCESSING),
                (5, TerminalStatus.WAITING_USER_ANSWER),
            ]
        )

        with pytest.raises(StepExecutionError, match="user-wait limit of 4s") as error:
            self._wait(samples, timeout_excludes_waiting=True, max_waiting=4)
        assert error.value.kind == "timeout"


class TestWaitingPolicyReachesTheRealChain:
    """Round-3 review (PR #1337, F1): every test above that exercises the waiting
    policy calls ``_wait_for_completion`` DIRECTLY, so a field dropped BETWEEN the
    route and the wait — the fingerprint preimage, the wait call itself, the
    returned result — would pass CI while silently breaking replay matching or the
    user-wait budget. These run the REAL ``run_agent_step`` over the faked
    terminal layer and assert the policy arrives at all three."""

    @staticmethod
    def _run(policy_kwargs, status_sequence=None):
        import cli_agent_orchestrator.services.agent_step as agent_step_module

        if status_sequence is None:
            status_sequence = [
                TerminalStatus.PROCESSING,
                TerminalStatus.WAITING_USER_ANSWER,
                TerminalStatus.COMPLETED,
            ]
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            status_sequence=status_sequence
        )
        real_compute = agent_step_module.compute
        real_wait = agent_step_module._wait_for_completion
        compute_fields = []
        wait_kwargs = []

        def _recording_compute(fields):
            compute_fields.append(fields)
            return real_compute(fields)

        async def _recording_wait(*args, **kwargs):
            wait_kwargs.append(kwargs)
            return await real_wait(*args, **kwargs)

        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            get_wd,
            wait,
            status,
            patch(f"{_MODULE}.compute", new=_recording_compute),
            patch(f"{_MODULE}._wait_for_completion", new=_recording_wait),
            patch(f"{_MODULE}._COMPLETION_POLL_INTERVAL", 0),
        ):
            result = asyncio.run(run_agent_step("kiro_cli", "dev", "x", **policy_kwargs))
        return result, compute_fields, wait_kwargs

    def test_the_opt_in_policy_reaches_fingerprint_wait_and_result(self):
        result, compute_fields, wait_kwargs = self._run(
            dict(timeout_excludes_waiting=True, max_waiting=400.0)
        )

        # The fingerprint preimage carries the opt-in policy — the two components
        # only a waiting-aware call appends (dropping either forks replay identity).
        assert compute_fields[-1].timeout_excludes_waiting is True
        assert compute_fields[-1].max_waiting == 400.0
        # The completion wait is called with the same policy...
        assert wait_kwargs[-1]["timeout_excludes_waiting"] is True
        assert wait_kwargs[-1]["max_waiting"] == 400.0
        # ...and the WAITING_USER_ANSWER poll it attributed lands in the result.
        assert result.waited_seconds > 0

    def test_the_default_policy_keeps_the_waiting_unaware_shape(self):
        result, compute_fields, wait_kwargs = self._run(
            {}, status_sequence=[TerminalStatus.PROCESSING, TerminalStatus.COMPLETED]
        )

        assert compute_fields[-1].timeout_excludes_waiting is False
        assert compute_fields[-1].max_waiting is None
        assert wait_kwargs[-1]["timeout_excludes_waiting"] is False
        assert wait_kwargs[-1]["max_waiting"] is None
        # No WAITING_USER_ANSWER poll ran, so nothing is attributed — the shape a
        # waiting-unaware caller's envelope omits the key for.
        assert result.waited_seconds == 0.0


class TestInterruptibleCancel:
    """#409b: an in-flight completion wait is interruptible via cancel_event, so a
    hung step (never settling) becomes cancellable rather than boundary-only."""

    def test_wait_interrupted_when_event_already_set(self):
        """_wait_for_completion raises StepCancelledError promptly if the event is
        already set — the interrupt is checked at the top of the poll loop."""
        from cli_agent_orchestrator.services.agent_step import (
            StepCancelledError,
            _wait_for_completion,
        )

        async def _run():
            ev = asyncio.Event()
            ev.set()
            with patch(
                f"{_MODULE}.status_monitor.get_status",
                return_value=TerminalStatus.PROCESSING,
            ):
                await _wait_for_completion("term-hung", timeout=600, cancel_event=ev)

        with pytest.raises(StepCancelledError) as exc_info:
            asyncio.run(_run())
        assert exc_info.value.terminal_id == "term-hung"

    def test_wait_interrupted_mid_poll_by_event(self):
        """A hung terminal (always PROCESSING) whose cancel_event is set after the
        wait starts is interrupted promptly, not left to run out the timeout."""
        from cli_agent_orchestrator.services.agent_step import (
            StepCancelledError,
            _wait_for_completion,
        )

        async def _run():
            ev = asyncio.Event()

            async def _cancel_soon():
                # Fire the event while the wait is parked on its poll interval.
                await asyncio.sleep(0.05)
                ev.set()

            with patch(
                f"{_MODULE}.status_monitor.get_status",
                return_value=TerminalStatus.PROCESSING,  # never settles
            ):
                waiter = asyncio.ensure_future(
                    _wait_for_completion("term-hung", timeout=600, cancel_event=ev)
                )
                await _cancel_soon()
                await waiter

        with pytest.raises(StepCancelledError):
            asyncio.run(_run())

    def test_run_agent_step_cancel_tears_down_created_terminal(self):
        """When the wait is cancelled, run_agent_step raises StepCancelledError and
        tears down the terminal it created (exit-then-delete), never masking it."""
        from cli_agent_orchestrator.services.agent_step import StepCancelledError

        cancel_event = asyncio.Event()
        cancel_event.set()  # cancel before the completion poll even begins
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.PROCESSING,
        )
        with (
            create,
            send,
            delete as m_delete,
            get_output as m_out,
            exit_cli as m_exit,
            wait,
            status,
        ):
            with pytest.raises(StepCancelledError) as exc_info:
                asyncio.run(
                    run_agent_step("kiro_cli", "dev", "x", cancel_event=cancel_event, timeout=600)
                )
        assert exc_info.value.terminal_id == "abc12345"
        # Cancelled step is not a success: no output extraction.
        m_out.assert_not_called()
        # A terminal this call created is reclaimed exactly like the success path.
        m_exit.assert_called_once_with("abc12345")
        m_delete.assert_called_once_with("abc12345", registry=None, end_reason="deleted")

    def test_reused_terminal_not_torn_down_on_cancel(self):
        """A cancelled step must NOT delete a terminal it did not create — the
        caller owns a reused terminal's lifecycle."""
        from cli_agent_orchestrator.services.agent_step import StepCancelledError

        cancel_event = asyncio.Event()
        cancel_event.set()
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.PROCESSING,
        )
        with (
            create,
            send,
            delete as m_delete,
            get_output,
            exit_cli as m_exit,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            with pytest.raises(StepCancelledError):
                asyncio.run(
                    run_agent_step(
                        "kiro_cli",
                        "dev",
                        "x",
                        reuse_terminal_id="reuse99",
                        cancel_event=cancel_event,
                        timeout=600,
                    )
                )
        m_delete.assert_not_called()
        m_exit.assert_not_called()


class TestOutputExtractionTeardown:
    def test_extraction_failure_tears_down_created_terminal(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.COMPLETED,
        )
        with (
            create,
            send,
            delete as m_delete,
            patch(
                f"{_MODULE}.terminal_service.get_output",
                side_effect=ValueError("No completion marker found after last user message"),
            ) as m_out,
            exit_cli as m_exit,
            wait,
            status,
        ):
            with pytest.raises(ValueError, match="No completion marker found"):
                asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
        m_out.assert_called_once_with("abc12345", OutputMode.LAST)
        # A terminal this call created is reclaimed exactly like the success path.
        m_exit.assert_called_once_with("abc12345")
        m_delete.assert_called_once_with("abc12345", registry=None, end_reason="deleted")

    def test_extraction_failure_does_not_tear_down_reused_terminal(self):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            final_status=TerminalStatus.COMPLETED,
        )
        with (
            create,
            send,
            delete as m_delete,
            patch(
                f"{_MODULE}.terminal_service.get_output",
                side_effect=ValueError("No completion marker found after last user message"),
            ) as m_out,
            exit_cli as m_exit,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"id": "reuse99", "provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            with pytest.raises(ValueError, match="No completion marker found"):
                asyncio.run(run_agent_step("kiro_cli", "dev", "x", reuse_terminal_id="reuse99"))
        m_out.assert_called_once_with("reuse99", OutputMode.LAST)
        m_delete.assert_not_called()
        m_exit.assert_not_called()


@pytest.mark.parametrize("rejected", [False, True])
def test_extraction_error_prefix_preserves_type_cause_and_owned_teardown(rejected):
    from cli_agent_orchestrator.providers.base import (
        OutputExtractionError,
        OutputExtractionRejected,
    )

    error_type = OutputExtractionRejected if rejected else OutputExtractionError
    original = error_type("no publishable response")
    create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
        final_status=TerminalStatus.COMPLETED,
    )
    with (
        create,
        send,
        delete as deleted,
        exit_cli as exited,
        wait,
        status,
        patch(f"{_MODULE}.terminal_service.get_output", side_effect=original),
    ):
        with pytest.raises(error_type) as raised:
            asyncio.run(run_agent_step("kiro_cli", "dev", "x"))
    assert type(raised.value) is error_type
    assert str(raised.value) == "terminal abc12345: no publishable response"
    assert raised.value.__cause__ is original
    # Issue #1261 (b): the worker id travels as a field, so the route never has to
    # read it back out of the message text.
    assert original.terminal_id is None
    exited.assert_called_once_with("abc12345")
    assert raised.value.terminal_id == exited.call_args[0][0]
    deleted.assert_called_once_with("abc12345", registry=None, end_reason="deleted")


class TestInBandProviderError:
    """Issue #638: the RUNTIME — not the workflow author — classifies an in-band
    provider error. A provider that cannot load a model answers the transport
    perfectly: the terminal reaches COMPLETED and the *error text* sits exactly
    where the model's answer belongs, so the substrate must distinguish them.
    """

    # The exact shape from the issue report (a model id the provider rejects).
    ERROR = (
        "API Error (openai.gpt-5.6-terra): 400 Invocation of model ID "
        "openai.gpt-5.6-terra isn't supported."
    )

    @staticmethod
    def _context(provider, output, *, provider_owned=False):
        """Return a minimal rendered capture in the adapter's real shape.

        Codex renders an answer on the ``•`` assistant marker and provider chrome
        unmarked.  Claude Code renders BOTH answers and its own API errors on the
        ``⏺``/``●`` response bullet (anthropics/claude-code#91345 / #92316), so
        ``provider_owned`` does not change its rendering — the ``API Error:`` text is
        the provider-native signal, and the marker must not veto it.
        """
        if provider == "claude_code":
            return f"⏺ {output}\n❯"
        prefix = "" if provider_owned else "• "
        return f"› user\n{prefix}{output}\n›"

    @staticmethod
    def _context_patch(provider, output, *, provider_owned=False):
        return patch(
            f"{_MODULE}.terminal_service.get_output_context",
            return_value=TestInBandProviderError._context(
                provider, output, provider_owned=provider_owned
            ),
            create=True,
        )

    @pytest.mark.parametrize(
        ("provider", "output"),
        (
            ("codex", "429"),
            ("codex", "Rate limiting protects APIs from burst traffic."),
            ("codex", "Unknown model types use the fallback serializer."),
            ("codex", "Rate limit exceeded is a common HTTP 429 explanation."),
            ("codex", "Unknown model 'placeholder' is a useful teaching example."),
            ("codex", "API Error: none found - all 42 endpoints return 2xx."),
            ("codex", "rate_limit = 100"),
            ("codex", "Model weights not found."),
            ("claude_code", "Rate limit exceeded."),
            ("claude_code", "Authentication failed."),
            ("claude_code", "Authentication failed is an expected unit-test outcome."),
            ("claude_code", "Unknown model 'gpt-4o-mini'"),
        ),
    )
    def test_ordinary_short_answers_complete(self, provider, output):
        """Common words and status-shaped values are answers without provider-owned chrome."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=output
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            self._context_patch(provider, output),
        ):
            result = asyncio.run(run_agent_step(provider, "dev", "x"))

        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == output

    @pytest.mark.parametrize("provider", ("codex", "claude_code"))
    def test_long_answer_is_not_classified_below_the_cap(self, provider):
        """A long answer that begins with error vocabulary remains a legitimate answer."""
        output = "429: rate limit exceeded\n\n" + ("context " * 80)
        assert len(output) > 512
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=output
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            self._context_patch(provider, output),
        ):
            result = asyncio.run(run_agent_step(provider, "dev", "x"))

        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == output

    @pytest.mark.parametrize(
        ("provider", "output"),
        (
            ("codex", "API Error: 404 is the response for an unknown route."),
            ("codex", "Unknown model: a model type absent from the serializer registry."),
        ),
    )
    def test_provider_shaped_assistant_text_completes(self, provider, output):
        """Provider-shaped words are an answer only when the adapter renders them as
        assistant output.  Codex renders an answer on ``•``, so this text is a reply;
        Claude Code marks its API errors on the SAME bullet, so the Claude case is a
        refusal instead (covered by ``test_real_cli_error_chrome_fails_the_step``)."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=output
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            self._context_patch(provider, output),
        ):
            result = asyncio.run(run_agent_step(provider, "dev", "x"))

        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == output

    @pytest.mark.parametrize(
        ("provider", "output"),
        (
            (
                "claude_code",
                "API Error: 400 invalid params, messages.4.content.1.tool_use.input: "
                "Input should be a valid dictionary (2013)",
            ),
            ("codex", '■ unexpected status 400 Bad Request: {"code":20015}'),
            (
                "codex",
                '⚠️ stream error: unexpected status 400 Bad Request: {"code":20015}; '
                "retrying 1/5 in 196ms…",
            ),
        ),
    )
    def test_real_cli_error_chrome_fails_the_step(self, provider, output):
        """The reviewed regression, at the ``run_agent_step`` seam: Claude Code marks
        the API error on its ``⏺``/``●`` response bullet and Codex uses its own
        ``■`` / ``⚠️ stream error`` chrome, so both must FAIL the step rather than
        return the refusal as the answer."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=output
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            self._context_patch(provider, output, provider_owned=True),
        ):
            with pytest.raises(StepExecutionError) as excinfo:
                asyncio.run(run_agent_step(provider, "dev", "x"))

        assert excinfo.value.kind == "provider_error"

    def test_a_stale_provider_error_does_not_taint_a_later_assistant_answer(self):
        """Multi-turn stability: ownership is resolved against the latest matching turn."""
        refusal = "API Error: 404 is the response for an unknown route."
        raw = f"› first\n{refusal}\n› retry\n• {refusal}\n›"
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=refusal
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_output_context",
                return_value=raw,
                create=True,
            ),
        ):
            result = asyncio.run(run_agent_step("codex", "dev", "x"))

        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == refusal

    def test_codex_daybreak_ownership_is_read_from_a_rendered_pane(self):
        """A family told apart by its column (Codex ``content_filtered``) is judged on
        a rendered pane read, never on the raw stream; other families keep the raw
        buffer."""
        refusal = "ⓘ This content can’t be shown\n  Apply for Daybreak: https://example.test"
        rendered = f"› Audit auth\n{refusal}\n› "
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=refusal
        )
        raw = MagicMock(side_effect=AssertionError("the raw stream must not decide"))
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(f"{_MODULE}.terminal_service.get_output_context", raw, create=True),
            patch(
                f"{_MODULE}.terminal_service.get_rendered_output_context",
                return_value=rendered,
                create=True,
            ) as rendered_read,
        ):
            with pytest.raises(StepExecutionError, match="content_filtered"):
                asyncio.run(run_agent_step("codex", "dev", "x"))
        rendered_read.assert_called_once_with("abc12345")
        raw.assert_not_called()

    def test_codex_daybreak_quoted_in_a_rendered_reply_is_an_answer(self):
        refusal = "ⓘ This content can’t be shown"
        rendered = f"› Quote it\n•\n  {refusal}\n› "
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=refusal
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_rendered_output_context",
                return_value=rendered,
                create=True,
            ),
        ):
            result = asyncio.run(run_agent_step("codex", "dev", "x"))
        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == refusal

    def test_missing_raw_context_degrades_to_completed(self):
        """Best-effort capture failures must not turn a would-match answer into a failure."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=self.ERROR
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(
                f"{_MODULE}.terminal_service.get_output_context",
                return_value=None,
                create=True,
            ),
        ):
            result = asyncio.run(run_agent_step("codex", "dev", "x"))

        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == self.ERROR

    def test_provider_error_raises_and_tears_the_terminal_down(self):
        """The step FAILS, the raw text stays retrievable on the exception, and the
        terminal this call created is reclaimed.

        The CLI here is HEALTHY and idle (it settled cleanly after printing the
        refusal) and the text already travels on the exception (#638 criterion 2), so
        — unlike the crash/timeout paths — no live pane is kept for inspection.
        Leaving it alive leaks one idle terminal per retried YAML attempt (fanhongy
        P2-2): the drive loop creates a fresh terminal every attempt and only the last
        one stays referenced."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=self.ERROR
        )
        with (
            create,
            send,
            delete as m_delete,
            get_output,
            exit_cli as m_exit,
            wait,
            status,
            self._context_patch("codex", self.ERROR, provider_owned=True),
        ):
            with pytest.raises(StepExecutionError) as excinfo:
                asyncio.run(run_agent_step("codex", "dev", "x"))

        assert excinfo.value.kind == "provider_error"
        assert self.ERROR in str(excinfo.value)  # criterion 2: text retrievable
        assert excinfo.value.terminal_id == "abc12345"  # still reported
        m_exit.assert_called_once_with("abc12345")
        m_delete.assert_called_once_with("abc12345", registry=None, end_reason="deleted")

    def test_provider_error_on_a_reused_terminal_is_not_torn_down(self):
        """Teardown stays scoped to a terminal THIS call created: a reused terminal
        belongs to the caller, so a provider refusal must not reclaim it."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=self.ERROR
        )
        metadata = {"id": "reuse99", "provider": "codex", "engine": None}
        with (
            create,
            send,
            delete as m_delete,
            get_output,
            exit_cli as m_exit,
            wait,
            status,
            self._context_patch("codex", self.ERROR, provider_owned=True),
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value=metadata,
            ),
        ):
            with pytest.raises(StepExecutionError) as excinfo:
                asyncio.run(run_agent_step("codex", "dev", "x", reuse_terminal_id="reuse99"))

        assert excinfo.value.kind == "provider_error"
        assert excinfo.value.terminal_id == "reuse99"
        m_delete.assert_not_called()
        m_exit.assert_not_called()

    @pytest.mark.parametrize(
        "answer",
        (
            "429 Too Many Requests",
            "Unknown model: `Invoice` isn't registered in admin.py, so I added it.",
            "Rate limit exceeded, retry after 60 seconds.",
        ),
    )
    def test_short_bulleted_claude_answers_are_not_refusals(self, answer):
        """fanhongy P2-1 regression: Claude Code renders answers on the ``⏺``/``●``
        response bullet, so a short answer that merely uses that bullet must complete
        — only the narrow ``API Error: <4xx/5xx>`` chrome is provider-native for
        Claude (see the classifier tests)."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output=answer
        )
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            self._context_patch("claude_code", answer),
        ):
            result = asyncio.run(run_agent_step("claude_code", "dev", "x"))

        assert result.status == TerminalStatus.COMPLETED
        assert result.last_message == answer

    def test_raw_context_is_not_fetched_for_a_non_candidate_answer(self):
        """P3: the raw-context fetch is deferred until a signature actually matches, so
        an ordinary answer never pays for the metadata read / capture-pane."""
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer(
            output="The answer is 42."
        )
        context = MagicMock(side_effect=AssertionError("get_output_context must not be called"))
        with (
            create,
            send,
            delete,
            get_output,
            exit_cli,
            wait,
            status,
            patch(f"{_MODULE}.terminal_service.get_output_context", context, create=True),
        ):
            result = asyncio.run(run_agent_step("codex", "dev", "x"))

        assert result.status == TerminalStatus.COMPLETED
        context.assert_not_called()

    def test_long_answer_quoting_a_provider_error_and_normal_answers_complete(self):
        """Regression (criterion 4): quoting an error is not an error, and the
        ordinary success path is untouched."""
        quoted = "The provider replied:\n\nAPI Error (openai.gpt-5.6-terra): 400 " + (
            "context " * 40
        )
        for output in (quoted, "The answer is 42."):
            create, send, delete, get_output, exit_cli, get_wd, wait, status = (
                _patch_terminal_layer(output=output)
            )
            with create, send, delete, get_output, exit_cli, wait, status:
                result = asyncio.run(run_agent_step("codex", "dev", "x"))

            assert result.status == TerminalStatus.COMPLETED
            assert result.last_message == output


class TestProduces:
    """``produces``: the step completes only if its files are new or changed (#639)."""

    @staticmethod
    @contextlib.contextmanager
    def _terminal(agent=lambda: None):
        create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
        with create, send as prompt, delete as deleted, get_output, exit_cli, wait, status:
            prompt.side_effect = lambda *args, **kwargs: agent()
            yield deleted

    @given(
        before=st.none() | st.binary(max_size=8),
        after=st.none() | st.binary(max_size=8),
    )
    def test_only_new_or_changed_content_completes(self, before, after):
        """Invariant: a step completes if and only if its file has content that differs from
        the content before the step. ``None`` is a missing file."""
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory, "plan.md")

            def put(content):
                plan.unlink(missing_ok=True)
                if content is not None:
                    plan.write_bytes(content)

            put(before)
            with self._terminal(agent=lambda: put(after)):
                step = run_agent_step(
                    "kiro_cli", "dev", "x", working_directory=directory, produces=["plan.md"]
                )
                if after and after != before:
                    assert asyncio.run(step).status == TerminalStatus.COMPLETED
                else:
                    with pytest.raises(StepExecutionError) as excinfo:
                        asyncio.run(step)
                    assert excinfo.value.kind == "produces_failed"

    def test_failed_step_is_not_persisted_as_completed(self, tmp_path):
        with self._terminal(), patch(f"{_MODULE}.upsert_handoff_result") as persist:
            with pytest.raises(StepExecutionError, match="missing"):
                asyncio.run(
                    run_agent_step(
                        "kiro_cli",
                        "dev",
                        "x",
                        working_directory=str(tmp_path),
                        produces=["plan.md"],
                        job_id="job-one",
                    )
                )
        persist.assert_not_called()

    @pytest.mark.parametrize(
        ("options", "deletions"),
        [({}, 1), ({"teardown": False}, 0), ({"reuse_terminal_id": "abc12345"}, 0)],
    )
    def test_only_an_owned_terminal_is_deleted(self, tmp_path, options, deletions):
        with (
            self._terminal() as delete,
            patch(
                f"{_MODULE}.terminal_service.get_terminal_metadata",
                return_value={"provider": "kiro_cli", "engine": "v2"},
            ),
        ):
            with pytest.raises(StepExecutionError) as excinfo:
                asyncio.run(
                    run_agent_step(
                        "kiro_cli",
                        "dev",
                        "x",
                        working_directory=str(tmp_path),
                        produces=["plan.md"],
                        **options,
                    )
                )
        assert excinfo.value.terminal_id == "abc12345"
        assert delete.call_count == deletions

    def test_files_are_read_off_the_event_loop(self, tmp_path):
        from cli_agent_orchestrator.services import agent_step

        readers = []

        def recorded(real):
            def read(*args):
                readers.append(threading.current_thread())
                return real(*args)

            return read

        with (
            self._terminal(agent=lambda: (tmp_path / "plan.md").write_text("new")),
            patch(f"{_MODULE}.baseline_facts", recorded(agent_step.baseline_facts)),
            patch(f"{_MODULE}.read_facts", recorded(agent_step.read_facts)),
        ):
            asyncio.run(
                run_agent_step(
                    "kiro_cli", "dev", "x", working_directory=str(tmp_path), produces=["plan.md"]
                )
            )
        assert len(readers) == 2
        assert threading.current_thread() not in readers

    def test_cancel_while_the_files_are_read_deletes_the_terminal(self, tmp_path):
        reading, release = threading.Event(), threading.Event()

        def held_read(*args):
            reading.set()
            release.wait(10)
            return {"exists": False}

        async def cancel_during_the_read():
            step = asyncio.create_task(
                run_agent_step(
                    "kiro_cli", "dev", "x", working_directory=str(tmp_path), produces=["plan.md"]
                )
            )
            assert await asyncio.to_thread(reading.wait, 10)
            step.cancel()
            try:
                with pytest.raises(asyncio.CancelledError):
                    await step
            finally:
                release.set()

        with self._terminal() as delete, patch(f"{_MODULE}.read_facts", held_read):
            asyncio.run(cancel_during_the_read())
        delete.assert_called_once()
