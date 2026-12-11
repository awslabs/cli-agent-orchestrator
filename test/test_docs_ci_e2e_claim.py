"""Keep the documented keyless CI invocation aligned with the workflow."""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_keyless_ci_docs_describe_default_tmux_socket_and_basetemp():
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text())
    steps = workflow["jobs"]["e2e-mock"]["steps"]
    e2e = next(step for step in steps if step.get("name") == "Run keyless orchestration e2e")
    docs = (REPO_ROOT / "DEVELOPMENT.md").read_text()
    ci_section = docs.split("The separate **E2E (mock_cli)** CI job", 1)[1].split(
        "### Test Markers", 1
    )[0]

    assert "TMUX_TMPDIR" not in e2e.get("env", {})
    assert "TMUX_TMPDIR" not in e2e["run"]
    assert "default tmux socket" in ci_section
    assert "--basetemp" in ci_section
