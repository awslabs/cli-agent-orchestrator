"""Pin the risk-label workflow trust boundary."""

import importlib.util
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/risk-label.yml"


def test_trigger_permissions_and_concurrency():
    doc = yaml.safe_load(WORKFLOW.read_text())
    assert set(doc[True]) == {"schedule", "workflow_dispatch"}
    assert doc[True]["schedule"] == [{"cron": "7,22,37,52 * * * *"}]
    assert doc[True]["workflow_dispatch"]["inputs"]["pr"] == {
        "description": "Number of one open pull request to label (empty labels every open pull request)",
        "required": False,
        "type": "string",
        "default": "",
    }
    assert doc["permissions"] == {}
    assert set(doc["jobs"]) == {"classify", "apply", "alert"}
    assert doc["jobs"]["classify"]["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert doc["jobs"]["apply"]["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert doc["concurrency"] == {"group": "risk-label", "cancel-in-progress": False}
    assert "github.repository == 'awslabs/cli-agent-orchestrator'" in doc["jobs"]["classify"]["if"]
    assert "github.ref == 'refs/heads/main'" in doc["jobs"]["classify"]["if"]
    assert doc["jobs"]["apply"]["needs"] == "classify"
    assert doc["jobs"]["apply"]["if"] == "needs.classify.result == 'success'"


def test_only_trusted_main_scripts_are_checked_out():
    text = WORKFLOW.read_text()
    doc = yaml.safe_load(text)
    assert "github.event." not in text and "head_ref" not in text
    expected = [
        "scripts/risk_label.py\nscripts/risk_label_github.py\n.github/CODEOWNERS",
        "scripts/risk_label_github.py",
    ]
    allowed_env = {
        "${{ github.token }}",
        "${{ inputs.pr }}",
        "${{ needs.classify.outputs.labels }}",
    }
    for job, sparse in zip(doc["jobs"].values(), expected):
        assert len(job["steps"]) == 2
        checkout, command = job["steps"]
        assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
        options = checkout["with"]
        assert options["ref"] == "${{ github.sha }}"
        assert options["persist-credentials"] is False
        assert options["path"] == "trusted"
        assert options["sparse-checkout"].strip() == sparse
        assert not {"repository", "token"} & options.keys()
        assert "${{" not in command["run"]
        assert set(command["env"].values()) <= allowed_env
        assert "trusted/scripts/risk_label_github.py" in command["run"]
    assert " classify " in doc["jobs"]["classify"]["steps"][1]["run"]
    assert "--script trusted/scripts/risk_label.py" in doc["jobs"]["classify"]["steps"][1]["run"]
    assert " apply " in doc["jobs"]["apply"]["steps"][1]["run"]


def test_failure_alert_opens_or_updates_one_assigned_issue():
    doc = yaml.safe_load(WORKFLOW.read_text())
    alert = doc["jobs"]["alert"]
    assert alert["needs"] == ["classify", "apply"]
    # A job over timeout-minutes is cancelled, which failure() does not see.
    assert alert["if"] == (
        "always() && (needs.classify.result == 'failure' || needs.classify.result == 'cancelled'"
        " || needs.apply.result == 'failure' || needs.apply.result == 'cancelled')"
        " && github.repository == 'awslabs/cli-agent-orchestrator'"
        " && github.ref == 'refs/heads/main'"
    )
    assert alert["permissions"] == {"issues": "write"}
    assert len(alert["steps"]) == 1
    (step,) = alert["steps"]
    assert step.keys() == {"name", "env", "run"}
    assert step["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "GH_REPO": "${{ github.repository }}",
        "SERVER_URL": "${{ github.server_url }}",
        "RUN_ID": "${{ github.run_id }}",
    }
    script = step["run"]
    assert "${{" not in script
    assert script.startswith("set -euo pipefail\n")
    assert 'run_url="$SERVER_URL/$GH_REPO/actions/runs/$RUN_ID"' in script
    assert 'gh label create "$label" --force' in script
    assert "|| true" not in script
    assert (
        "gh issue list --state open --label \"$label\" --json number --jq '.[0].number // empty'"
        in script
    )
    assert 'gh issue edit "$existing" --body "$body"' in script
    assert (
        'gh issue create --title "$title" --label "$label" --assignee fanhongy --body "$body"'
        in script
    )
    assert "gh issue comment" not in script
    assert script.count("gh ") == 4


def test_label_set_matches_classifier_and_source_has_only_label_writes():
    def load(name):
        spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    classifier = load("risk_label")
    github = load("risk_label_github")
    samples = ["README.md", "pyproject.toml", ".github/CODEOWNERS"]
    labels = {
        classifier.classify([{"path": path, "additions": 1, "deletions": 0}])["label"]
        for path in samples
    }
    assert set(github.RISK_LABELS) == labels == {"risk: low", "risk: medium", "risk: high"}
    literals = set(
        re.findall(r'["\'](risk: [a-z]+)["\']', (ROOT / "scripts/risk_label.py").read_text())
    )
    assert set(github.RISK_LABELS) >= literals
    source = (ROOT / "scripts/risk_label_github.py").read_text()
    assert not any(
        endpoint in source
        for endpoint in (
            "/reviews",
            "/comments",
            "check-runs",
            "statuses",
            "/merge",
            "requested_reviewers",
            "PATCH",
        )
    )


def test_no_exemptions_or_ci_gate_wiring():
    config = (ROOT / ".github/zizmor.yml").read_text()
    assert "risk-label.yml" not in config
    # Another workflow may have its own exception, but the rule must stay on for this one.
    assert not yaml.safe_load(config)["rules"].get("dangerous-triggers", {}).get("disable")
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert "risk_label" not in str(ci["jobs"])
    gate = ci["jobs"].get("ci-gate", {})
    assert "risk-label" not in str(gate.get("needs", ""))
