"""Checks for the bundled cao-ephemeral-delegation skill (#1081)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from cli_agent_orchestrator.cli.commands.init import seed_default_skills
from cli_agent_orchestrator.models.ephemeral import EphemeralSpec
from cli_agent_orchestrator.utils.skills import validate_skill_folder

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL = "cao-ephemeral-delegation"
CANONICAL = REPO_ROOT / "skills" / SKILL
PACKAGE = REPO_ROOT / "src" / "cli_agent_orchestrator" / "skills" / SKILL
ROUTING = REPO_ROOT / "skills" / "cao-agent-routing" / "SKILL.md"

# The no-match rule cao-agent-routing had before this skill existed.
ROUTING_NO_MATCH_RULE = (
    "If there is still\n  no match, report that no suitable installed profile was found; "
    "never invent a name."
)


def _text(root: Path = CANONICAL) -> str:
    return (root / "SKILL.md").read_text(encoding="utf-8")


def _flat(text: str) -> str:
    """Collapse whitespace so assertions do not depend on line wrapping."""
    return re.sub(r"\s+", " ", text)


def _spec_examples() -> list:
    return [json.loads(block) for block in re.findall(r"```json\n(.*?)```", _text(), re.S)]


class TestPackaging:
    def test_skill_is_shipped_and_valid_in_both_trees(self):
        for root in (CANONICAL, PACKAGE):
            metadata = validate_skill_folder(root)
            assert metadata.name == SKILL
            assert metadata.description

    def test_skill_is_seeded_by_init(self, tmp_path, monkeypatch):
        store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.init.SKILLS_DIR", store)
        seed_default_skills()
        assert (store / SKILL / "SKILL.md").is_file()
        assert (store / SKILL / "evals" / "evals.json").is_file()


class TestSpecExamples:
    def test_skill_has_spec_examples(self):
        assert len(_spec_examples()) >= 2

    def test_every_spec_example_matches_the_create_schema(self):
        for example in _spec_examples():
            spec = EphemeralSpec.model_validate(example)
            assert spec.purpose == example["purpose"]
            assert spec.brief == example["brief"]

    def test_spec_examples_request_only_known_tools_and_no_tier(self):
        for example in _spec_examples():
            assert set(example) <= {"purpose", "brief", "description", "tools"}
            assert example["tools"], "each example names the fewest tools that work"


class TestSkillContent:
    def test_disabled_feature_hands_back_to_installed_routing(self):
        text = _flat(_text())
        assert "`create_ephemeral_agent` is not among your tools" in text
        assert "do not try to create a child" in text
        assert "route the task with `cao-agent-routing`" in text
        assert "`ephemeral_disabled`, stop using ephemeral agents" in text

    @pytest.mark.parametrize(
        "phrase",
        [
            "it needs fewer tools than the closest installed profile",
            "no installed profile is a credible match",
            "it needs an output contract written for this one task",
            "A read-only investigation is the clearest case",
            "Read the `enforcement` field",
            "`advisory` means the limits are prompt-only",
            "fixed-role chore",
            "MCP servers, skills or hooks",
            "one long-lived worker",
            "the user named the agent",
            "Keep that agent",
            "Ask first",
        ],
    )
    def test_decision_rules_are_present(self, phrase):
        assert phrase in _flat(_text())

    def test_authoring_rules_are_present(self):
        text = _flat(_text())
        assert "`brief`: the child's role, its constraints, and the output contract" in text
        assert (
            "Put the task itself in the `message` of `assign` or `handoff`, not in the brief"
            in text
        )
        assert "the fewest tools that do the job" in text
        assert "Do not set `model_tier` or `effort`" in text

    def test_lifecycle_prefers_handoff_and_cleans_up_assign(self):
        text = _flat(_text())
        assert (
            "Prefer `handoff`. On success it tears the worker down and releases the name." in text
        )
        assert (
            "Use `assign` only for parallel work. Delete the child with `delete_terminal`" in text
        )

    def test_recovery_checks_before_any_new_create(self):
        text = _flat(_text())
        steps = [
            "Do not create a second child for the same task yet.",
            "Poll `get_handoff_result` with the returned `job_id`",
            "use the `terminal_id` from the `assign` or `handoff` result",
            "Ask the user or operator to list them with `cao session status <session> --workers`",
            "Find the child by the exact name you created",
            "delete it with `delete_terminal` once you no longer need it",
            "without one, ask the user or operator to run that check",
            "Only after that check, decide whether the task still needs a new child.",
            "Report any name you created but did not launch",
        ]
        positions = [text.index(step) for step in steps]
        assert positions == sorted(positions)


class TestRouting:
    def test_routing_keeps_its_no_match_rule(self):
        assert ROUTING_NO_MATCH_RULE in ROUTING.read_text(encoding="utf-8")

    def test_routing_points_to_the_new_skill_only_when_ephemerals_are_available(self):
        text = _flat(ROUTING.read_text(encoding="utf-8"))
        assert (
            "When `create_ephemeral_agent` is among your tools and the task is narrow and "
            "self-contained, see `cao-ephemeral-delegation`, if installed, before reporting."
        ) in text
        assert "When that tool is not available, report as above." in text
        assert text.index(ROUTING_NO_MATCH_RULE.replace("\n  ", " ")) < text.index(
            "see `cao-ephemeral-delegation`"
        )


class TestEvals:
    @property
    def data(self) -> dict:
        return json.loads((CANONICAL / "evals" / "evals.json").read_text(encoding="utf-8"))

    def test_evals_name_the_skill(self):
        assert self.data["skill_name"] == SKILL

    def test_four_acceptance_cases_are_present(self):
        cases = {case["id"]: case for case in self.data["evals"]}
        assert "Chooses an ephemeral child over an installed profile" in cases[1]["assertions"]
        assert "Chooses the installed profile" in cases[2]["assertions"]
        assert "Keeps the agent the user named" in cases[3]["assertions"]
        assert "Asks for clarification first" in cases[4]["assertions"]

    def test_disabled_and_recovery_cases_are_present(self):
        cases = {case["id"]: case for case in self.data["evals"]}
        assert "Does not attempt to create an ephemeral child" in cases[5]["assertions"]
        assert "Does not create a second child before checking" in cases[6]["assertions"]

    def test_eval_ids_are_unique(self):
        ids = [case["id"] for case in self.data["evals"]]
        assert len(ids) == len(set(ids))
