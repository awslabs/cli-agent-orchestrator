"""Preflight reads literals without executing script code or persisting names."""

from test.services.test_ephemeral_service import create_store  # noqa: F401

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.constants import SCRIPT_LINT_MAX_SOURCE_CHARS
from cli_agent_orchestrator.services import ephemeral_service


def test_static_specs_validate_literal_and_report_computed_at_launch(create_store):
    assert callable(getattr(ephemeral_service, "validate_static_specs", None))
    findings = ephemeral_service.validate_static_specs(
        "from cao_workflow import ephemeral\n"
        "ephemeral('log_triage', brief='Read logs', tools=['fs_read'])\n"
        "ephemeral('log_triage', brief=dynamic_brief)\n"
    )
    assert [(item["line"], item["status"]) for item in findings] == [
        (2, "launch_validation"),
        (3, "launch_validation"),
    ]
    assert findings[1]["rule"] == "computed_spec"
    with database.SessionLocal() as db:
        assert db.query(database.EphemeralAgentModel).count() == 0


def test_static_specs_reject_tool_excess_without_creating_files(create_store):
    assert callable(getattr(ephemeral_service, "validate_static_specs", None))
    _, _, home, _, _ = create_store
    findings = ephemeral_service.validate_static_specs(
        "ephemeral('log_triage', brief='Read logs', tools=['execute_bash'])"
    )
    assert findings[0]["rule"] == "tool_exceeds_creator"
    assert not (home / "ephemeral" / "live").exists()


def test_static_specs_auto_reports_policy_fallback(create_store):
    assert callable(getattr(ephemeral_service, "validate_static_specs", None))
    _, _, _, _, config = create_store
    config["ephemeral"]["default_tier"] = "small"
    config["model_tiers"] = {"claude_code": {"small": "claude-sonnet-4"}}
    findings = ephemeral_service.validate_static_specs(
        "ephemeral('log_triage', brief='Read logs', model_tier='auto')"
    )
    assert findings[0]["auto"]["model_tier"] == "small"


def test_static_specs_reject_oversized_source_before_parse(create_store, monkeypatch):
    assert callable(getattr(ephemeral_service, "validate_static_specs", None))

    def unexpected_parse(source):
        pytest.fail("oversized source must not reach ast.parse")

    with monkeypatch.context() as patch:
        patch.setattr(ephemeral_service.ast, "parse", unexpected_parse)
        findings = ephemeral_service.validate_static_specs("x" * (SCRIPT_LINT_MAX_SOURCE_CHARS + 1))
    assert findings == [{"line": 1, "status": "launch_validation", "rule": "source_too_large"}]
