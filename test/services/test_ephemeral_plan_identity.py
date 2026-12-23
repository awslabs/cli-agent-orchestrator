"""Only operator-supplied ephemeral policy and tiers extend the plan-v2 identity."""

import json

from cli_agent_orchestrator.services import manifest_freeze, plan_identifier, settings_service
from cli_agent_orchestrator.utils.agent_profiles import profile_set_digest


def _id():
    manifest = manifest_freeze.build_manifest_json(source_hash="sha", inputs={})
    assert manifest is not None
    return json.loads(manifest)["plan_id"]


def test_absent_blocks_keep_the_old_plan_identity(monkeypatch):
    monkeypatch.setattr(settings_service, "_load_or_raise", lambda: {})
    frozen = manifest_freeze.freeze_manifest(source_hash="sha", inputs={})
    assert frozen.manifest_json is not None
    document = json.loads(frozen.manifest_json)
    expected = plan_identifier.compute(
        plan_identifier.PlanFields(
            source_hash="sha",
            inputs={},
            repo_baseline=document["repo_baseline"],
            provider=None,
            model=None,
            profile=None,
            permissions=None,
            limits=None,
            retry_policy=None,
            profile_set=profile_set_digest(frozen.profile_set),
        )
    )
    assert document["plan_id"] == expected


def test_each_present_operator_block_changes_plan_identity(monkeypatch):
    config = {}
    monkeypatch.setattr(settings_service, "_load_or_raise", lambda: config)
    before = _id()
    config["ephemeral"] = {"workflow_tool_ceiling": ["fs_read", "fs_list"]}
    with_policy = _id()
    config.clear()
    config["model_tiers"] = {"claude_code": {"small": "model-one"}}
    with_tiers = _id()
    assert before != with_policy
    assert before != with_tiers


def test_empty_operator_blocks_keep_absent_identity(monkeypatch):
    config = {}
    monkeypatch.setattr(settings_service, "_load_or_raise", lambda: config)
    before = _id()
    for blocks in ({"ephemeral": {}}, {"model_tiers": {}}, {"ephemeral": {}, "model_tiers": {}}):
        config.clear()
        config.update(blocks)
        assert _id() == before


def test_unrelated_settings_do_not_change_plan_identity(monkeypatch):
    config = {"ephemeral": {"workflow_tool_ceiling": ["fs_read"]}}
    monkeypatch.setattr(settings_service, "_load_or_raise", lambda: config)
    before = _id()
    config["decisions"] = {"mode": "off"}
    assert _id() == before
