"""The script SDK represents a declared worker without an installed profile."""

import json

import pytest

import cao_workflow
from cao_workflow._transport import _Response
from cao_workflow.exceptions import ShimError
from cli_agent_orchestrator.models.ephemeral import Effort, ModelTier, ToolAtom
from cli_agent_orchestrator.services.ephemeral_service import validate_shape


@pytest.fixture
def script_environment(monkeypatch):
    monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", "run-one")
    monkeypatch.setenv("CAO_WORKFLOW_GENERATION", "1")
    monkeypatch.setenv("CAO_API_BASE_URL", "http://localhost:9889")


def _declared():
    helper = getattr(cao_workflow, "ephemeral", None)
    assert callable(helper), "cao_workflow.ephemeral must be exported"
    return helper("log_triage", brief="Inspect log", tools=["fs_read"], model_tier="small")


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"tools": ["fs_read"]},
        {"model_tier": "small"},
        {"effort": "low"},
        {"description": "Investigate logs"},
        {"provider": "claude_code"},
    ],
)
def test_sdk_spec_is_accepted_by_server_validation(options):
    helper = getattr(cao_workflow, "ephemeral", None)
    assert callable(helper), "cao_workflow.ephemeral must be exported"
    spec = helper("log_triage", brief="Inspect log", **options).as_spec()
    validated = validate_shape(spec)
    for field in ("tools", "model_tier", "effort", "description", "provider"):
        assert getattr(validated, field) == options.get(field)


@pytest.mark.parametrize("surface", ["step", "run_step"])
def test_ephemeral_step_posts_spec_not_generated_name(script_environment, monkeypatch, surface):
    bodies = []

    def fake_post(url, body, timeout=None, bearer=None):
        bodies.append(body)
        return _Response(
            status=200,
            body=json.dumps(
                {
                    "terminal_id": "dead" + "beef",
                    "last_message": "done",
                    "status": "COMPLETED",
                    "replayed": False,
                }
            ),
        )

    monkeypatch.setattr(cao_workflow, "_post", fake_post)
    options = {"recovery": "idempotent"} if surface == "step" else {}
    getattr(cao_workflow, surface)("claude_code", _declared(), "Do it", **options)
    assert len(bodies) == 1
    assert "agent" not in bodies[0]
    assert bodies[0]["agent_spec"]["purpose"] == "log_triage"


def test_ephemeral_model_override_fails_before_http(script_environment, monkeypatch):
    calls = []
    monkeypatch.setattr(cao_workflow, "_post", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ShimError, match="model"):
        cao_workflow.run_step("claude_code", _declared(), "Do it", model="forbidden")
    assert calls == []


def test_ephemeral_policy_http_refusal_names_kind(script_environment, monkeypatch):
    monkeypatch.setattr(
        cao_workflow,
        "_post",
        lambda *args, **kwargs: _Response(
            status=400,
            body=json.dumps(
                {
                    "detail": {
                        "kind": "ephemeral_policy",
                        "rule": "tool_exceeds_creator",
                        "message": "tool ceiling refused the request",
                    }
                }
            ),
        ),
    )
    with pytest.raises(ShimError, match=r"\(ephemeral_policy\)"):
        cao_workflow.run_step("claude_code", _declared(), "Do it")


def test_sdk_closed_sets_equal_server_closed_sets():
    helper = getattr(cao_workflow, "ephemeral", None)
    assert callable(helper)
    for keyword, sdk_values, server_values in (
        ("tools", cao_workflow._EPHEMERAL_TOOLS, set(ToolAtom.__args__)),
        ("model_tier", cao_workflow._EPHEMERAL_TIERS, set(ModelTier.__args__)),
        ("effort", cao_workflow._EPHEMERAL_EFFORTS, set(Effort.__args__)),
    ):
        assert sdk_values == server_values
        for value in server_values:
            kwargs = {keyword: [value] if keyword == "tools" else value}
            helper("log_triage", brief="Inspect log", **kwargs)
        with pytest.raises(ShimError):
            helper(
                "log_triage",
                brief="Inspect log",
                **{keyword: ["invalid"] if keyword == "tools" else "invalid"},
            )
