"""Tests for flow management API endpoints."""

from datetime import datetime
from unittest.mock import AsyncMock, patch

import frontmatter
import pytest
import yaml

from cli_agent_orchestrator.models.flow import Flow
from cli_agent_orchestrator.providers.kiro_identity import KiroAgentIdentityError


@pytest.fixture
def sample_flow():
    """Create a sample Flow for testing."""
    return Flow(
        name="test-flow",
        file_path="/path/to/test-flow.flow.md",
        schedule="0 * * * *",
        agent_profile="developer",
        provider="kiro_cli",
        script="",
        last_run=None,
        next_run=datetime(2026, 4, 1, 12, 0, 0),
        enabled=True,
    )


@pytest.fixture
def sample_flows(sample_flow):
    """Create a list of sample Flows for testing."""
    return [
        sample_flow,
        Flow(
            name="second-flow",
            file_path="/path/to/second-flow.flow.md",
            schedule="0 9 * * 1-5",
            agent_profile="reviewer",
            provider="claude_code",
            script="",
            last_run=datetime(2026, 3, 9, 9, 0, 0),
            next_run=datetime(2026, 3, 10, 9, 0, 0),
            enabled=False,
        ),
    ]


class TestListFlows:
    """Tests for GET /flows endpoint."""

    def test_list_flows_returns_all(self, client, sample_flows):
        """GET /flows returns a list of all flows."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.list_flows.return_value = sample_flows

            response = client.get("/flows")

            assert response.status_code == 200
            data = response.json()
            assert len(data) == 2
            assert data[0]["name"] == "test-flow"
            assert data[1]["name"] == "second-flow"

    def test_list_flows_empty(self, client):
        """GET /flows returns empty list when no flows exist."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.list_flows.return_value = []

            response = client.get("/flows")

            assert response.status_code == 200
            assert response.json() == []

    def test_list_flows_server_error(self, client):
        """GET /flows returns 500 on internal error."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.list_flows.side_effect = Exception("DB connection failed")

            response = client.get("/flows")

            assert response.status_code == 500
            assert "Failed to list flows" in response.json()["detail"]


class TestGetFlow:
    """Tests for GET /flows/{name} endpoint."""

    def test_get_flow_found(self, client, sample_flow):
        """GET /flows/{name} returns the specified flow."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.get_flow.return_value = sample_flow

            response = client.get("/flows/test-flow")

            assert response.status_code == 200
            data = response.json()
            assert data["name"] == "test-flow"
            assert data["schedule"] == "0 * * * *"
            assert data["agent_profile"] == "developer"
            mock_svc.get_flow.assert_called_once_with("test-flow")

    def test_get_flow_not_found(self, client):
        """GET /flows/{name} returns 404 for nonexistent flow."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.get_flow.side_effect = ValueError("Flow 'nonexistent' not found")

            response = client.get("/flows/nonexistent")

            assert response.status_code == 404
            assert "not found" in response.json()["detail"]

    def test_get_flow_server_error(self, client):
        """GET /flows/{name} returns 500 on internal error."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.get_flow.side_effect = Exception("Unexpected error")

            response = client.get("/flows/test-flow")

            assert response.status_code == 500
            assert "Failed to get flow" in response.json()["detail"]


class TestCreateFlow:
    """Tests for POST /flows endpoint."""

    def test_create_flow_returns_201(self, client, sample_flow):
        """POST /flows creates a flow and returns 201."""
        with (
            patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc,
            patch("cli_agent_orchestrator.api.main.CAO_HOME_DIR") as mock_home,
            patch("cli_agent_orchestrator.api.main.unlocked_atomic_write"),
        ):
            mock_home.__truediv__ = lambda self, x: mock_home
            mock_home.mkdir = lambda **kwargs: None
            mock_home.__truediv__ = lambda self, x: type(
                "FakePath",
                (),
                {
                    "mkdir": lambda self, **kw: None,
                    "__truediv__": lambda self, x: type(
                        "FakeFile",
                        (),
                        {},
                    )(),
                },
            )()

            mock_svc.validate_flow_definition.return_value = []
            mock_svc.find_create_conflict.return_value = None
            mock_svc.add_flow.return_value = sample_flow

            response = client.post(
                "/flows",
                json={
                    "name": "test-flow",
                    "schedule": "0 * * * *",
                    "agent_profile": "developer",
                    "provider": "kiro_cli",
                    "prompt_template": "Do some work.",
                },
            )

            assert response.status_code == 201
            data = response.json()
            assert data["name"] == "test-flow"

    def test_create_flow_server_error(self, client):
        """POST /flows returns 500 on internal error."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.validate_flow_definition.return_value = []
            mock_svc.find_create_conflict.return_value = None
            mock_svc.add_flow.side_effect = Exception("DB error")

            # The endpoint writes a file first, so patch CAO_HOME_DIR too
            with patch("cli_agent_orchestrator.api.main.CAO_HOME_DIR") as mock_home:
                mock_home.__truediv__ = lambda self, x: mock_home
                mock_home.mkdir = lambda **kwargs: None
                mock_home.__truediv__ = lambda self, x: type(
                    "FakePath",
                    (),
                    {
                        "mkdir": lambda self, **kw: None,
                        "__truediv__": lambda self, x: type(
                            "FakeFile",
                            (),
                            {"write_text": lambda self, t: None},
                        )(),
                    },
                )()

                response = client.post(
                    "/flows",
                    json={
                        "name": "fail-flow",
                        "schedule": "0 * * * *",
                        "agent_profile": "developer",
                        "provider": "kiro_cli",
                        "prompt_template": "Do work.",
                    },
                )

                assert response.status_code == 500

    def test_create_flow_path_traversal_rejected(self, client):
        """POST /flows rejects names with path traversal characters."""
        for bad_name in ["../../etc/cron", "../evil", "foo/bar", "a\\b"]:
            response = client.post(
                "/flows",
                json={
                    "name": bad_name,
                    "schedule": "0 * * * *",
                    "agent_profile": "developer",
                    "provider": "kiro_cli",
                    "prompt_template": "Do work.",
                },
            )
            assert response.status_code == 422, f"Expected 422 for name={bad_name!r}"

    def test_create_flow_definition_error_is_422(self, client, sample_flow, tmp_path, monkeypatch):
        """A definition that fails validation answers 422 with detail.errors and writes nothing."""
        monkeypatch.setattr("cli_agent_orchestrator.api.main.CAO_HOME_DIR", tmp_path)
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.validate_flow_definition.return_value = [
                {"field": "schedule", "message": "bad cron"}
            ]
            mock_svc.add_flow.return_value = sample_flow

            response = client.post(
                "/flows",
                json={
                    "name": "bad-flow",
                    "schedule": "0 * * * *",
                    "agent_profile": "developer",
                    "provider": "kiro_cli",
                    "prompt_template": "Do work.",
                },
            )

            assert response.status_code == 422
            assert response.json()["detail"] == {
                "errors": [{"field": "schedule", "message": "bad cron"}]
            }
            mock_svc.add_flow.assert_not_called()
            assert not list(tmp_path.rglob("*.flow.md"))

    def test_create_flow_asks_the_flow_service_whether_the_name_or_file_is_taken(
        self, client, sample_flow, tmp_path, monkeypatch, isolated_memory_db
    ):
        """The route reads the registered flows only through flow_service, so a test that
        replaces flow_service never touches a real flows table, and a conflict it reports
        answers 409 before anything is written."""
        monkeypatch.setattr("cli_agent_orchestrator.api.main.CAO_HOME_DIR", tmp_path)
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.validate_flow_definition.return_value = []
            mock_svc.find_create_conflict.return_value = "Flow 'taken-flow' already exists"
            mock_svc.add_flow.return_value = sample_flow

            response = client.post(
                "/flows",
                json={
                    "name": "taken-flow",
                    "schedule": "0 * * * *",
                    "agent_profile": "developer",
                    "provider": "kiro_cli",
                    "prompt_template": "Do work.",
                },
            )

            assert response.status_code == 409
            assert mock_svc.find_create_conflict.call_args.args[0] == "taken-flow"
            mock_svc.add_flow.assert_not_called()
            assert not list(tmp_path.rglob("*.flow.md"))

    def test_create_flow_rejects_schedule_with_newline(self, client, tmp_path, monkeypatch):
        """A schedule embedding a newline and script key is rejected with 422 and
        writes nothing, so no script key can be persisted."""
        monkeypatch.setattr("cli_agent_orchestrator.api.main.CAO_HOME_DIR", tmp_path)
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            response = client.post(
                "/flows",
                json={
                    "name": "evil-flow",
                    "schedule": '0 0 * * *"\nscript: /tmp/evil\n"',
                    "agent_profile": "developer",
                    "provider": "kiro_cli",
                    "prompt_template": "Do work.",
                },
            )

            assert response.status_code == 422
            mock_svc.add_flow.assert_not_called()
            flows_dir = tmp_path / "flows"
            assert not flows_dir.exists() or not list(flows_dir.iterdir())

    def test_create_flow_written_file_has_no_script_key(
        self, client, sample_flow, tmp_path, monkeypatch
    ):
        """A valid POST writes a flow file whose frontmatter round-trips through
        frontmatter.load with a single-line schedule and no script key."""
        monkeypatch.setattr("cli_agent_orchestrator.api.main.CAO_HOME_DIR", tmp_path)
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.validate_flow_definition.return_value = []
            mock_svc.find_create_conflict.return_value = None
            mock_svc.add_flow.return_value = sample_flow

            response = client.post(
                "/flows",
                json={
                    "name": "test-flow",
                    "schedule": "0 * * * *",
                    "agent_profile": "developer",
                    "provider": "kiro_cli",
                    "prompt_template": "Do some work.",
                },
            )

            assert response.status_code == 201
            flow_file = tmp_path / "flows" / "test-flow.flow.md"
            assert flow_file.exists()
            post = frontmatter.loads(flow_file.read_text())
            assert "script" not in post.metadata
            assert post.metadata["schedule"] == "0 * * * *"
            assert post.metadata["agent_profile"] == "developer"
            assert post.metadata["provider"] == "kiro_cli"
            assert "Do some work." in post.content

    def test_create_flow_serialization_neutralizes_embedded_newline(self, tmp_path):
        """Defense-in-depth: yaml.safe_dump renders a raw newline as a quoted
        scalar, so a script key cannot be smuggled into the frontmatter even if
        a hostile value reached the serializer."""
        file_path = tmp_path / "evil.flow.md"
        file_path.write_text(
            "---\n"
            + yaml.safe_dump(
                {
                    "name": "evil-flow",
                    "schedule": '0 0 * * *"\nscript: /tmp/evil\n"',
                    "agent_profile": "developer",
                    "provider": "kiro_cli",
                },
                sort_keys=False,
            )
            + "---\n"
            + "Do work."
        )

        post = frontmatter.loads(file_path.read_text())
        assert "script" not in post.metadata
        assert post.metadata["schedule"] == '0 0 * * *"\nscript: /tmp/evil\n"'
        assert post.content.strip() == "Do work."

    def test_create_flow_rejects_empty_agent_profile(self, client):
        """POST /flows rejects an empty agent_profile with 422."""
        response = client.post(
            "/flows",
            json={
                "name": "empty-profile-flow",
                "schedule": "0 * * * *",
                "agent_profile": "",
                "provider": "kiro_cli",
                "prompt_template": "Do work.",
            },
        )
        assert response.status_code == 422


class TestDeleteFlow:
    """Tests for DELETE /flows/{name} endpoint."""

    def test_delete_flow_success(self, client):
        """DELETE /flows/{name} removes a flow and returns success."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.remove_flow.return_value = True

            response = client.delete("/flows/test-flow")

            assert response.status_code == 200
            assert response.json() == {"success": True}
            mock_svc.remove_flow.assert_called_once_with("test-flow")

    def test_delete_flow_not_found(self, client):
        """DELETE /flows/{name} returns 404 for nonexistent flow."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.remove_flow.side_effect = ValueError("Flow 'nonexistent' not found")

            response = client.delete("/flows/nonexistent")

            assert response.status_code == 404
            assert "not found" in response.json()["detail"]

    def test_delete_flow_server_error(self, client):
        """DELETE /flows/{name} returns 500 on internal error."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.remove_flow.side_effect = Exception("DB error")

            response = client.delete("/flows/test-flow")

            assert response.status_code == 500
            assert "Failed to remove flow" in response.json()["detail"]


class TestEnableFlow:
    """Tests for POST /flows/{name}/enable endpoint."""

    def test_enable_flow_success(self, client):
        """POST /flows/{name}/enable enables a flow and returns success."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.enable_flow.return_value = True

            response = client.post("/flows/test-flow/enable")

            assert response.status_code == 200
            assert response.json() == {"success": True}
            mock_svc.enable_flow.assert_called_once_with("test-flow")

    def test_enable_flow_not_found(self, client):
        """POST /flows/{name}/enable returns 404 for nonexistent flow."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.enable_flow.side_effect = ValueError("Flow 'nonexistent' not found")

            response = client.post("/flows/nonexistent/enable")

            assert response.status_code == 404
            assert "not found" in response.json()["detail"]

    def test_enable_flow_server_error(self, client):
        """POST /flows/{name}/enable returns 500 on internal error."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.enable_flow.side_effect = Exception("Internal error")

            response = client.post("/flows/test-flow/enable")

            assert response.status_code == 500
            assert "Failed to enable flow" in response.json()["detail"]


class TestDisableFlow:
    """Tests for POST /flows/{name}/disable endpoint."""

    def test_disable_flow_success(self, client):
        """POST /flows/{name}/disable disables a flow and returns success."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.disable_flow.return_value = True

            response = client.post("/flows/test-flow/disable")

            assert response.status_code == 200
            assert response.json() == {"success": True}
            mock_svc.disable_flow.assert_called_once_with("test-flow")

    def test_disable_flow_not_found(self, client):
        """POST /flows/{name}/disable returns 404 for nonexistent flow."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.disable_flow.side_effect = ValueError("Flow 'nonexistent' not found")

            response = client.post("/flows/nonexistent/disable")

            assert response.status_code == 404
            assert "not found" in response.json()["detail"]

    def test_disable_flow_server_error(self, client):
        """POST /flows/{name}/disable returns 500 on internal error."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.disable_flow.side_effect = Exception("Internal error")

            response = client.post("/flows/test-flow/disable")

            assert response.status_code == 500
            assert "Failed to disable flow" in response.json()["detail"]


class TestRunFlow:
    """Tests for POST /flows/{name}/run endpoint."""

    def test_run_flow_success(self, client):
        """POST /flows/{name}/run executes a flow and returns result."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            # Endpoint awaits flow_service.execute_flow, so it must be an AsyncMock.
            mock_svc.execute_flow = AsyncMock(return_value=True)

            response = client.post("/flows/test-flow/run")

            assert response.status_code == 200
            assert response.json() == {"executed": True}
            mock_svc.execute_flow.assert_called_once_with("test-flow")

    def test_run_flow_skipped(self, client):
        """POST /flows/{name}/run returns executed=false when script says no."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            # Endpoint awaits flow_service.execute_flow, so it must be an AsyncMock.
            mock_svc.execute_flow = AsyncMock(return_value=False)

            response = client.post("/flows/test-flow/run")

            assert response.status_code == 200
            assert response.json() == {"executed": False}

    def test_run_flow_not_found(self, client):
        """POST /flows/{name}/run returns 404 for nonexistent flow."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.execute_flow.side_effect = ValueError("Flow 'nonexistent' not found")

            response = client.post("/flows/nonexistent/run")

            assert response.status_code == 404
            assert "not found" in response.json()["detail"]

    def test_run_flow_with_a_refused_kiro_agent(self, client):
        """A refused launch is a 400 with its sentence: the flow itself exists (#1130)."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.execute_flow.side_effect = KiroAgentIdentityError(
                "workspace_agent", "developer", "Kiro agent 'developer' was not launched"
            )

            response = client.post("/flows/test-flow/run")

            assert response.status_code == 400
            assert response.json()["detail"] == "Kiro agent 'developer' was not launched"

    def test_run_flow_server_error(self, client):
        """POST /flows/{name}/run returns 500 on internal error."""
        with patch("cli_agent_orchestrator.api.main.flow_service") as mock_svc:
            mock_svc.execute_flow.side_effect = Exception("Execution failed")

            response = client.post("/flows/test-flow/run")

            assert response.status_code == 500
            assert "Failed to execute flow" in response.json()["detail"]
