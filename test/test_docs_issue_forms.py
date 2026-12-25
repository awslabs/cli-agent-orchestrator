"""The issue forms under .github/ISSUE_TEMPLATE/ must keep what #1706 asked of them.

GitHub ignores an issue form it cannot parse, or one that breaks its schema, and shows no
error. The chooser then loses the form without anyone noticing. This test checks the schema
rules GitHub enforces, plus what triage relies on: the bug form requires the facts a
maintainer needs to reproduce a bug, the feature form keeps the `[Feat]` prefix and the
`enhancement` label, and the chooser points security reports at the private route in
SECURITY.md instead of a public issue.
"""

import copy
import re
from pathlib import Path

import pytest
import yaml

from cli_agent_orchestrator.models.provider import ProviderType

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / ".github" / "ISSUE_TEMPLATE"
REPO_URL = "https://github.com/awslabs/cli-agent-orchestrator/"

KNOWN_TYPES = {"markdown", "input", "textarea", "dropdown", "checkboxes"}
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
BUG_REQUIRED_IDS = {"cao-version", "provider", "os", "steps", "expected", "actual"}
# Test-only provider with no real CLI binary (models/provider.py); reporters never use it.
PROVIDERS_NOT_IN_FORM = {ProviderType.MOCK_CLI.value}


def _load(name: str) -> dict:
    return yaml.safe_load((TEMPLATES / name).read_text(encoding="utf-8"))


def schema_errors(form: dict) -> list[str]:
    """Return the issue-form schema rules this form breaks, as GitHub enforces them."""
    errors = []
    for key in ("name", "description", "body"):
        if not form.get(key):
            errors.append(f"missing top-level {key!r}")
    seen_ids = set()
    for index, field in enumerate(form.get("body") or []):
        kind = field.get("type")
        where = f"body[{index}] ({field.get('id', kind)})"
        if kind not in KNOWN_TYPES:
            errors.append(f"{where}: unknown type {kind!r}")
            continue
        attributes = field.get("attributes") or {}
        if kind == "markdown":
            if not attributes.get("value"):
                errors.append(f"{where}: markdown has no value")
            if "validations" in field:
                errors.append(f"{where}: markdown cannot have validations")
        elif not attributes.get("label"):
            errors.append(f"{where}: no label")
        field_id = field.get("id")
        if field_id is not None:
            if not ID_PATTERN.match(str(field_id)):
                errors.append(f"{where}: id {field_id!r} has characters GitHub rejects")
            if field_id in seen_ids:
                errors.append(f"{where}: duplicate id {field_id!r}")
            seen_ids.add(field_id)
        if kind == "dropdown":
            options = attributes.get("options") or []
            if not options or not all(str(option).strip() for option in options):
                errors.append(f"{where}: dropdown needs non-empty options")
            if len(set(options)) != len(options):
                errors.append(f"{where}: dropdown options repeat")
    return errors


def missing_required(form: dict, ids: set[str]) -> set[str]:
    """Return the ids in `ids` that are absent from the form or not marked required."""
    required = {
        field.get("id")
        for field in form.get("body") or []
        if (field.get("validations") or {}).get("required") is True
    }
    return ids - required


def _field(form: dict, field_id: str) -> dict:
    matches = [field for field in form["body"] if field.get("id") == field_id]
    assert len(matches) == 1, f"expected one field with id {field_id!r}, found {len(matches)}"
    return matches[0]


@pytest.mark.parametrize("name", ["bug_report.yml", "feature_request.yml"])
def test_forms_follow_the_issue_form_schema(name):
    assert schema_errors(_load(name)) == []


def test_markdown_feature_template_is_gone():
    assert not (TEMPLATES / "feature_request.md").exists()
    assert sorted(path.name for path in TEMPLATES.iterdir()) == [
        "bug_report.yml",
        "config.yml",
        "feature_request.yml",
    ]


def test_bug_form_requires_what_triage_needs():
    form = _load("bug_report.yml")
    assert form["title"].startswith("[Bug]")
    assert form["labels"] == ["bug"]
    assert missing_required(form, BUG_REQUIRED_IDS) == set()
    assert "cao --version" in _field(form, "cao-version")["attributes"]["placeholder"]


def test_bug_form_logs_are_optional_and_warn_about_secrets():
    logs = _field(_load("bug_report.yml"), "logs")
    assert not (logs.get("validations") or {}).get("required")
    assert logs["attributes"]["render"] == "shell"
    assert "secrets" in logs["attributes"]["description"]


def test_bug_form_lists_every_provider_plus_not_applicable():
    options = _field(_load("bug_report.yml"), "provider")["attributes"]["options"]
    fixed = {"Not applicable", "Other"}
    assert fixed <= set(options)
    named = {option.split(" ", 1)[0] for option in options if option not in fixed}
    expected = {provider.value for provider in ProviderType} - PROVIDERS_NOT_IN_FORM
    assert named == expected, (
        f"provider dropdown is missing {sorted(expected - named)}"
        f" and has stale {sorted(named - expected)}"
    )
    assert not PROVIDERS_NOT_IN_FORM & named


def test_bug_form_turns_vulnerabilities_away_first():
    first = _load("bug_report.yml")["body"][0]
    assert first["type"] == "markdown"
    text = first["attributes"]["value"]
    assert "security vulnerabilities" in text
    assert REPO_URL + "security/policy" in text
    assert REPO_URL + "issues" in text


def test_feature_form_keeps_prefix_label_and_sections():
    form = _load("feature_request.yml")
    assert form["title"] == "[Feat]"
    assert form["labels"] == ["enhancement"]
    ids = [field.get("id") for field in form["body"]]
    assert ids[:3] == ["overview", "user-stories", "acceptance-criteria"]
    assert {"proposed-solution", "additional-context"} <= set(ids)
    assert missing_required(form, {"overview"}) == set()
    text = (TEMPLATES / "feature_request.yml").read_text(encoding="utf-8")
    assert "feature1.py" not in text and "util2.py" not in text


def test_chooser_links_security_policy_and_discussions():
    config = _load("config.yml")
    assert config["blank_issues_enabled"] is True
    urls = {link["url"] for link in config["contact_links"]}
    assert urls == {REPO_URL + "security/policy", REPO_URL + "discussions"}
    for link in config["contact_links"]:
        assert link["url"].startswith(REPO_URL)
        assert link["name"] and link["about"]


def test_checker_rejects_a_bug_form_missing_a_required_field():
    form = _load("bug_report.yml")
    broken = copy.deepcopy(form)
    del _field(broken, "expected")["validations"]
    assert missing_required(broken, BUG_REQUIRED_IDS) == {"expected"}
    broken["body"] = [field for field in broken["body"] if field.get("id") != "os"]
    assert missing_required(broken, BUG_REQUIRED_IDS) == {"expected", "os"}


def test_checker_rejects_schema_breaks():
    form = _load("bug_report.yml")

    duplicate = copy.deepcopy(form)
    _field(duplicate, "actual")["id"] = "expected"
    assert any("duplicate id 'expected'" in error for error in schema_errors(duplicate))

    bad_id = copy.deepcopy(form)
    _field(bad_id, "logs")["id"] = "log files"
    assert any("characters GitHub rejects" in error for error in schema_errors(bad_id))

    unlabeled = copy.deepcopy(form)
    del _field(unlabeled, "steps")["attributes"]["label"]
    assert any("no label" in error for error in schema_errors(unlabeled))

    markdown_required = copy.deepcopy(form)
    markdown_required["body"][0]["validations"] = {"required": True}
    assert any("markdown cannot have validations" in e for e in schema_errors(markdown_required))

    repeated = copy.deepcopy(form)
    _field(repeated, "os")["attributes"]["options"].append("Linux")
    assert any("options repeat" in error for error in schema_errors(repeated))

    unknown = copy.deepcopy(form)
    unknown["body"].append({"type": "file", "id": "upload", "attributes": {"label": "Upload"}})
    assert any("unknown type 'file'" in error for error in schema_errors(unknown))
