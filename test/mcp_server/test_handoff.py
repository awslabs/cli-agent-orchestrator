"""Tests for MCP server handoff logic.

Single-seam refactor (issue #312, N0): ``_handoff_impl`` was rewritten from a
six-call client-side loop into ONE call to ``POST /terminals/run-step``. These
tests preserve every OBSERVABLE behavior of the old suite (BR-8) — codex banner
content, no-banner for other providers, supervisor id from env, codex fast-fail
when CAO_TERMINAL_ID is unset, terminal_id surfacing, success on completion —
but assert them against the new single-call design rather than the old internal
mocks. (BR-8 explicitly makes observable behavior, not caller code, the
contract; the caller is deliberately rewritten.)
"""

import asyncio
import json
import os
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.utils.orchestration import (
    HandoffContext,
    _handoff_impl,
    _run_step_and_build_result_sync,
    _shape_handoff_message,
)


def _ctx(provider, session_name=None, caller_id=None, allowed_tools=None):
    """Build a HandoffContext for mocking _resolve_handoff_provider."""
    return HandoffContext(
        provider=provider,
        session_name=session_name,
        caller_id=caller_id,
        allowed_tools=allowed_tools,
    )


def _ok_run_step_response(terminal_id="dev-term", last_message="task done"):
    """Build a mocked 200 response from POST /terminals/run-step."""
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "terminal_id": terminal_id,
        "last_message": last_message,
        "status": "completed",
        "model": "model-x",
        "model_honored": True,
    }
    resp.raise_for_status.return_value = None
    return resp


class TestShapeHandoffMessage:
    """The codex prompt-shaping that stays caller-side (was _send_direct_input_handoff)."""

    def test_codex_prepends_banner_with_supervisor_id(self):
        with patch.dict(os.environ, {"CAO_TERMINAL_ID": "a1b2c3d4"}):
            shaped = _shape_handoff_message("codex", "Implement hello world")
        assert shaped.startswith("[CAO Handoff]")
        assert "a1b2c3d4" in shaped
        assert "Implement hello world" in shaped
        assert "Do NOT use send_message" in shaped
        # Original message must appear in full AFTER the banner.
        assert shaped.endswith("Implement hello world")

    def test_non_codex_message_unchanged(self):
        for provider in ("claude_code", "kiro_cli"):
            assert _shape_handoff_message(provider, "Implement hello world") == (
                "Implement hello world"
            )

    def test_codex_no_env_raises(self):
        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(ValueError, match="CAO_TERMINAL_ID not set"):
                _shape_handoff_message("codex", "Do task")


class TestHandoffMessageContext:
    """Handoff sends the shaped prompt to the run-step endpoint."""

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_codex_provider_sends_banner_to_endpoint(self, mock_provider, _nudge):
        """Codex handoff posts the [CAO Handoff] banner as the prompt."""
        mock_provider.return_value = _ctx("codex")

        with patch.dict(os.environ, {"CAO_TERMINAL_ID": "a1b2c3d4"}):
            with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
                mock_requests.post.return_value = _ok_run_step_response()
                mock_requests.Timeout = Exception

                result = asyncio.run(_handoff_impl("developer", "Implement hello world"))

        assert result.success is True
        # Exactly one combined call replaces the former six round-trips.
        mock_requests.post.assert_called_once()
        url = mock_requests.post.call_args[0][0]
        assert url.endswith("/terminals/run-step")
        sent_prompt = mock_requests.post.call_args[1]["json"]["prompt"]
        assert sent_prompt.startswith("[CAO Handoff]")
        assert "a1b2c3d4" in sent_prompt
        assert "Implement hello world" in sent_prompt
        assert "Do NOT use send_message" in sent_prompt

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_claude_code_provider_no_banner(self, mock_provider, _nudge):
        mock_provider.return_value = _ctx("claude_code")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception

            result = asyncio.run(_handoff_impl("developer", "Implement hello world"))

        assert result.success is True
        sent_prompt = mock_requests.post.call_args[1]["json"]["prompt"]
        assert sent_prompt == "Implement hello world"

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_kiro_cli_provider_no_banner(self, mock_provider, _nudge):
        mock_provider.return_value = _ctx("kiro_cli")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception

            result = asyncio.run(_handoff_impl("developer", "Implement hello world"))

        assert result.success is True
        sent_prompt = mock_requests.post.call_args[1]["json"]["prompt"]
        assert sent_prompt == "Implement hello world"

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_codex_banner_supervisor_id_from_env(self, mock_provider, _nudge):
        mock_provider.return_value = _ctx("codex")

        with patch.dict(os.environ, {"CAO_TERMINAL_ID": "c0ffee01"}):
            with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
                mock_requests.post.return_value = _ok_run_step_response()
                mock_requests.Timeout = Exception

                asyncio.run(_handoff_impl("developer", "Build feature X"))

        sent_prompt = mock_requests.post.call_args[1]["json"]["prompt"]
        assert "c0ffee01" in sent_prompt
        assert "Build feature X" in sent_prompt

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_codex_fast_fail_when_no_env(self, mock_provider):
        """Codex handoff with no CAO_TERMINAL_ID fails visibly and never posts a
        step (issue #284) — never tell a worker its supervisor is 'unknown'."""
        mock_provider.return_value = _ctx("codex")

        with patch.dict(os.environ, {}, clear=True):
            with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
                mock_requests.Timeout = Exception
                result = asyncio.run(_handoff_impl("developer", "Do task"))

        assert result.success is False
        assert "CAO_TERMINAL_ID not set" in result.message
        # Fast-fail: no step is run at all.
        mock_requests.post.assert_not_called()
        # No terminal was created, so none to surface.
        assert result.terminal_id is None

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_codex_original_message_preserved(self, mock_provider, _nudge):
        mock_provider.return_value = _ctx("codex")
        original = "Implement the task described in /path/to/task.md. Write tests."

        with patch.dict(os.environ, {"CAO_TERMINAL_ID": "deadbeef"}):
            with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
                mock_requests.post.return_value = _ok_run_step_response()
                mock_requests.Timeout = Exception
                asyncio.run(_handoff_impl("developer", original))

        sent_prompt = mock_requests.post.call_args[1]["json"]["prompt"]
        assert sent_prompt.endswith(original)

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_terminal_id_none_when_provider_resolution_fails(self, mock_provider):
        """When provider resolution fails (no terminal created), report none."""
        mock_provider.side_effect = Exception("session not found")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task"))

        assert result.success is False
        assert "Handoff failed" in result.message
        assert result.terminal_id is None
        mock_requests.post.assert_not_called()


class TestHandoffOutcomes:
    """Success/failure outcome semantics preserved through the single endpoint."""

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_success_returns_output_and_terminal_id(self, mock_provider, _nudge):
        """On success the worker output + terminal id are surfaced; the server
        owns teardown (the request asks for teardown=True)."""
        mock_provider.return_value = _ctx("kiro_cli")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response(
                terminal_id="dev-t1", last_message="done"
            )
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task"))

        assert result.success is True
        assert result.output == "done"
        assert result.terminal_id == "dev-t1"
        assert set(result.model_dump()) == {
            "success",
            "message",
            "output",
            "terminal_id",
            "job_id",
            "pending",
            "rule",
        }
        assert "model" not in result.model_dump()
        assert "model_honored" not in result.model_dump()
        # The single combined call requests server-side teardown.
        assert mock_requests.post.call_args[1]["json"]["teardown"] is True

    @patch("cli_agent_orchestrator.utils.orchestration.get_local_bearer", return_value="tok")
    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_attaches_bearer_when_auth_enabled(self, mock_provider, _nudge, _bearer):
        """Review on PR #634: the run-step POST carries the local bearer when configured."""
        mock_provider.return_value = _ctx("kiro_cli")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception
            asyncio.run(_handoff_impl("developer", "Do task"))

        assert mock_requests.post.call_args[1]["headers"] == {"Authorization": "Bearer tok"}

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_use_worktree_defaults_to_false_in_the_payload(self, mock_provider, _nudge):
        """issue #100 Phase 1: unconditionally present in the payload (unlike
        the Optional fields above) so the server always sees an explicit
        value, matching RunStepRequest's own unconditional default."""
        mock_provider.return_value = _ctx("kiro_cli")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception
            asyncio.run(_handoff_impl("developer", "Do task"))

        assert mock_requests.post.call_args[1]["json"]["use_worktree"] is False

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_use_worktree_true_reaches_the_payload(self, mock_provider, _nudge):
        mock_provider.return_value = _ctx("kiro_cli")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception
            asyncio.run(_handoff_impl("developer", "Do task", use_worktree=True))

        assert mock_requests.post.call_args[1]["json"]["use_worktree"] is True

    def test_endpoint_409_identifies_worker_waiting_for_an_answer(self):
        """Keep a dialog refusal and its live worker distinct from a handoff timeout."""
        with patch("cli_agent_orchestrator.utils.orchestration.requests.post") as post:
            post.return_value.status_code = 409
            post.return_value.json.return_value = {
                "detail": {
                    "message": "dialog",
                    "kind": "waiting_user_answer",
                    "terminal_id": "abc12345",
                }
            }
            result = _run_step_and_build_result_sync({}, "developer", "claude_code", 600, 0)

        assert result.success is False
        assert result.terminal_id == "abc12345"
        assert "dialog" in result.message
        assert "timed out" not in result.message

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_endpoint_504_maps_to_timeout_result(self, mock_provider):
        """A 504 (worker ran long) becomes a timeout failure and reads the live
        terminal id from the STRUCTURED detail field (not a regex scrape)."""
        mock_provider.return_value = _ctx("kiro_cli")

        timeout_resp = MagicMock()
        timeout_resp.status_code = 504
        timeout_resp.json.return_value = {
            "detail": {
                "message": "step on terminal a1b2c3d4 did not complete within 600s",
                "kind": "timeout",
                "terminal_id": "a1b2c3d4",
            }
        }
        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = timeout_resp
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task", timeout=600))

        assert result.success is False
        assert "timed out after 600 seconds" in result.message
        assert result.terminal_id == "a1b2c3d4"

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_endpoint_502_maps_to_worker_errored_result(self, mock_provider):
        """A 502 (worker CRASHED) is reported as an error — NOT as a timeout —
        so a fast crash is not mislabeled as an N-second timeout."""
        mock_provider.return_value = _ctx("kiro_cli")

        crash_resp = MagicMock()
        crash_resp.status_code = 502
        crash_resp.json.return_value = {
            "detail": {
                "message": "terminal a1b2c3d4 reached ERROR status",
                "kind": "error",
                "terminal_id": "a1b2c3d4",
            }
        }
        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = crash_resp
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task", timeout=600))

        assert result.success is False
        assert "worker errored" in result.message
        assert "timed out" not in result.message
        assert result.terminal_id == "a1b2c3d4"

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_legacy_string_5xx_detail_is_not_scraped(self, mock_provider):
        """Issue #1261 (b): a plain-string 5xx names no worker. The current server
        sends terminal_id as a field on every 5xx that has one, so ``terminal <id>``
        text in a plain 5xx (an old server, a proxy) is not trusted as the worker."""
        mock_provider.return_value = _ctx("kiro_cli")

        legacy_resp = MagicMock()
        legacy_resp.status_code = 504
        legacy_resp.json.return_value = {
            "detail": "step on terminal a1b2c3d4 did not complete within 600s"
        }
        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = legacy_resp
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task", timeout=600))

        assert result.success is False
        assert result.terminal_id is None
        assert "Worker terminal" not in result.message

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_malformed_200_surfaces_failure(self, mock_provider, _nudge):
        """A 200 with no last_message must be a failure, not a silent
        success-with-None."""
        mock_provider.return_value = _ctx("kiro_cli")

        bad_resp = MagicMock()
        bad_resp.status_code = 200
        bad_resp.json.return_value = {"terminal_id": "dev-t1"}  # no last_message
        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = bad_resp
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task"))

        assert result.success is False
        assert "malformed" in result.message
        assert result.terminal_id == "dev-t1"

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_endpoint_500_maps_to_failure_result(self, mock_provider):
        mock_provider.return_value = _ctx("kiro_cli")

        err_resp = MagicMock()
        err_resp.status_code = 500
        err_resp.json.return_value = {"detail": "Failed to run step: boom"}
        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = err_resp
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task"))

        assert result.success is False
        assert "Handoff failed" in result.message
        assert "boom" in result.message


class TestHandoffContextPropagation:
    """Regression (PR #320): the run-step payload must carry the supervisor's
    session_name, caller_id and inherited allowed_tools so the worker is created
    in the SAME tmux session with #284 callback routing + tool inheritance — the
    observable behavior the old six-call _create_terminal path provided."""

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_supervisor_context_in_payload(self, mock_provider, _nudge):
        mock_provider.return_value = _ctx(
            "kiro_cli",
            session_name="cao-a1b2c3d4",
            caller_id="sup-abc",
            allowed_tools=["fs_read", "fs_write"],
        )

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task"))

        assert result.success is True
        payload = mock_requests.post.call_args[1]["json"]
        assert payload["session_name"] == "cao-a1b2c3d4"
        assert payload["caller_id"] == "sup-abc"
        assert payload["allowed_tools"] == ["fs_read", "fs_write"]

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_no_supervisor_omits_session_and_caller(self, mock_provider, _nudge):
        """Outside a CAO terminal there is no supervisor: the payload omits
        session_name/caller_id/allowed_tools so the server auto-creates a fresh
        session (new_session=True)."""
        mock_provider.return_value = _ctx("kiro_cli")  # all context None

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task"))

        assert result.success is True
        payload = mock_requests.post.call_args[1]["json"]
        assert "session_name" not in payload
        assert "caller_id" not in payload
        assert "allowed_tools" not in payload


class TestHandoffModelOverride:
    """handoff's own `model` parameter -- an explicit per-call model override
    for the worker, threaded through to the run-step payload."""

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_mcode_omits_kiro_engine_and_forwards_model(self, mock_provider, _nudge):
        mock_provider.return_value = _ctx("mcode")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception
            result = asyncio.run(
                _handoff_impl(
                    "report_generator",
                    "Create a report template",
                    engine="v2",
                    model="MiniMax-M2.1",
                )
            )

        assert result.success is True
        payload = mock_requests.post.call_args[1]["json"]
        assert "engine" not in payload
        assert payload["model"] == "MiniMax-M2.1"

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_model_is_forwarded_in_payload(self, mock_provider, _nudge):
        mock_provider.return_value = _ctx("claude_code")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task", model="fable-5"))

        assert result.success is True
        payload = mock_requests.post.call_args[1]["json"]
        assert payload["model"] == "fable-5"

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    def test_omitted_model_is_absent_from_payload(self, mock_provider, _nudge):
        """No model given -> no 'model' key at all (not None), matching the
        existing convention for every other optional field on this payload
        (session_name/caller_id/allowed_tools/working_directory above)."""
        mock_provider.return_value = _ctx("claude_code")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response()
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task"))

        assert result.success is True
        payload = mock_requests.post.call_args[1]["json"]
        assert "model" not in payload


class TestResolveHandoffProvider:
    """_resolve_handoff_provider extracts the full supervisor context (not just
    the provider) from the supervisor terminal metadata."""

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_child_allowed_tools")
    @patch("cli_agent_orchestrator.utils.orchestration.resolve_provider")
    def test_inside_cao_terminal_extracts_context(self, mock_resolve, mock_child_tools):
        from cli_agent_orchestrator.utils.orchestration import _resolve_handoff_provider

        mock_resolve.return_value = "kiro_cli"
        mock_child_tools.return_value = "fs_read,fs_write"
        meta = MagicMock()
        meta.status_code = 200
        meta.json.return_value = {
            "provider": "kiro_cli",
            "session_name": "cao-sup",
            "allowed_tools": ["fs_read", "fs_write", "execute_bash"],
        }
        meta.raise_for_status.return_value = None

        with patch.dict(os.environ, {"CAO_TERMINAL_ID": "c0ffee01"}):
            with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
                mock_requests.get.return_value = meta
                ctx = _resolve_handoff_provider("developer")

        assert ctx.provider == "kiro_cli"
        assert ctx.session_name == "cao-sup"
        assert ctx.caller_id == "c0ffee01"
        assert ctx.allowed_tools == ["fs_read", "fs_write"]

    @patch("cli_agent_orchestrator.utils.orchestration.resolve_provider")
    def test_outside_cao_terminal_yields_empty_context(self, mock_resolve):
        from cli_agent_orchestrator.utils.orchestration import _resolve_handoff_provider

        mock_resolve.return_value = "kiro_cli"
        with patch.dict(os.environ, {}, clear=True):
            ctx = _resolve_handoff_provider("developer")

        assert ctx.provider == "kiro_cli"
        assert ctx.session_name is None
        assert ctx.caller_id is None
        assert ctx.allowed_tools is None


class TestHandoffEarlyTerminalId:
    """``on_terminal_id`` / ``wait`` -- review on PR #634 (issue #616 partial
    mitigation: recoverable terminal_id + a non-blocking mode, NOT server-side
    idempotency). Neither is passed by the MCP ``handoff`` tool -- every test
    above exercises the default (``on_terminal_id=None, wait=True``) path and
    passes unchanged, which is what proves this class's new branches are
    additive rather than a behavior change to the existing tool."""

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_on_terminal_id_called_before_run_step_completes(
        self, mock_create, mock_provider, _nudge
    ):
        """The callback fires with the REAL terminal_id before the (still
        blocking) run-step call -- an operator who kills here has an id to
        recover with, unlike the default path where it is only known at the
        very end."""
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")
        seen = []

        with (
            patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests,
            patch(
                "cli_agent_orchestrator.utils.orchestration.synchronous_create_timeout",
                return_value=(5.0, 430.0),
            ) as mock_budget,
        ):
            mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task", on_terminal_id=seen.append))

        assert seen == ["dev-t1"]
        assert result.success is True
        assert result.terminal_id == "dev-t1"
        # The create is synchronous (no defer_init), so its budget is the
        # init-derived one, resolved for THIS profile (issue #710).
        mock_budget.assert_called_once_with("developer")
        assert mock_create.call_args[1]["create_timeout"] == (5.0, 430.0)

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_synchronous_create_budget_follows_provider_init_timeout(
        self, mock_create, mock_provider, _nudge
    ):
        """Issue #710 (review on PR #1002, P2-1): the early-terminal-id path
        creates the worker SYNCHRONOUSLY, so cao-server does not answer until
        ``provider.initialize()`` returns. A flat 150s (#634) was below a
        successful Claude init at 3T=180s. The budget must now be a
        ``(connect, read)`` tuple whose read half moves with
        ``provider_init_timeout`` -- the property that separates a derivation
        from a second hard-coded constant."""
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")

        reads = []
        for init_timeout in (60, 240):
            with (
                patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests,
                patch(
                    "cli_agent_orchestrator.services.settings_service.get_server_settings",
                    return_value={
                        "provider_init_timeout": init_timeout,
                        "mcp_request_timeout": 30,
                    },
                ),
                patch(
                    "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
                    side_effect=FileNotFoundError("no override on this box"),
                ),
            ):
                mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
                mock_requests.Timeout = Exception
                result = asyncio.run(
                    _handoff_impl("developer", "Do task", on_terminal_id=lambda _tid: None)
                )
            assert result.success is True
            budget = mock_create.call_args[1]["create_timeout"]
            assert isinstance(budget, tuple), f"expected (connect, read), got {budget!r}"
            connect, read = budget
            assert connect == 5.0
            assert read > 150.0, "the #634 literal was below a successful 3T Claude init"
            reads.append(read)

        assert reads[1] > reads[0]

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_on_terminal_id_exception_is_swallowed(self, mock_create, mock_provider, _nudge):
        """A broken callback (e.g. a stderr write that fails) must not break
        the handoff itself, mirroring run_agent_step's own on_terminal_created
        callback contract."""
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")

        def _boom(_tid):
            raise RuntimeError("stderr closed")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
            mock_requests.Timeout = Exception
            result = asyncio.run(_handoff_impl("developer", "Do task", on_terminal_id=_boom))

        assert result.success is True
        assert result.terminal_id == "dev-t1"

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_waiting_path_reuses_the_created_terminal_not_a_fresh_one(
        self, mock_create, mock_provider, _nudge
    ):
        """The run-step payload carries reuse_terminal_id, and omits every
        field run_agent_step documents as 'ignored when reusing' -- they were
        already applied at create time above."""
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
            mock_requests.Timeout = Exception
            asyncio.run(_handoff_impl("developer", "Do task", on_terminal_id=lambda _: None))

        payload = mock_requests.post.call_args[1]["json"]
        assert payload["reuse_terminal_id"] == "dev-t1"
        # False is the honest value, not a leftover: run_agent_step ignores
        # `teardown` entirely once reuse_terminal_id is set (created_here is
        # always False for a reuse call), so the server cannot act on this
        # regardless -- see the dedicated teardown tests below for what
        # actually tears the terminal down (an explicit _delete_terminal_impl
        # call on success).
        assert payload["teardown"] is False
        for ignored_field in (
            "session_name",
            "caller_id",
            "allowed_tools",
            "working_directory",
            "use_worktree",
            "model",
        ):
            assert ignored_field not in payload

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    @patch("cli_agent_orchestrator.utils.orchestration._delete_terminal_impl")
    def test_waiting_path_tears_down_the_terminal_on_success(
        self, mock_delete, mock_create, mock_provider, _nudge
    ):
        """Regression (review on commit 3952889): run_agent_step
        silently never tears down a reused terminal, no matter what the
        payload's `teardown` field says (created_here is always False for a
        reuse call). Without this explicit call, every successful wait=True
        handoff leaked its worker terminal."""
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")
        mock_delete.return_value = {"success": True, "message": "Terminal dev-t1 deleted"}

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
            mock_requests.Timeout = Exception
            result = asyncio.run(
                _handoff_impl("developer", "Do task", on_terminal_id=lambda _: None)
            )

        assert result.success is True
        # keep_if_enabled (#1225): the server keeps a child worker only while
        # terminal.keep_finished is on; with it off this is the same delete.
        mock_delete.assert_called_once_with("dev-t1", check_binding=False, keep_if_enabled=True)

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    @patch("cli_agent_orchestrator.utils.orchestration._delete_terminal_impl")
    def test_waiting_path_leaves_the_terminal_alive_on_failure(
        self, mock_delete, mock_create, mock_provider
    ):
        """A failed/timed-out wait must NOT tear the terminal down -- that
        would defeat the entire point of surfacing terminal_id early (the
        operator needs it alive to inspect/recover with status/result/
        cancel)."""
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")

        timeout_resp = MagicMock()
        timeout_resp.status_code = 504
        timeout_resp.json.return_value = {
            "detail": {
                "message": "step did not complete",
                "kind": "timeout",
                "terminal_id": "dev-t1",
            }
        }
        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = timeout_resp
            mock_requests.Timeout = Exception
            result = asyncio.run(
                _handoff_impl("developer", "Do task", timeout=60, on_terminal_id=lambda _: None)
            )

        assert result.success is False
        assert result.terminal_id == "dev-t1"
        mock_delete.assert_not_called()

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    @patch("cli_agent_orchestrator.utils.orchestration._delete_terminal_impl")
    def test_waiting_path_teardown_failure_does_not_mask_success(
        self, mock_delete, mock_create, mock_provider, _nudge
    ):
        """Mirrors run_agent_step's own teardown philosophy ('never let
        cleanup mask a settled step'): a cleanup failure here must not turn
        an already-successful handoff into a reported failure."""
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")
        mock_delete.return_value = {"success": False, "message": "cleanup pending"}

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
            mock_requests.Timeout = Exception
            result = asyncio.run(
                _handoff_impl("developer", "Do task", on_terminal_id=lambda _: None)
            )

        assert result.success is True
        # keep_if_enabled (#1225): the server keeps a child worker only while
        # terminal.keep_finished is on; with it off this is the same delete.
        mock_delete.assert_called_once_with("dev-t1", check_binding=False, keep_if_enabled=True)

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_waiting_path_still_forwards_engine_since_reuse_validates_it(
        self, mock_create, mock_provider, _nudge
    ):
        """Unlike the fields above, `engine` is NOT ignored on reuse --
        run_agent_step validates it against what got persisted at create
        time -- so it must still be forwarded here to match."""
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
            mock_requests.Timeout = Exception
            asyncio.run(
                _handoff_impl("developer", "Do task", engine="v2", on_terminal_id=lambda _: None)
            )

        assert mock_requests.post.call_args[1]["json"]["engine"] == "v2"

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_waiting_path_omits_engine_for_a_non_kiro_provider(
        self, mock_create, mock_provider, _nudge
    ):
        """The sibling above pins the KIRO case; this pins the other side of it.

        `engine` is a Kiro-only concept, so #625 tightened every forwarding
        site to `provider == kiro_cli`. The reuse path is forwarded for the
        same reason it is forwarded at all -- run_agent_step validates it
        against what got PERSISTED -- and the create path only ever persists
        engine for kiro_cli, so sending it for another provider could only
        ever mismatch. Without this test the non-Kiro half of that guard is
        unpinned: dropping the provider check leaves the Kiro test above
        passing.
        """
        mock_provider.return_value = _ctx("mcode")
        mock_create.return_value = ("dev-t1", "mcode")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
            mock_requests.Timeout = Exception
            asyncio.run(
                _handoff_impl("developer", "Do task", engine="v2", on_terminal_id=lambda _: None)
            )

        assert "engine" not in mock_requests.post.call_args[1]["json"]

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_waiting_path_forwards_idempotency_key_to_create_terminal(
        self, mock_create, mock_provider, _nudge
    ):
        """A supplied key reaches _create_terminal, not just the run-step reuse
        payload (which run_agent_step would ignore anyway -- the key protects the
        CREATE step, not the reuse step).

        Review on PR #634. Drives `_handoff_impl` directly on purpose: the
        `--idempotency-key` CLI flag that used to reach this was removed, because
        keying creation alone cannot make a handoff retry safe. The parameter and
        this test are retained for #715, which adds the durable run record and
        re-exposes the key once a retry can resolve to an existing RUN.
        """
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
            mock_requests.Timeout = Exception
            asyncio.run(
                _handoff_impl(
                    "developer",
                    "Do task",
                    on_terminal_id=lambda _: None,
                    idempotency_key="retry-1",
                )
            )

        assert mock_create.call_args[1]["idempotency_key"] == "retry-1"

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    @patch("cli_agent_orchestrator.utils.orchestration._send_direct_input_handoff")
    def test_no_wait_sends_input_and_returns_without_calling_run_step(
        self, mock_send, mock_create, mock_provider
    ):
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")

        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            result = asyncio.run(_handoff_impl("developer", "Do task", wait=False))

        mock_send.assert_called_once_with("dev-t1", "kiro_cli", "Do task")
        mock_requests.post.assert_not_called()
        assert result.success is True
        assert result.terminal_id == "dev-t1"
        assert result.output is None
        assert "not waiting" in result.message
        assert "cao agent status dev-t1" in result.message
        assert "cao agent result dev-t1" in result.message
        assert "cao agent cancel --delete dev-t1" in result.message

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    @patch("cli_agent_orchestrator.utils.orchestration._send_direct_input_handoff")
    def test_no_wait_still_fires_on_terminal_id(self, mock_send, mock_create, mock_provider):
        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.return_value = ("dev-t1", "kiro_cli")
        seen = []

        asyncio.run(_handoff_impl("developer", "Do task", wait=False, on_terminal_id=seen.append))

        assert seen == ["dev-t1"]

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_codex_fast_fail_applies_to_no_wait_too(self, mock_create, mock_provider):
        """The codex CAO_TERMINAL_ID guard runs before ANY path branches --
        including --no-wait, which must not create an orphan terminal either."""
        mock_provider.return_value = _ctx("codex")

        with patch.dict(os.environ, {}, clear=True):
            result = asyncio.run(_handoff_impl("developer", "Do task", wait=False))

        assert result.success is False
        assert "CAO_TERMINAL_ID not set" in result.message
        mock_create.assert_not_called()


class TestHandoffSlowCreateSurfacesTerminalId:
    """A slow but successful create must surface its terminal_id. The single
    attempt's budget comes from ``synchronous_create_timeout`` (issue #710);
    starts slower than that are covered by the keyed retry and the lookup in
    TestHandoffCreateTimeoutRecovery."""

    def test_slow_but_successful_create_is_not_killed_client_side(self, monkeypatch):
        """Companion end-to-end sanity check, independent of the budget
        ``synchronous_create_timeout`` derives: a real HTTP round trip (no
        `requests` mocking) against a stand-in server that sleeps past a client
        timeout before answering successfully must still surface the
        terminal_id, not just a clean failure. Uses its own stand-in
        timeout/delay values purely so the test runs in milliseconds -- the
        mechanism is the same at the real derived budget."""
        import http.server
        import threading
        import time

        from cli_agent_orchestrator.utils import orchestration

        created_terminal_ids = []

        class SlowServerHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002 -- matches base signature
                pass

            def do_POST(self):  # noqa: N802 -- stdlib handler naming
                if self.path.split("?", 1)[0] == "/sessions":
                    # Stand-in for cao-server taking a while to finish
                    # provider.initialize(), well inside the client timeout so a
                    # slow CI runner cannot turn it into a spurious timeout.
                    time.sleep(0.3)
                    terminal_id = "term-0001"
                    created_terminal_ids.append(terminal_id)
                    body = json.dumps({"id": terminal_id, "provider": "antigravity_cli"}).encode()
                    self.send_response(201)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                # The --no-wait path also sends the message directly via
                # POST /terminals/{id}/input -- not the create call under test,
                # so just ack it.
                self.send_response(200)
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowServerHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        monkeypatch.setattr(orchestration, "API_BASE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        monkeypatch.setattr(orchestration, "synchronous_create_timeout", lambda *_a, **_k: 3.0)
        # Unset, so handoff takes the new-session POST /sessions branch, the only
        # one the stand-in server implements.
        monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)

        try:
            reported = []
            result = asyncio.run(
                orchestration._handoff_impl(
                    "some-agent-profile",
                    "do the thing",
                    on_terminal_id=reported.append,
                    wait=False,
                )
            )
        finally:
            server.shutdown()
            thread.join(timeout=2)

        assert result.success is True
        assert result.terminal_id == "term-0001"
        assert reported == ["term-0001"]
        assert created_terminal_ids == ["term-0001"]


class TestHandoffCreateTimeoutRecovery:
    """Review on PR #773: a fixed create timeout can never cover every
    provider's real init time, so handoff's synchronous create retries under
    the SAME idempotency key with the full budget each time. The server holds a
    replay until the original provider.initialize() settles, so a recovered
    terminal is also a ready one, and an attempt that never reached the server
    is simply performed again with the full budget."""

    def test_timed_out_create_recovers_the_terminal_only_once_it_is_ready(self, monkeypatch):
        """Real HTTP round trip: the first attempt's client timeout fires while
        the stand-in server is still "initializing"; the keyed retry must
        return the same terminal, and only after initialization finished."""
        import http.server
        import threading
        import time
        from urllib.parse import parse_qs

        from cli_agent_orchestrator.utils import orchestration

        committed = {}
        init_done = {}
        request_count = {"n": 0}
        lock = threading.Lock()

        class ReplayWaitsForInitHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002 -- matches base signature
                pass

            def do_POST(self):  # noqa: N802 -- stdlib handler naming
                path, _, query = self.path.partition("?")
                if path == "/sessions":
                    key = parse_qs(query).get("idempotency_key", [None])[0]
                    with lock:
                        request_count["n"] += 1
                        existing = committed.get(key)
                    if existing is None:
                        # Original create: commit first (as terminal_service
                        # does), then "initialize".
                        terminal_id = "term-recovered"
                        event = threading.Event()
                        with lock:
                            committed[key] = terminal_id
                            init_done[terminal_id] = event
                        time.sleep(1.2)
                        event.set()
                    else:
                        # Replay: held until the original init settles.
                        terminal_id = existing
                        init_done[terminal_id].wait()
                    ready = init_done[terminal_id].is_set()
                    body = json.dumps(
                        {"id": terminal_id, "provider": "antigravity_cli", "ready": ready}
                    ).encode()
                    self.send_response(201)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                # --no-wait direct input: record whether init had finished.
                with lock:
                    self.server.sent_when_ready = all(e.is_set() for e in init_done.values())
                self.send_response(200)
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ReplayWaitsForInitHandler)
        server.sent_when_ready = None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        monkeypatch.setattr(
            orchestration, "API_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}"
        )
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        # The first attempt always times out (init takes 1.2s > 1.0s). The replay
        # starts at ~1.0s and is held only until init settles at ~1.2s, so it
        # uses ~0.2s of its own 1.0s budget: ample headroom on a loaded runner.
        monkeypatch.setattr(orchestration, "synchronous_create_timeout", lambda *_a, **_k: 1.0)
        monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
        try:
            reported = []
            result = asyncio.run(
                orchestration._handoff_impl(
                    "some-agent-profile",
                    "do the thing",
                    on_terminal_id=reported.append,
                    wait=False,
                )
            )
        finally:
            server.shutdown()
            thread.join(timeout=2)

        assert result.success is True
        assert result.terminal_id == "term-recovered"
        assert reported == ["term-recovered"]
        # The timed-out original plus one replay: no second worker.
        assert request_count["n"] == 2
        # Input went in only after initialization had finished.
        assert server.sent_when_ready is True

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_connect_timeout_retry_keeps_the_full_budget_and_key(
        self, mock_create, mock_provider, _nudge
    ):
        """A ConnectTimeout means nothing reached the server, so the retry is a
        fresh create. It must get the same full budget as a first attempt, not
        a shorter recovery budget, and reuse the same idempotency key."""
        import requests

        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.side_effect = [
            requests.exceptions.ConnectTimeout("connect timed out"),
            ("dev-t1", "kiro_cli"),
        ]
        with (
            patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests,
            patch(
                "cli_agent_orchestrator.utils.orchestration.synchronous_create_timeout",
                return_value=(5.0, 430.0),
            ),
        ):
            mock_requests.exceptions = requests.exceptions
            mock_requests.post.return_value = _ok_run_step_response(terminal_id="dev-t1")
            mock_requests.Timeout = requests.Timeout
            result = asyncio.run(
                _handoff_impl("developer", "Do task", on_terminal_id=lambda _t: None)
            )

        assert result.success is True
        assert mock_create.call_count == 2
        timeouts = [c.kwargs["create_timeout"] for c in mock_create.call_args_list]
        keys = {c.kwargs["idempotency_key"] for c in mock_create.call_args_list}
        assert timeouts == [(5.0, 430.0), (5.0, 430.0)]
        assert len(keys) == 1 and None not in keys

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_retries_are_bounded_and_nothing_committed_reports_no_id(
        self, mock_create, mock_provider, _nudge
    ):
        """Every attempt and the final lookup time out or miss: the handoff
        fails as before, with no terminal_id to report."""
        import requests

        from cli_agent_orchestrator.utils.orchestration import _HANDOFF_CREATE_ATTEMPTS

        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.side_effect = requests.exceptions.ReadTimeout("read timed out")
        seen = []
        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.exceptions = requests.exceptions
            mock_requests.Timeout = requests.Timeout
            result = asyncio.run(_handoff_impl("developer", "Do task", on_terminal_id=seen.append))

        assert result.success is False
        assert result.terminal_id is None
        assert seen == []
        # The bounded attempts (3, as the PR documents), then exactly one
        # non-allocating lookup.
        assert _HANDOFF_CREATE_ATTEMPTS == 3
        assert mock_create.call_count == _HANDOFF_CREATE_ATTEMPTS + 1
        flags = [c.kwargs.get("lookup_only", False) for c in mock_create.call_args_list]
        assert flags == [False] * _HANDOFF_CREATE_ATTEMPTS + [True]

    @pytest.mark.parametrize("wait", [True, False])
    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_exhausted_wait_still_reports_the_committed_terminal_id(
        self, mock_create, mock_provider, _nudge, wait
    ):
        """Review on PR #773: an initialization that outlasts every bounded
        attempt must not cost the caller the worker's identity. The id is
        reported for inspection and cleanup, and NO input is sent, because the
        terminal has not finished initializing."""
        import requests

        from cli_agent_orchestrator.utils.orchestration import _HANDOFF_CREATE_ATTEMPTS

        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.side_effect = [
            requests.exceptions.ReadTimeout("read timed out")
        ] * _HANDOFF_CREATE_ATTEMPTS + [("dev-t9", "kiro_cli")]
        seen = []
        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.exceptions = requests.exceptions
            mock_requests.Timeout = requests.Timeout
            result = asyncio.run(
                _handoff_impl("developer", "Do task", on_terminal_id=seen.append, wait=wait)
            )

        assert result.success is False
        assert result.terminal_id == "dev-t9"
        assert "dev-t9" in result.message
        assert seen == ["dev-t9"]
        lookup = mock_create.call_args_list[-1]
        assert lookup.kwargs["lookup_only"] is True
        keys = {c.kwargs["idempotency_key"] for c in mock_create.call_args_list}
        assert len(keys) == 1
        # Neither the direct-input send nor the run-step call happened.
        mock_requests.post.assert_not_called()

    @staticmethod
    def _http_error(status_code, detail=None):
        import requests

        response = requests.Response()
        response.status_code = status_code
        if detail is not None:
            response._content = json.dumps({"detail": detail}).encode()
        return requests.exceptions.HTTPError(f"{status_code} error", response=response)

    @staticmethod
    def _run(mock_create, mock_provider, seen=None):
        import requests

        mock_provider.return_value = _ctx("kiro_cli")
        with patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests:
            mock_requests.exceptions = requests.exceptions
            mock_requests.Timeout = requests.Timeout
            callback = seen.append if seen is not None else (lambda _t: None)
            result = asyncio.run(_handoff_impl("developer", "Do task", on_terminal_id=callback))
        return result, mock_requests

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_failed_original_is_reported_with_its_cause_and_not_retried(
        self, mock_create, mock_provider, _nudge
    ):
        """Review on PR #773: the original create outlives the client timeout
        and then FAILS. The replay answers 424 with the cause. Handoff must
        report that cause and stop: a retry would start a second worker for a
        key whose first one already failed."""
        import requests

        cause = "terminal 'abc12345' for idempotency_key 'k' failed to initialize: boom"
        mock_create.side_effect = [
            requests.exceptions.ReadTimeout("read timed out"),
            self._http_error(424, cause),
        ]
        seen = []
        result, mock_requests = self._run(mock_create, mock_provider, seen)

        assert result.success is False
        assert result.terminal_id is None
        assert "failed to initialize: boom" in result.message
        assert seen == []
        # The timed-out attempt and its replay: no further create, no lookup.
        assert mock_create.call_count == 2
        assert all(not c.kwargs.get("lookup_only") for c in mock_create.call_args_list)
        mock_requests.post.assert_not_called()

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_failed_original_with_a_retained_terminal_reports_its_id(
        self, mock_create, mock_provider, _nudge
    ):
        """Issue #943: a 424 that names the failed original's retained terminal
        (deferred provider cleanup) surfaces that id on the HandoffResult, so the
        operator can delete it. Nothing is sent to it and nothing is retried."""
        import requests

        cause = "terminal 'abc12345' for idempotency_key 'k' failed to initialize: boom"
        error = self._http_error(424, cause)
        error.response._content = json.dumps({"detail": cause, "terminal_id": "abc12345"}).encode()
        mock_create.side_effect = [requests.exceptions.ReadTimeout("read timed out"), error]
        seen = []
        result, mock_requests = self._run(mock_create, mock_provider, seen)

        assert result.success is False
        assert result.terminal_id == "abc12345"
        assert "failed to initialize: boom" in result.message
        assert mock_create.call_count == 2
        assert all(not c.kwargs.get("lookup_only") for c in mock_create.call_args_list)
        mock_requests.post.assert_not_called()

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._claim_ephemeral")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_claim_424_with_a_retained_terminal_reports_its_id(
        self, mock_create, mock_claim, mock_provider, _nudge
    ):
        """Issue #943, claim path: the 424 arrives as a ``_ClaimRefused`` that
        carries the retained terminal, and the HandoffResult surfaces it."""
        import requests

        from cli_agent_orchestrator.utils.orchestration import EphemeralClaim, _ClaimRefused

        mock_claim.return_value = EphemeralClaim("claude_code", [], "claim-1")
        mock_create.side_effect = [
            requests.exceptions.ReadTimeout("read timed out"),
            _ClaimRefused(
                "unexpected_failure",
                "ephemeral launch failed (424)",
                status_code=424,
                terminal_id="abc12345",
            ),
        ]
        result, mock_requests = self._run(mock_create, mock_provider)

        assert result.success is False
        assert result.rule == "unexpected_failure"
        assert result.terminal_id == "abc12345"
        assert mock_create.call_count == 2
        mock_requests.post.assert_not_called()

    @pytest.mark.parametrize("status_code", [500, 400])
    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_other_error_after_a_timeout_is_not_retried_but_id_is_recovered(
        self, mock_create, mock_provider, _nudge, status_code
    ):
        """A retry that collides with the still-running original fails (500 on
        the key, or 400 on the key-derived session name). It is not retried,
        because the same statuses can mean a real failure; one non-allocating
        lookup still recovers the worker the original committed."""
        import requests

        mock_create.side_effect = [
            requests.exceptions.ReadTimeout("read timed out"),
            self._http_error(status_code),
            ("dev-t9", "kiro_cli"),
        ]
        seen = []
        result, mock_requests = self._run(mock_create, mock_provider, seen)

        assert result.success is False
        assert result.terminal_id == "dev-t9"
        assert seen == ["dev-t9"]
        assert mock_create.call_count == 3
        flags = [c.kwargs.get("lookup_only", False) for c in mock_create.call_args_list]
        assert flags == [False, False, True]
        mock_requests.post.assert_not_called()

    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_briefed_timeout_lookup_reuses_normalized_pack(self, mock_create, mock_provider):
        import requests

        mock_provider.return_value = _ctx("kiro_cli")
        mock_create.side_effect = [
            requests.exceptions.ReadTimeout("read timed out"),
            self._http_error(500),
            ("dev-t9", "kiro_cli"),
        ]
        normalized = {"keys": ["safe"], "query": "", "access": "read_write"}
        with (
            patch(
                "cli_agent_orchestrator.services.memory_briefing.check_memory_pack",
                return_value=normalized,
            ),
            patch("cli_agent_orchestrator.utils.orchestration.requests") as mock_requests,
        ):
            mock_requests.exceptions = requests.exceptions
            mock_requests.Timeout = requests.Timeout
            result = asyncio.run(
                _handoff_impl(
                    "developer", "Do task", memory={"keys": ["safe"]}, on_terminal_id=lambda _: None
                )
            )
        assert result.terminal_id == "dev-t9"
        assert len(mock_create.call_args_list) == 3
        assert all(call.kwargs["memory_pack"] == normalized for call in mock_create.call_args_list)

    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_claim_refusal_after_a_timeout_is_unresolved(self, mock_create):
        """With a claim, _create_terminal reports a 500 as _ClaimRefused. After a
        timeout that must still lead to the lookup, not a lost id."""
        import requests

        from cli_agent_orchestrator.utils.orchestration import (
            EphemeralClaim,
            _ClaimRefused,
            _create_handoff_terminal,
            _HandoffCreateUnresolved,
        )

        refusal = _ClaimRefused(
            "unexpected_failure", "ephemeral launch failed (500)", status_code=500
        )
        mock_create.side_effect = [requests.exceptions.ReadTimeout("read timed out"), refusal]
        claim = EphemeralClaim("claude_code", [], "claim-1")

        with pytest.raises(_HandoffCreateUnresolved) as exc_info:
            _create_handoff_terminal(
                "dev",
                None,
                engine=None,
                model=None,
                use_worktree=False,
                idempotency_key="k",
                claim=claim,
            )

        assert exc_info.value.__cause__ is refusal
        assert mock_create.call_count == 2
        assert all(c.kwargs["claim"] is claim for c in mock_create.call_args_list)

    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_claim_424_after_a_timeout_is_the_failed_original(self, mock_create):
        """A 424 means the original failed, with or without a claim: it is
        raised as is, so handoff does not look up and report that worker."""
        import requests

        from cli_agent_orchestrator.utils.orchestration import (
            EphemeralClaim,
            _ClaimRefused,
            _create_handoff_terminal,
        )

        refusal = _ClaimRefused(
            "unexpected_failure", "ephemeral launch failed (424)", status_code=424
        )
        mock_create.side_effect = [requests.exceptions.ReadTimeout("read timed out"), refusal]

        with pytest.raises(_ClaimRefused) as exc_info:
            _create_handoff_terminal(
                "dev",
                None,
                engine=None,
                model=None,
                use_worktree=False,
                idempotency_key="k",
                claim=EphemeralClaim("claude_code", [], "claim-1"),
            )

        assert exc_info.value is refusal
        assert mock_create.call_count == 2
        assert not any(c.kwargs.get("lookup_only") for c in mock_create.call_args_list)

    def test_claim_424_through_the_real_create_keeps_its_status(self, monkeypatch):
        """Both halves of the 424 rule with a claim: ``_create_terminal`` puts the
        HTTP status on its generic refusal, and ``_create_handoff_terminal`` reads
        it. Only the HTTP calls are test doubles here."""
        import requests

        from cli_agent_orchestrator.utils import orchestration
        from cli_agent_orchestrator.utils.orchestration import (
            EphemeralClaim,
            _ClaimRefused,
            _create_handoff_terminal,
        )

        failed = MagicMock(status_code=424)
        failed.json.return_value = {
            "detail": "terminal 'dev-failed' failed to initialize",
            "terminal_id": "dev-failed",
        }
        calls = []

        def post(url, **kwargs):
            calls.append(kwargs.get("params") or {})
            if len(calls) == 1:
                raise requests.exceptions.ReadTimeout("read timed out")
            return failed

        def get(url, **_kwargs):
            # An ephemeral handoff always runs from a supervisor terminal.
            response = MagicMock(status_code=200)
            if url.endswith("/working-directory"):
                response.json.return_value = {"working_directory": "/work"}
            else:
                response.json.return_value = {"provider": "claude_code", "session_name": "cao-s"}
            return response

        monkeypatch.setattr(orchestration, "_current_terminal_id", lambda: "sup-1")
        monkeypatch.setattr(orchestration.requests, "get", get)
        monkeypatch.setattr(orchestration.requests, "post", post)
        monkeypatch.setattr(orchestration, "synchronous_create_timeout", lambda *_a, **_k: 1.0)

        with pytest.raises(_ClaimRefused) as exc_info:
            _create_handoff_terminal(
                "dev",
                None,
                engine=None,
                model=None,
                use_worktree=False,
                idempotency_key="k",
                claim=EphemeralClaim("claude_code", [], "claim-1"),
            )

        assert exc_info.value.status_code == 424
        assert exc_info.value.rule == "unexpected_failure"
        assert exc_info.value.terminal_id == "dev-failed"
        assert len(calls) == 2
        assert not any(params.get("lookup_only") for params in calls)

    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_claim_refusal_on_the_first_attempt_is_raised(self, mock_create):
        from cli_agent_orchestrator.utils.orchestration import (
            EphemeralClaim,
            _ClaimRefused,
            _create_handoff_terminal,
        )

        refusal = _ClaimRefused("not_owner", "not the owner")
        mock_create.side_effect = [refusal]

        with pytest.raises(_ClaimRefused):
            _create_handoff_terminal(
                "dev",
                None,
                engine=None,
                model=None,
                use_worktree=False,
                idempotency_key="k",
                claim=EphemeralClaim("claude_code", [], "claim-1"),
            )
        assert mock_create.call_count == 1

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_error_after_a_timeout_with_nothing_committed_reports_that_error(
        self, mock_create, mock_provider, _nudge
    ):
        import requests

        mock_create.side_effect = [
            requests.exceptions.ReadTimeout("read timed out"),
            self._http_error(500),
            self._http_error(404),  # the lookup finds nothing
        ]
        result, _ = self._run(mock_create, mock_provider)

        assert result.success is False
        assert result.terminal_id is None
        assert "500 error" in result.message
        assert mock_create.call_count == 3

    @patch("cli_agent_orchestrator.utils.orchestration._get_cleanup_nudge", return_value="")
    @patch("cli_agent_orchestrator.utils.orchestration._resolve_handoff_provider")
    @patch("cli_agent_orchestrator.utils.orchestration._create_terminal")
    def test_error_on_the_first_attempt_is_a_plain_failure(
        self, mock_create, mock_provider, _nudge
    ):
        """No earlier timeout means nothing can be committed: no lookup."""
        mock_create.side_effect = [self._http_error(500)]
        result, _ = self._run(mock_create, mock_provider)

        assert result.success is False
        assert result.terminal_id is None
        assert mock_create.call_count == 1
