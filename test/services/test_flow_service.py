"""Tests for flow service."""

import asyncio
import json
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from pydantic import ValidationError

from cli_agent_orchestrator.models.flow import Flow
from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services.flow_service import (
    _get_next_run_time,
    _parse_flow_file,
    add_flow,
    disable_flow,
    enable_flow,
    execute_flow,
    get_flow,
    get_flows_to_run,
    list_flows,
    remove_flow,
)


class TestGetNextRunTime:
    """Tests for _get_next_run_time function."""

    def test_valid_cron_expression(self):
        """Test that valid cron expression returns a datetime."""
        # Every minute
        result = _get_next_run_time("* * * * *")
        assert isinstance(result, datetime)
        # Compare without timezone info
        assert result.replace(tzinfo=None) > datetime.now()

    def test_specific_time_cron(self):
        """Test cron expression for specific time."""
        # Every day at midnight
        result = _get_next_run_time("0 0 * * *")
        assert isinstance(result, datetime)

    def test_invalid_cron_expression(self):
        """Test that invalid cron expression raises error."""
        with pytest.raises(Exception):
            _get_next_run_time("invalid cron")

    def test_weekday_cron(self):
        """Test cron expression for weekdays only."""
        # 9am on weekdays
        result = _get_next_run_time("0 9 * * 1-5")
        assert isinstance(result, datetime)


class TestParseFlowFile:
    """Tests for _parse_flow_file function."""

    def test_parse_valid_flow_file(self):
        """Test parsing a valid flow file with frontmatter."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: test-flow
schedule: "* * * * *"
agent_profile: developer
provider: kiro_cli
---

This is the prompt template.
""")
            f.flush()

            metadata, content = _parse_flow_file(Path(f.name))

            assert metadata["name"] == "test-flow"
            assert metadata["schedule"] == "* * * * *"
            assert metadata["agent_profile"] == "developer"
            assert metadata["provider"] == "kiro_cli"
            assert "prompt template" in content

    def test_parse_flow_file_not_found(self):
        """Test that non-existent file raises error."""
        with pytest.raises(ValueError, match="Flow file not found"):
            _parse_flow_file(Path("/nonexistent/path/flow.md"))

    def test_parse_flow_file_with_script(self):
        """Test parsing flow file with optional script field."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: scripted-flow
schedule: "0 * * * *"
agent_profile: developer
script: ./check.sh
---

Prompt with [[variable]].
""")
            f.flush()

            metadata, content = _parse_flow_file(Path(f.name))

            assert metadata["script"] == "./check.sh"
            assert "[[variable]]" in content

    @patch("cli_agent_orchestrator.services.flow_service.db_create_flow")
    def test_add_flow_validates_explicit_engine_during_model_construction(self, mock_db_create):
        mock_db_create.return_value = Flow(
            name="kas-flow",
            file_path="/path/to/flow.md",
            schedule="0 * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            next_run=datetime.now(),
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: kas-flow
schedule: "0 * * * *"
agent_profile: developer
engine: kas
---

Prompt.
""")
            f.flush()

            flow = add_flow(f.name)

        assert flow.engine == KiroEngine.KAS
        mock_db_create.assert_called_once()

    @patch("cli_agent_orchestrator.services.flow_service.db_create_flow")
    def test_add_flow_omitted_engine_remains_none(self, mock_db_create):
        mock_db_create.return_value = Flow(
            name="v2-default-flow",
            file_path="/path/to/flow.md",
            schedule="0 * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            next_run=datetime.now(),
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: v2-default-flow
schedule: "0 * * * *"
agent_profile: developer
---

Prompt.
""")
            f.flush()

            flow = add_flow(f.name)

        assert flow.engine is None
        mock_db_create.assert_called_once()

    @patch("cli_agent_orchestrator.services.flow_service.db_create_flow")
    def test_add_flow_rejects_invalid_engine_before_registration(self, mock_db_create):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: invalid-engine-flow
schedule: "0 * * * *"
agent_profile: developer
engine: v4
---

Prompt.
""")
            f.flush()

            with pytest.raises(ValidationError, match="engine"):
                add_flow(f.name)

        mock_db_create.assert_not_called()


class TestAddFlow:
    """Tests for add_flow function."""

    @patch("cli_agent_orchestrator.services.flow_service.db_create_flow")
    def test_add_flow_success(self, mock_db_create):
        """Test adding a valid flow."""
        mock_flow = Flow(
            name="test-flow",
            file_path="/path/to/flow.md",
            schedule="* * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            enabled=True,
            next_run=datetime.now(),
        )
        mock_db_create.return_value = mock_flow

        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: test-flow
schedule: "* * * * *"
agent_profile: developer
---

Test prompt.
""")
            f.flush()

            result = add_flow(f.name)

            assert result.name == "test-flow"
            mock_db_create.assert_called_once()

    @patch("cli_agent_orchestrator.services.flow_service.db_create_flow")
    def test_add_flow_accepts_api_safe_dump_frontmatter(self, mock_db_create, tmp_path):
        """A flow file serialized with yaml.safe_dump (the API's new format)
        registers cleanly with a single-line schedule and no script key."""
        mock_db_create.return_value = Flow(
            name="safe-flow",
            file_path="/path/to/flow.md",
            schedule="0 * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            next_run=datetime.now(),
        )
        file_path = tmp_path / "safe.flow.md"
        file_path.write_text(
            "---\n"
            + yaml.safe_dump(
                {
                    "name": "safe-flow",
                    "schedule": "0 * * * *",
                    "agent_profile": "developer",
                    "provider": "kiro_cli",
                },
                sort_keys=False,
            )
            + "---\n"
            + "Prompt body."
        )

        flow = add_flow(str(file_path))

        assert flow.name == "safe-flow"
        assert flow.schedule == "0 * * * *"
        assert flow.script == ""
        mock_db_create.assert_called_once()

    def test_add_flow_missing_required_field(self):
        """Test that missing required field raises error."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: incomplete-flow
---

Missing schedule and agent_profile.
""")
            f.flush()

            with pytest.raises(ValueError, match="Missing required field"):
                add_flow(f.name)

    def test_add_flow_invalid_name(self):
        """Test that invalid flow name raises error."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: my/invalid flow\nschedule: '* * * * *'\nagent_profile: developer\n---\nPrompt.\n"
            )
            f.flush()

            with pytest.raises(ValueError, match="Invalid flow name"):
                add_flow(f.name)

    def test_add_flow_invalid_cron(self):
        """Test that invalid cron expression raises error."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: bad-cron-flow
schedule: "not a cron"
agent_profile: developer
---

Test prompt.
""")
            f.flush()

            with pytest.raises(ValueError, match="Invalid cron expression"):
                add_flow(f.name)

    @patch("cli_agent_orchestrator.services.flow_service.db_create_flow")
    def test_add_flow_with_optional_provider(self, mock_db_create):
        """Test adding flow with custom provider."""
        mock_flow = Flow(
            name="custom-provider-flow",
            file_path="/path/to/flow.md",
            schedule="0 9 * * *",
            agent_profile="developer",
            provider="claude_code",
            enabled=True,
            next_run=datetime.now(),
        )
        mock_db_create.return_value = mock_flow

        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: custom-provider-flow
schedule: "0 9 * * *"
agent_profile: developer
provider: claude_code
---

Test prompt.
""")
            f.flush()

            result = add_flow(f.name)
            assert result.provider == "claude_code"


class TestListFlows:
    """Tests for list_flows function."""

    @patch("cli_agent_orchestrator.services.flow_service.db_list_flows")
    def test_list_flows_returns_all(self, mock_db_list):
        """Test that list_flows returns all flows."""
        mock_flows = [
            Flow(
                name="flow1",
                file_path="/path1",
                schedule="* * * * *",
                agent_profile="dev",
                provider="kiro_cli",
                enabled=True,
                next_run=datetime.now(),
            ),
            Flow(
                name="flow2",
                file_path="/path2",
                schedule="0 * * * *",
                agent_profile="dev",
                provider="kiro_cli",
                enabled=False,
                next_run=datetime.now(),
            ),
        ]
        mock_db_list.return_value = mock_flows

        result = list_flows()

        assert len(result) == 2
        assert result[0].name == "flow1"
        assert result[1].name == "flow2"

    @patch("cli_agent_orchestrator.services.flow_service.db_list_flows")
    def test_list_flows_empty(self, mock_db_list):
        """Test list_flows with no flows."""
        mock_db_list.return_value = []

        result = list_flows()

        assert result == []

    @patch("cli_agent_orchestrator.services.flow_service.db_list_flows")
    def test_list_flows_isolates_invalid_engine_metadata(self, mock_db_list, tmp_path, caplog):
        """Invalid engine metadata must not prevent other flows from loading."""
        flows = []
        for name, engine in (
            ("v2-flow", "v2"),
            ("invalid-flow", "v4"),
            ("kas-flow", "kas"),
        ):
            file_path = tmp_path / f"{name}.md"
            file_path.write_text(f"---\nname: {name}\nengine: {engine}\n---\nPrompt for {name}.\n")
            flows.append(
                Flow(
                    name=name,
                    file_path=str(file_path),
                    schedule="0 * * * *",
                    agent_profile="developer",
                    provider="kiro_cli",
                    next_run=datetime.now(),
                )
            )
        mock_db_list.return_value = flows

        result = list_flows()

        assert [(flow.name, flow.engine) for flow in result] == [
            ("v2-flow", KiroEngine.V2),
            ("invalid-flow", None),
            ("kas-flow", KiroEngine.V3),
        ]
        assert "Ignoring invalid engine metadata for flow invalid-flow" in caplog.text


class TestGetFlow:
    """Tests for get_flow function."""

    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    def test_get_flow_exists(self, mock_db_get):
        """Test getting an existing flow."""
        mock_flow = Flow(
            name="test-flow",
            file_path="/path/flow.md",
            schedule="* * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            enabled=True,
            next_run=datetime.now(),
        )
        mock_db_get.return_value = mock_flow

        result = get_flow("test-flow")

        assert result.name == "test-flow"
        mock_db_get.assert_called_once_with("test-flow")

    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    def test_get_flow_not_found(self, mock_db_get):
        """Test getting a non-existent flow raises error."""
        mock_db_get.return_value = None

        with pytest.raises(ValueError, match="Flow 'nonexistent' not found"):
            get_flow("nonexistent")


class TestRemoveFlow:
    """Tests for remove_flow function."""

    @patch("cli_agent_orchestrator.services.flow_service.db_delete_flow")
    def test_remove_flow_success(self, mock_db_delete):
        """Test removing an existing flow."""
        mock_db_delete.return_value = True

        result = remove_flow("test-flow")

        assert result is True
        mock_db_delete.assert_called_once_with("test-flow")

    @patch("cli_agent_orchestrator.services.flow_service.db_delete_flow")
    def test_remove_flow_not_found(self, mock_db_delete):
        """Test removing a non-existent flow raises error."""
        mock_db_delete.return_value = False

        with pytest.raises(ValueError, match="Flow 'nonexistent' not found"):
            remove_flow("nonexistent")


class TestDisableFlow:
    """Tests for disable_flow function."""

    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_enabled")
    def test_disable_flow_success(self, mock_db_update):
        """Test disabling an existing flow."""
        mock_db_update.return_value = True

        result = disable_flow("test-flow")

        assert result is True
        mock_db_update.assert_called_once_with("test-flow", enabled=False)

    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_enabled")
    def test_disable_flow_not_found(self, mock_db_update):
        """Test disabling a non-existent flow raises error."""
        mock_db_update.return_value = False

        with pytest.raises(ValueError, match="Flow 'nonexistent' not found"):
            disable_flow("nonexistent")


class TestEnableFlow:
    """Tests for enable_flow function."""

    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_enabled")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    def test_enable_flow_success(self, mock_db_get, mock_db_update):
        """Test enabling an existing flow."""
        mock_flow = Flow(
            name="test-flow",
            file_path="/path/flow.md",
            schedule="* * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            enabled=False,
            next_run=datetime.now(),
        )
        mock_db_get.return_value = mock_flow
        mock_db_update.return_value = True

        result = enable_flow("test-flow")

        assert result is True
        mock_db_update.assert_called_once()
        # Verify enabled=True was passed
        call_args = mock_db_update.call_args
        assert call_args[1]["enabled"] is True

    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    def test_enable_flow_not_found(self, mock_db_get):
        """Test enabling a non-existent flow raises error."""
        mock_db_get.return_value = None

        with pytest.raises(ValueError, match="Flow 'nonexistent' not found"):
            enable_flow("nonexistent")


class TestExecuteFlow:
    """Tests for execute_flow function."""

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_rejects_invalid_engine_instead_of_running_v2(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_create_terminal,
        mock_send_input,
    ):
        """A flow file hand-edited to an invalid engine fails rather than
        silently degrading to the v2 default (listing stays tolerant)."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: bad-engine-flow
schedule: "* * * * *"
agent_profile: developer
engine: kasx
---

Prompt body.
""")
            f.flush()
            flow_path = f.name

        mock_db_get.return_value = Flow(
            name="bad-engine-flow",
            file_path=flow_path,
            schedule="* * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            script="",
            enabled=True,
            next_run=datetime.now(),
        )
        mock_get_backend.return_value.session_exists.return_value = False

        with pytest.raises(ValueError, match="Invalid Kiro engine"):
            await execute_flow("bad-engine-flow")

        mock_create_terminal.assert_not_called()
        mock_send_input.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_without_script(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_create_terminal,
        mock_send_input,
    ):
        """Test executing a flow without a script."""
        # Create temp flow file
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("""---
name: simple-flow
schedule: "* * * * *"
agent_profile: developer
---

Simple prompt without variables.
""")
            f.flush()
            flow_path = f.name

        mock_flow = Flow(
            name="simple-flow",
            file_path=flow_path,
            schedule="* * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            script="",
            enabled=True,
            next_run=datetime.now(),
        )
        mock_db_get.return_value = mock_flow
        mock_get_backend.return_value.session_exists.return_value = False

        mock_terminal = MagicMock()
        mock_terminal.id = "terminal-123"
        mock_create_terminal.return_value = mock_terminal

        result = await execute_flow("simple-flow")

        assert result is True
        mock_create_terminal.assert_called_once()
        mock_send_input.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.subprocess.run")
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_with_script_execute_true(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_create_terminal,
        mock_send_input,
        mock_subprocess,
    ):
        """Test executing a flow with script that returns execute=true."""
        # Create temp flow file and script
        with tempfile.TemporaryDirectory() as tmpdir:
            flow_path = Path(tmpdir) / "flow.md"
            script_path = Path(tmpdir) / "check.sh"

            flow_path.write_text("""---
name: scripted-flow
schedule: "* * * * *"
agent_profile: developer
script: ./check.sh
---

Value is [[value]].
""")
            script_path.write_text("#!/bin/bash\necho 'test'")
            script_path.chmod(0o755)

            mock_flow = Flow(
                name="scripted-flow",
                file_path=str(flow_path),
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                script="./check.sh",
                enabled=True,
                next_run=datetime.now(),
            )
            mock_db_get.return_value = mock_flow
            mock_get_backend.return_value.session_exists.return_value = False

            # Mock script output
            mock_subprocess.return_value = MagicMock(
                returncode=0,
                stdout=json.dumps({"execute": True, "output": {"value": "42"}}),
                stderr="",
            )

            mock_terminal = MagicMock()
            mock_terminal.id = "terminal-123"
            mock_create_terminal.return_value = mock_terminal

            result = await execute_flow("scripted-flow")

            assert result is True
            mock_subprocess.assert_called_once()
            mock_send_input.assert_called_once()
            # Verify the rendered prompt contains the variable value
            call_args = mock_send_input.call_args
            assert "42" in call_args[0][1]

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.subprocess.run")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_with_script_execute_false(
        self, mock_db_get, mock_update_times, mock_subprocess
    ):
        """Test executing a flow with script that returns execute=false."""
        with tempfile.TemporaryDirectory() as tmpdir:
            flow_path = Path(tmpdir) / "flow.md"
            script_path = Path(tmpdir) / "check.sh"

            flow_path.write_text("""---
name: skip-flow
schedule: "* * * * *"
agent_profile: developer
script: ./check.sh
---

Prompt.
""")
            script_path.write_text("#!/bin/bash\necho 'test'")
            script_path.chmod(0o755)

            mock_flow = Flow(
                name="skip-flow",
                file_path=str(flow_path),
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                script="./check.sh",
                enabled=True,
                next_run=datetime.now(),
            )
            mock_db_get.return_value = mock_flow

            # Mock script output with execute=false
            mock_subprocess.return_value = MagicMock(
                returncode=0,
                stdout=json.dumps({"execute": False, "output": {}}),
                stderr="",
            )

            result = await execute_flow("skip-flow")

            assert result is False  # Flow was skipped

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_not_found(self, mock_db_get):
        """Test executing a non-existent flow raises error."""
        mock_db_get.return_value = None

        with pytest.raises(ValueError, match="Flow 'nonexistent' not found"):
            await execute_flow("nonexistent")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.subprocess.run")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_script_fails(self, mock_db_get, mock_subprocess):
        """Test that script failure raises error."""
        with tempfile.TemporaryDirectory() as tmpdir:
            flow_path = Path(tmpdir) / "flow.md"
            script_path = Path(tmpdir) / "check.sh"

            flow_path.write_text("""---
name: fail-flow
schedule: "* * * * *"
agent_profile: developer
script: ./check.sh
---

Prompt.
""")
            script_path.write_text("#!/bin/bash\nexit 1")
            script_path.chmod(0o755)

            mock_flow = Flow(
                name="fail-flow",
                file_path=str(flow_path),
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                script="./check.sh",
                enabled=True,
                next_run=datetime.now(),
            )
            mock_db_get.return_value = mock_flow

            mock_subprocess.return_value = MagicMock(returncode=1, stdout="", stderr="Script error")

            with pytest.raises(ValueError, match="Script failed"):
                await execute_flow("fail-flow")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.subprocess.run")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_script_invalid_json(self, mock_db_get, mock_subprocess):
        """Test that invalid JSON from script raises error."""
        with tempfile.TemporaryDirectory() as tmpdir:
            flow_path = Path(tmpdir) / "flow.md"
            script_path = Path(tmpdir) / "check.sh"

            flow_path.write_text("""---
name: bad-json-flow
schedule: "* * * * *"
agent_profile: developer
script: ./check.sh
---

Prompt.
""")
            script_path.write_text("#!/bin/bash\necho 'not json'")
            script_path.chmod(0o755)

            mock_flow = Flow(
                name="bad-json-flow",
                file_path=str(flow_path),
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                script="./check.sh",
                enabled=True,
                next_run=datetime.now(),
            )
            mock_db_get.return_value = mock_flow

            mock_subprocess.return_value = MagicMock(
                returncode=0, stdout="not valid json", stderr=""
            )

            with pytest.raises(ValueError, match="not valid JSON"):
                await execute_flow("bad-json-flow")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.subprocess.run")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_script_dispatches_via_to_thread(
        self, mock_db_get, mock_update_times, mock_subprocess, tmp_path
    ):
        """#874: the flow script can run for up to its 30s timeout, and execute_flow
        runs on the shared event loop. Pin the asyncio.to_thread dispatch so a slow or
        hanging script cannot stall every other request to cao-server."""
        from cli_agent_orchestrator.services import flow_service

        flow_path = tmp_path / "flow.md"
        flow_path.write_text(
            "---\nname: pin-script\nschedule: '* * * * *'\nagent_profile: developer\n"
            "script: ./check.sh\n---\nPrompt.\n"
        )
        (tmp_path / "check.sh").write_text("#!/bin/bash\n")
        mock_db_get.return_value = Flow(
            name="pin-script",
            file_path=str(flow_path),
            schedule="* * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            script="./check.sh",
            enabled=True,
            next_run=datetime.now(),
        )
        mock_subprocess.return_value = MagicMock(
            returncode=0, stdout=json.dumps({"execute": False, "output": {}}), stderr=""
        )

        with patch(
            "cli_agent_orchestrator.services.flow_service.asyncio.to_thread",
            wraps=asyncio.to_thread,
        ) as mock_to_thread:
            result = await execute_flow("pin-script")
            script_calls = [
                c for c in mock_to_thread.call_args_list if c.args[0] is flow_service.subprocess.run
            ]

        assert result is False
        assert script_calls, "the flow script was never dispatched via to_thread"
        assert script_calls[0].args[1] == [str(tmp_path / "check.sh")]

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.status_monitor")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_skips_when_session_busy(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_status_monitor,
        mock_create_terminal,
        mock_send_input,
    ):
        """Session exists with a PROCESSING terminal — flow should skip."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: busy-flow\nschedule: '* * * * *'\nagent_profile: developer\n---\nPrompt.\n"
            )
            f.flush()
            mock_flow = Flow(
                name="busy-flow",
                file_path=f.name,
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                script="",
                enabled=True,
                next_run=datetime.now(),
            )
        mock_db_get.return_value = mock_flow
        mock_get_backend.return_value.session_exists.return_value = True
        mock_list_terminals.return_value = [{"id": "t1", "agent_profile": "developer"}]
        # Conductor terminal reports PROCESSING via the status monitor → busy.
        mock_status_monitor.get_status.return_value = TerminalStatus.PROCESSING

        result = await execute_flow("busy-flow")

        assert result is False
        mock_create_terminal.assert_not_called()
        mock_get_backend.return_value.kill_session.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.status_monitor")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_busy_check_consults_the_conductor_not_a_worker(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_status_monitor,
        mock_create_terminal,
        mock_send_input,
    ):
        """The busy check must read index 0, the conductor — not any other terminal.

        This is the consumer of ``list_terminals_by_session``'s oldest-first
        contract with real blast radius. If the read's order changed so that a
        quiet WORKER landed at index 0, the busy check would consult the worker,
        pass, and let the ``kill_session`` below tear down a session whose
        conductor is mid-run. A busy conductor followed by an idle worker is the
        arrangement that catches it: asserting only "skips when busy" would pass
        even if the wrong terminal were consulted, so this pins WHICH id is read.
        """
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: conductor-flow\nschedule: '* * * * *'\n"
                "agent_profile: supervisor\n---\nPrompt.\n"
            )
            f.flush()
            mock_flow = Flow(
                name="conductor-flow",
                file_path=f.name,
                schedule="* * * * *",
                agent_profile="supervisor",
                provider="kiro_cli",
                script="",
                enabled=True,
                next_run=datetime.now(),
            )
        mock_db_get.return_value = mock_flow
        mock_get_backend.return_value.session_exists.return_value = True
        # Oldest first: the conductor, then a worker it spawned.
        mock_list_terminals.return_value = [
            {"id": "conductor", "agent_profile": "supervisor"},
            {"id": "worker", "agent_profile": "developer"},
        ]
        busy_by_id = {"conductor": TerminalStatus.PROCESSING, "worker": TerminalStatus.IDLE}
        mock_status_monitor.get_status.side_effect = lambda tid: busy_by_id[tid]

        result = await execute_flow("conductor-flow")

        assert result is False, "a busy conductor must block flow recycling"
        mock_get_backend.return_value.kill_session.assert_not_called()
        # The whole point: the conductor's id was consulted, and ONLY it --
        # assert_called_once_with also pins the docstring's "only check the
        # first (conductor) terminal", which an index into call_args_list would
        # miss, and it does not break if the call ever becomes keyword-style.
        mock_status_monitor.get_status.assert_called_once_with("conductor")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.status_monitor")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_busy_check_dispatches_via_to_thread(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_status_monitor,
        mock_create_terminal,
        mock_send_input,
    ):
        """#558: the conductor busy check reads status_monitor.get_status(), which for a
        PROCESSING terminal can fork a real tmux capture-pane subprocess (the
        stale-PROCESSING fallback), and execute_flow runs on the shared event loop. Pin
        the asyncio.to_thread dispatch -- the busy tests above mock the status monitor
        and cannot see HOW the check was called."""
        from cli_agent_orchestrator.services import flow_service

        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: pin-flow\nschedule: '* * * * *'\nagent_profile: developer\n---\nPrompt.\n"
            )
            f.flush()
            mock_flow = Flow(
                name="pin-flow",
                file_path=f.name,
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                script="",
                enabled=True,
                next_run=datetime.now(),
            )
        mock_db_get.return_value = mock_flow
        mock_get_backend.return_value.session_exists.return_value = True
        mock_list_terminals.return_value = [{"id": "t1", "agent_profile": "developer"}]
        mock_status_monitor.get_status.return_value = TerminalStatus.PROCESSING

        with patch(
            "cli_agent_orchestrator.services.flow_service.asyncio.to_thread",
            wraps=asyncio.to_thread,
        ) as mock_to_thread:
            result = await execute_flow("pin-flow")
            busy_calls = [
                c
                for c in mock_to_thread.call_args_list
                if c.args[0] == flow_service._is_terminal_busy
            ]

        assert result is False
        assert busy_calls, "_is_terminal_busy was never dispatched via to_thread"
        assert busy_calls[0].args[1] == "t1"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.provider_manager")
    @patch("cli_agent_orchestrator.services.flow_service.status_monitor")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_kills_idle_session_and_proceeds(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_status_monitor,
        mock_provider_manager,
        mock_create_terminal,
        mock_send_input,
        mock_delete_terminals,
    ):
        """Session exists with an IDLE terminal — flow should kill and proceed."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: idle-flow\nschedule: '* * * * *'\nagent_profile: developer\n---\nPrompt.\n"
            )
            f.flush()
            mock_flow = Flow(
                name="idle-flow",
                file_path=f.name,
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                script="",
                enabled=True,
                next_run=datetime.now(),
            )
        mock_db_get.return_value = mock_flow
        mock_get_backend.return_value.session_exists.return_value = True
        mock_list_terminals.return_value = [{"id": "t1"}]
        # Conductor terminal reports IDLE → not busy, so flow recycles the session.
        mock_status_monitor.get_status.return_value = TerminalStatus.IDLE
        mock_terminal = MagicMock()
        mock_terminal.id = "terminal-123"
        mock_create_terminal.return_value = mock_terminal
        lifecycle: list[str] = []
        mock_get_backend.return_value.kill_session.side_effect = lambda *_: lifecycle.append("kill")
        mock_provider_manager.cleanup_provider.side_effect = lambda *_: lifecycle.append("cleanup")

        result = await execute_flow("idle-flow")

        assert result is True
        mock_get_backend.return_value.kill_session.assert_called_once()
        mock_provider_manager.cleanup_provider.assert_called_once_with("t1")
        assert lifecycle == ["kill", "cleanup"]
        mock_create_terminal.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.provider_manager")
    @patch("cli_agent_orchestrator.services.flow_service.status_monitor")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_retains_rows_when_cleanup_is_deferred(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_status_monitor,
        mock_provider_manager,
        mock_create_terminal,
        mock_send_input,
        mock_delete_terminals,
    ):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: deferred-cleanup-flow\nschedule: '* * * * *'\nagent_profile: developer\n---\nPrompt.\n"
            )
            f.flush()
            mock_flow = Flow(
                name="deferred-cleanup-flow",
                file_path=f.name,
                schedule="* * * * *",
                agent_profile="developer",
                provider="grok_cli",
                script="",
                enabled=True,
                next_run=datetime.now(),
            )
        mock_db_get.return_value = mock_flow
        mock_get_backend.return_value.session_exists.return_value = True
        mock_list_terminals.return_value = [{"id": "grok-worker"}]
        mock_status_monitor.get_status.return_value = TerminalStatus.IDLE
        mock_provider_manager.cleanup_provider.return_value = False

        assert await execute_flow("deferred-cleanup-flow") is False
        mock_delete_terminals.assert_not_called()
        mock_create_terminal.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("session_alive", [True, False])
    @patch("cli_agent_orchestrator.services.flow_service.fifo_manager")
    @patch("cli_agent_orchestrator.services.flow_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.provider_manager")
    @patch("cli_agent_orchestrator.services.flow_service.status_monitor")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_retains_rows_when_a_reader_does_not_stop(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_status_monitor,
        mock_provider_manager,
        mock_create_terminal,
        mock_send_input,
        mock_delete_terminals,
        mock_fifo_manager,
        session_alive,
    ):
        """A reader stop that fails keeps that row, in both recycle branches (#745).

        The row is the reader's retry handle; the flow still starts its new run.
        """
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: stuck-reader-flow\nschedule: '* * * * *'\nagent_profile: developer\n---\nPrompt.\n"
            )
            f.flush()
            mock_flow = Flow(
                name="stuck-reader-flow",
                file_path=f.name,
                schedule="* * * * *",
                agent_profile="developer",
                provider="mock_cli",
                script="",
                enabled=True,
                next_run=datetime.now(),
            )
        mock_db_get.return_value = mock_flow
        mock_get_backend.return_value.session_exists.return_value = session_alive
        mock_list_terminals.return_value = [{"id": "ffff0005"}]
        mock_status_monitor.get_status.return_value = TerminalStatus.IDLE
        mock_provider_manager.cleanup_provider.return_value = True
        mock_fifo_manager.stop_reader.return_value = False  # timed out

        mock_create_terminal.return_value = MagicMock(id="ffff0006")
        await execute_flow("stuck-reader-flow")
        mock_fifo_manager.stop_reader.assert_called_once_with("ffff0005")
        for call in mock_delete_terminals.call_args_list:
            assert "ffff0005" not in call.args[0]
        mock_create_terminal.assert_called_once()
        from cli_agent_orchestrator.services import terminal_service

        terminal_service.forget_stream_lifecycle("ffff0005")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.provider_manager")
    @patch("cli_agent_orchestrator.services.flow_service.status_monitor")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_retries_retained_rows_before_recreating_missing_session(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_status_monitor,
        mock_provider_manager,
        mock_create_terminal,
        mock_send_input,
        mock_delete_terminals,
    ):
        """A vanished flow session must not orphan a deferred Grok cleanup row."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: retry-flow\nschedule: '* * * * *'\nagent_profile: developer\n---\nPrompt.\n"
            )
            f.flush()
            mock_db_get.return_value = Flow(
                name="retry-flow",
                file_path=f.name,
                schedule="* * * * *",
                agent_profile="developer",
                provider="grok_cli",
                script="",
                enabled=True,
                next_run=datetime.now(),
            )
        mock_get_backend.return_value.session_exists.return_value = False
        mock_list_terminals.return_value = [{"id": "retained-grok"}]
        mock_provider_manager.cleanup_provider.return_value = False

        assert await execute_flow("retry-flow") is False
        mock_provider_manager.cleanup_provider.assert_called_once_with("retained-grok")
        mock_delete_terminals.assert_not_called()
        mock_create_terminal.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.provider_manager")
    @patch("cli_agent_orchestrator.services.flow_service.status_monitor")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_handles_unknown_provider_as_non_busy(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_status_monitor,
        mock_provider_manager,
        mock_create_terminal,
        mock_send_input,
        mock_delete_terminals,
    ):
        """Status lookup raises (unknown terminal) — treated as non-busy, flow proceeds."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: orphan-provider-flow\nschedule: '* * * * *'\nagent_profile: developer\n---\nPrompt.\n"
            )
            f.flush()
            mock_flow = Flow(
                name="orphan-provider-flow",
                file_path=f.name,
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                script="",
                enabled=True,
                next_run=datetime.now(),
            )
        mock_db_get.return_value = mock_flow
        mock_get_backend.return_value.session_exists.return_value = True
        mock_list_terminals.return_value = [{"id": "t1"}]
        # Status monitor cannot resolve the orphaned terminal → _is_terminal_busy
        # swallows the error and treats it as non-busy, so the flow proceeds.
        mock_status_monitor.get_status.side_effect = ValueError("unknown terminal")
        mock_terminal = MagicMock()
        mock_terminal.id = "terminal-123"
        mock_create_terminal.return_value = mock_terminal

        result = await execute_flow("orphan-provider-flow")

        assert result is True
        mock_get_backend.return_value.kill_session.assert_called_once()
        mock_create_terminal.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.flow_service.delete_terminals_by_ids")
    @patch("cli_agent_orchestrator.services.flow_service.send_input")
    @patch("cli_agent_orchestrator.services.flow_service.create_terminal")
    @patch("cli_agent_orchestrator.services.flow_service.provider_manager")
    @patch("cli_agent_orchestrator.services.flow_service.status_monitor")
    @patch("cli_agent_orchestrator.services.flow_service.list_current_session_terminals")
    @patch("cli_agent_orchestrator.services.flow_service.get_backend")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_execute_flow_kills_orphaned_session(
        self,
        mock_db_get,
        mock_update_times,
        mock_get_backend,
        mock_list_terminals,
        mock_status_monitor,
        mock_provider_manager,
        mock_create_terminal,
        mock_send_input,
        mock_delete_terminals,
    ):
        """Session exists but has no terminals — flow should kill and proceed without checking status."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write(
                "---\nname: empty-session-flow\nschedule: '* * * * *'\nagent_profile: developer\n---\nPrompt.\n"
            )
            f.flush()
            mock_flow = Flow(
                name="empty-session-flow",
                file_path=f.name,
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                script="",
                enabled=True,
                next_run=datetime.now(),
            )
        mock_db_get.return_value = mock_flow
        mock_get_backend.return_value.session_exists.return_value = True
        mock_list_terminals.return_value = []
        mock_terminal = MagicMock()
        mock_terminal.id = "terminal-123"
        mock_create_terminal.return_value = mock_terminal

        result = await execute_flow("empty-session-flow")

        assert result is True
        mock_get_backend.return_value.kill_session.assert_called_once()
        mock_create_terminal.assert_called_once()
        # No conductor terminal exists, so the busy check never queries status.
        mock_status_monitor.get_status.assert_not_called()


class TestExecuteFlowAdvancesScheduleOnFailure:
    """Regression for #874: a failed run must still move ``next_run`` forward.

    Otherwise the flow stays due and flow_daemon re-runs it on every 60s poll
    instead of on its cron schedule.
    """

    @staticmethod
    def _write_flow(tmp_path, engine_line=""):
        flow_path = tmp_path / "flow.md"
        flow_path.write_text(
            "---\nname: weekly\nschedule: '0 9 * * 1'\nagent_profile: developer\n"
            f"script: ./check.sh\n{engine_line}---\n\nPrompt.\n"
        )
        return flow_path

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "case",
        [
            "exit_code",
            "invalid_json",
            "missing_execute",
            "timeout",
            "script_missing",
            "invalid_engine",
        ],
    )
    @patch("cli_agent_orchestrator.services.flow_service.subprocess.run")
    @patch("cli_agent_orchestrator.services.flow_service.db_update_flow_run_times")
    @patch("cli_agent_orchestrator.services.flow_service.db_get_flow")
    async def test_failed_run_advances_next_run(
        self, mock_db_get, mock_update_times, mock_subprocess, case, tmp_path
    ):
        flow_path = self._write_flow(
            tmp_path, engine_line="engine: bogus\n" if case == "invalid_engine" else ""
        )
        if case != "script_missing":
            (tmp_path / "check.sh").write_text("#!/bin/bash\n")
        mock_db_get.return_value = Flow(
            name="weekly",
            file_path=str(flow_path),
            schedule="0 9 * * 1",
            agent_profile="developer",
            provider="kiro_cli",
            script="./check.sh",
            enabled=True,
            next_run=datetime.now(),
        )
        if case == "timeout":
            mock_subprocess.side_effect = subprocess.TimeoutExpired(cmd="check.sh", timeout=30)
        else:
            stdout = {
                "exit_code": "",
                "invalid_json": "not json",
                "missing_execute": json.dumps({"output": {}}),
            }.get(case, "")
            mock_subprocess.return_value = MagicMock(
                returncode=1 if case == "exit_code" else 0, stdout=stdout, stderr="boom"
            )

        # _get_next_run_time returns an aware datetime in the local zone.
        before = datetime.now().astimezone()
        with pytest.raises((ValueError, subprocess.TimeoutExpired)):
            await execute_flow("weekly")

        mock_update_times.assert_called_once()
        assert mock_update_times.call_args.kwargs["next_run"] > before


class TestGetFlowsToRun:
    """Tests for get_flows_to_run function."""

    @patch("cli_agent_orchestrator.services.flow_service.db_get_flows_to_run")
    def test_get_flows_to_run_returns_due_flows(self, mock_db_get):
        """Test that get_flows_to_run returns flows that are due."""
        mock_flows = [
            Flow(
                name="due-flow",
                file_path="/path/flow.md",
                schedule="* * * * *",
                agent_profile="developer",
                provider="kiro_cli",
                enabled=True,
                next_run=datetime.now(),
            )
        ]
        mock_db_get.return_value = mock_flows

        result = get_flows_to_run()

        assert len(result) == 1
        assert result[0].name == "due-flow"

    @patch("cli_agent_orchestrator.services.flow_service.db_get_flows_to_run")
    def test_get_flows_to_run_empty(self, mock_db_get):
        """Test get_flows_to_run with no due flows."""
        mock_db_get.return_value = []

        result = get_flows_to_run()

        assert result == []
