"""Contract and mutation checks for the informational PR risk label."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/risk_label.py"
SPEC = importlib.util.spec_from_file_location("risk_label", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
risk_label = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(risk_label)


def file(path, added=1, deleted=0):
    return {"path": path, "additions": added, "deletions": deleted}


def test_source_path_rules_exist():
    missing = []
    for rule, paths in risk_label.PATH_RULES.items():
        if rule == "dependencies":
            continue
        for path in paths:
            target = ROOT / path
            if not (target.is_dir() if path.endswith("/") else target.is_file()):
                missing.append(path)
    assert missing == []


@pytest.mark.parametrize(
    ("path", "rule"),
    [
        ("src/cli_agent_orchestrator/providers/manager.py", "provider_status"),
        ("src/cli_agent_orchestrator/services/status_monitor.py", "provider_status"),
        ("src/cli_agent_orchestrator/utils/enforcement.py", "tool_permissions"),
        ("src/cli_agent_orchestrator/utils/opencode_permissions.py", "tool_permissions"),
        ("src/cli_agent_orchestrator/utils/tool_mapping.py", "tool_permissions"),
        ("src/cli_agent_orchestrator/utils/caller_tools.py", "tool_permissions"),
        ("src/cli_agent_orchestrator/mcp_server/server.py", "mcp_api"),
        ("src/cli_agent_orchestrator/ops_mcp_server/server.py", "mcp_api"),
        ("src/cli_agent_orchestrator/api/main.py", "mcp_api"),
        ("pyproject.toml", "dependencies"),
        ("uv.lock", "dependencies"),
        ("requirements.txt", "dependencies"),
        ("requirements/dev.txt", "dependencies"),
        ("Pipfile", "dependencies"),
        ("Pipfile.lock", "dependencies"),
        ("poetry.lock", "dependencies"),
        ("web/package.json", "dependencies"),
        ("web/package-lock.json", "dependencies"),
        ("web/pnpm-lock.yaml", "dependencies"),
        ("web/yarn.lock", "dependencies"),
        ("Cargo.toml", "dependencies"),
        ("Cargo.lock", "dependencies"),
        ("examples/showcases/aidlc-portfolio/bun.lock", "dependencies"),
        ("scripts/risk_label.py", "other_scripts"),
    ],
)
def test_medium_path_rules(path, rule):
    result = risk_label.classify([file(path)])
    assert result["label"] == "risk: medium"
    assert rule in result["rules"]


@pytest.mark.parametrize(("lines", "large"), [(799, False), (800, True), (801, True)])
def test_line_boundary(lines, large):
    result = risk_label.classify([file("README.md", lines, 0)])
    assert ("large_lines" in result["rules"]) is large


@pytest.mark.parametrize(("count", "large"), [(39, False), (40, True), (41, True)])
def test_file_boundary(count, large):
    result = risk_label.classify([file(f"docs/page-{index}.md") for index in range(count)])
    assert ("large_files" in result["rules"]) is large


def test_lockfile_does_not_count_toward_size():
    files = [file(f"docs/page-{index}.md") for index in range(39)]
    files.append(file("uv.lock", 900, 200))
    result = risk_label.classify(files)
    assert result == {"label": "risk: medium", "rules": ["dependencies"]}


def test_bun_lockfile_is_dependency_and_exempt_from_size():
    result = risk_label.classify([file("examples/showcases/aidlc-portfolio/bun.lock", 900)])
    assert result == {"label": "risk: medium", "rules": ["dependencies"]}


def test_low_and_all_matching_rules():
    assert risk_label.classify([file("README.md")]) == {"label": "risk: low", "rules": []}
    result = risk_label.classify([file("scripts/risk_label.py", 400, 400)])
    assert result == {"label": "risk: medium", "rules": ["other_scripts", "large_lines"]}


def test_renamed_owned_path_remains_high_and_old_rules_apply():
    entry = {**file("README.md"), "previous_path": ".github/workflows/check.yml"}
    assert risk_label.classify([entry]) == {"label": "risk: high", "rules": ["codeowners"]}
    entry["previous_path"] = "scripts/risk_label.py"
    assert risk_label.classify([entry]) == {"label": "risk: medium", "rules": ["other_scripts"]}


def _representative(pattern):
    if pattern.startswith("**/"):
        return (pattern[3:], f"nested/{pattern[3:]}")
    if pattern.endswith("/"):
        return (pattern.lstrip("/") + "sample.py",)
    return (pattern.lstrip("/"),)


def _independently_owned(path, patterns):
    return any(
        path == pattern.lstrip("/")
        or (pattern.endswith("/") and path.startswith(pattern.lstrip("/")))
        or (pattern.startswith("**/") and path.endswith(pattern[2:]))
        for pattern in patterns
    )


def test_high_equals_codeowners_both_directions():
    patterns = [
        line.split()[0]
        for line in (ROOT / ".github/CODEOWNERS").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert patterns
    for pattern in patterns:
        for path in _representative(pattern):
            assert risk_label.classify([file(path)])["label"] == "risk: high", pattern
    probes = {"README.md", "docs/ruff.toml.bak", "src/api/main.py", "scripts/risk_label.py"}
    for pattern in patterns:
        probes.update(_representative(pattern))
        if pattern.endswith("/"):
            probes.add(pattern.lstrip("/").rstrip("/"))
        elif not pattern.startswith("**/"):
            probes.add("nested/" + pattern.lstrip("/"))
    for path in probes:
        assert risk_label.is_owned(path) is _independently_owned(path, patterns), path
        assert (risk_label.classify([file(path)])["label"] == "risk: high") is _independently_owned(
            path, patterns
        ), path


@pytest.mark.parametrize(
    ("old", "new", "files"),
    [
        ("LARGE_LINES = 800", "LARGE_LINES = 801", [file("README.md", 800)]),
        (
            "if not is_lockfile(path)",
            "if True",
            [file("uv.lock", 900), file("README.md")],
        ),
    ],
)
def test_mutants_die_in_scratch_copy(tmp_path, old, new, files):
    source = SCRIPT.read_text()
    assert old in source
    mutant = tmp_path / "risk_label.py"
    mutant.write_text(source.replace(old, new, 1))
    original = subprocess.run(
        [sys.executable, str(SCRIPT), "--codeowners", str(ROOT / ".github/CODEOWNERS")],
        input=json.dumps(files),
        text=True,
        capture_output=True,
        check=True,
    )
    changed = subprocess.run(
        [sys.executable, str(mutant), "--codeowners", str(ROOT / ".github/CODEOWNERS")],
        input=json.dumps(files),
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(original.stdout.splitlines()[0]) != json.loads(changed.stdout.splitlines()[0])


def test_dropped_codeowners_pattern_mutant_dies(tmp_path):
    codeowners = (ROOT / ".github/CODEOWNERS").read_text()
    dropped = "/scripts/ci_changed_paths.py @awslabs/multiq\n"
    assert dropped in codeowners
    mutant = tmp_path / "CODEOWNERS"
    mutant.write_text(codeowners.replace(dropped, "", 1))
    path = "scripts/ci_changed_paths.py"
    assert risk_label.classify([file(path)])["label"] == "risk: high"
    changed = subprocess.run(
        [sys.executable, str(SCRIPT), "--codeowners", str(mutant)],
        input=json.dumps([file(path)]),
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(changed.stdout.splitlines()[0])["label"] != "risk: high"


@pytest.mark.parametrize(
    "pattern", ["*.yml", "/scripts/*.py", "docs/", "/scripts/?.py", "/scripts/[ab].py"]
)
def test_unsupported_codeowners_pattern_rejected(tmp_path, pattern):
    codeowners = tmp_path / "CODEOWNERS"
    codeowners.write_text(f"{pattern} @example/team\n")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--codeowners", str(codeowners)],
        input=json.dumps([file("README.md")]),
        text=True,
        capture_output=True,
    )
    assert result.returncode == 2
    assert "unsupported CODEOWNERS pattern" in result.stderr


def test_cli_json_and_human_line():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps([file("scripts/risk_label.py")]),
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(result.stdout.splitlines()[0]) == {
        "label": "risk: medium",
        "rules": ["other_scripts"],
    }
    assert result.stdout.splitlines()[1] == "risk: medium (other_scripts)"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        [file("/absolute")],
        [file("a/../b")],
        [file("a//b")],
        [file("a/./b")],
        [{**file("a"), "additions": True}],
        [{**file("a"), "deletions": -1}],
        [{"path": "a", "additions": 1}],
        [{**file("a"), "previous_path": "../b"}],
    ],
)
def test_cli_rejects_invalid_changed_files(payload):
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], input=json.dumps(payload), text=True, capture_output=True
    )
    assert result.returncode == 2
    assert "error:" in result.stderr


def test_empty_changed_files_rejected():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], input="[]", text=True, capture_output=True
    )
    assert result.returncode == 2
    assert "empty" in result.stderr
