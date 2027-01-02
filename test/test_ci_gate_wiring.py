"""Keep the advisory CI aggregate wired to every job it summarizes."""

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.ci_changed_paths import EXCLUDE_FILTERS, FILTERS

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
UPSTREAM_REPOSITORY = "awslabs/cli-agent-orchestrator"


def _ci_jobs(workflow: Path = CI_WORKFLOW) -> dict[str, dict]:
    spec = yaml.safe_load(workflow.read_text())
    assert isinstance(spec, dict)
    jobs = spec.get("jobs")
    assert isinstance(jobs, dict)
    return jobs


def _gate_python(workflow: Path = CI_WORKFLOW) -> str:
    """Extract the inline Python program, without running the shell wrapper."""
    run = _ci_jobs(workflow)["ci-gate"]["steps"][0]["run"]
    _, marker, program = run.partition("python3 - <<'PY'\n")
    assert marker, "ci-gate must run its inline Python through python3 -"
    program, marker, _ = program.partition("\nPY")
    assert marker, "ci-gate's inline Python heredoc must end with PY"
    return program


def _filtered_python(workflow: Path = CI_WORKFLOW) -> str:
    run = _ci_jobs(workflow)["filtered-gate"]["steps"][0]["run"]
    return run.split("python3 - <<'PY'\n", 1)[1].split("\nPY", 1)[0]


def _gate_exit_code(
    needs: dict[str, str],
    event_name: str,
    repository: str,
    workflow: Path = CI_WORKFLOW,
) -> int:
    """Run the gate program against the supplied GitHub Actions inputs."""
    environment = {
        "NEEDS_JSON": json.dumps({job_id: {"result": result} for job_id, result in needs.items()}),
        "EVENT_NAME": event_name,
        "REPOSITORY": repository,
    }
    result = subprocess.run(
        [sys.executable, "-"],
        input=_gate_python(workflow),
        text=True,
        env={**os.environ, **environment},
        capture_output=True,
        check=False,
    )
    return result.returncode


def _filtered_exit_code(needs: dict[str, str], paths: dict[str, str]) -> int:
    outcomes = {
        "changed-paths": {"result": needs.get("changed-paths", "success"), "outputs": paths},
        **{
            job_id: {"result": result}
            for job_id, result in needs.items()
            if job_id != "changed-paths"
        },
    }
    result = subprocess.run(
        [sys.executable, "-"],
        input=_filtered_python(),
        text=True,
        env={**os.environ, "NEEDS_JSON": json.dumps(outcomes)},
        capture_output=True,
        check=False,
    )
    return result.returncode


def _expected_exit_code(
    needs: dict[str, str],
    event_name: str,
    repository: str,
) -> int:
    """The documented gate rule, deliberately separate from ci.yml's program."""
    for job_id, result in needs.items():
        dependency_review_skip_is_allowed = (
            job_id == "dependency-review"
            and result == "skipped"
            and (event_name != "pull_request" or repository != UPSTREAM_REPOSITORY)
        )
        if result != "success" and not dependency_review_skip_is_allowed:
            return 1
    return 0


GATE_CASE_DATA = [
    ({}, "push", UPSTREAM_REPOSITORY),
    ({"test": "success"}, "push", UPSTREAM_REPOSITORY),
    ({"test": "success", "lint": "success"}, "pull_request", UPSTREAM_REPOSITORY),
    *[
        ({"test": result}, "pull_request", UPSTREAM_REPOSITORY)
        for result in ("failure", "cancelled", "timed_out", "skipped")
    ],
    ({"test": "skipped"}, "push", UPSTREAM_REPOSITORY),
    ({"test": "failure", "coverage-ratchet": "skipped"}, "pull_request", UPSTREAM_REPOSITORY),
    ({"test": "success", "coverage-ratchet": "failure"}, "merge_group", UPSTREAM_REPOSITORY),
    ({"filtered-gate": "success"}, "merge_group", UPSTREAM_REPOSITORY),
    ({"filtered-gate": "failure"}, "merge_group", UPSTREAM_REPOSITORY),
    *[
        ({"dependency-review": result}, event_name, repository)
        for result in ("success", "failure", "cancelled", "timed_out", "skipped")
        for event_name, repository in (
            ("push", UPSTREAM_REPOSITORY),
            ("merge_group", UPSTREAM_REPOSITORY),
            ("pull_request", UPSTREAM_REPOSITORY),
            ("pull_request", "fork-owner/cli-agent-orchestrator"),
        )
    ],
]


def test_ci_gate_needs_every_other_ci_job():
    """A newly added job must not silently escape the aggregate verdict."""
    jobs = _ci_jobs()
    gate = jobs["ci-gate"]
    filtered = set(jobs["filtered-gate"]["needs"]) - {"changed-paths"}
    assert set(gate["needs"]) == set(jobs) - filtered - {"ci-gate"}
    assert "e2e-mock" in gate["needs"]
    assert filtered == {
        job_id for job_id, job in jobs.items() if job.get("needs") == "changed-paths"
    }
    assert (
        len(gate["needs"]) <= 20
    ), "Put a new top-level CI job behind an intermediate gate so ci-gate's needs stays bounded and readable."
    assert (
        len(jobs["filtered-gate"]["needs"]) <= 20
    ), "Put a new top-level CI job behind an intermediate gate so ci-gate's needs stays bounded and readable."


MOVED_TO_CODE_QUALITY = [
    "uv run python scripts/validate_markdown_links.py",
    "make check-agent-plugins-schemas",
    "make check-agent-plugin",
    "make check-agent-plugin-links",
]


@pytest.mark.parametrize("command", MOVED_TO_CODE_QUALITY)
def test_the_repository_file_checks_run_once_and_unfiltered_in_code_quality(command: str):
    """#1726 moved these out of `Unit Tests`, so a path filter on it can't skip them on docs PRs."""
    jobs = _ci_jobs()
    lint = jobs["lint"]
    assert "if" not in lint and "needs" not in lint
    steps = [step for step in lint["steps"] if step.get("run") == command]
    assert len(steps) == 1, f"Code Quality must run {command!r} exactly once"
    assert "if" not in steps[0] and "continue-on-error" not in steps[0]
    for job_id, job in jobs.items():
        if job_id != "lint":
            assert command not in [step.get("run") for step in job.get("steps", [])], job_id


def test_keyless_e2e_job_runs_on_every_pr_without_secrets():
    workflow = yaml.safe_load(CI_WORKFLOW.read_text())
    jobs = _ci_jobs()
    job = jobs["e2e-mock"]
    assert job["permissions"] == {"contents": "read"}
    assert job["timeout-minutes"] >= 30
    assert job["timeout-minutes"] > sum(step.get("timeout-minutes", 0) for step in job["steps"])
    setup_uv = next(step for step in job["steps"] if step.get("name") == "Install uv")
    uv_pins = {
        step["uses"]
        for other_job in jobs.values()
        for step in other_job.get("steps", [])
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    }
    assert uv_pins == {setup_uv["uses"]}
    assert "if" not in job and "needs" not in job
    runs = [step.get("run", "") for step in job["steps"]]
    install_tmux = next(step for step in job["steps"] if step.get("name") == "Install tmux")
    assert install_tmux["timeout-minutes"] == 5
    assert install_tmux["run"] == (
        "command -v tmux || {\n"
        "  sudo apt-get -o Acquire::Retries=3 -o Acquire::http::Timeout=20 update\n"
        "  sudo apt-get -o Acquire::Retries=3 -o Acquire::http::Timeout=20 install -y --no-install-recommends tmux\n"
        "}\n"
    )
    sync = next(step for step in job["steps"] if step.get("name") == "Install dependencies")
    assert sync["timeout-minutes"] >= 20
    assert "uv sync --locked --all-extras --dev" in sync["run"]
    assert any(
        "-m e2e test/e2e/test_mock_cli_orchestration.py" in run and "-u PYTEST_ADDOPTS" in run
        for run in runs
    )
    e2e = next(step for step in job["steps"] if step.get("name") == "Run keyless orchestration e2e")
    assert e2e["env"]["CAO_MUST_RUN"] == "e2e-mock"
    assert "CAO_MUST_RUN" not in e2e["run"]
    assert "secrets" not in str(job)
    assert "secrets" not in str(workflow.get("env", {}))
    logs = next(
        step for step in job["steps"] if step.get("name") == "Show cao-server log on failure"
    )
    assert logs["if"] == "failure() || cancelled()"
    basetemp = '--basetemp="${RUNNER_TEMP}/cao-e2e-pytest"'
    assert basetemp in e2e["run"]
    assert '"${RUNNER_TEMP}/cao-e2e-pytest"' in logs["run"]
    assert '"${RUNNER_TEMP}/cao-e2e-claude-pytest"' in logs["run"]
    # The mock_cli session home and the Claude fixture's cao_home_claude* both match.
    assert "*/cao_home*/server.log" in logs["run"]


def test_keyless_e2e_job_runs_the_real_claude_cli_against_a_fake_model():
    """#1489: the pinned, checksum-verified Claude Code binary runs on every PR, keyless."""
    steps = _ci_jobs()["e2e-mock"]["steps"]
    names = [step.get("name") for step in steps]
    install = steps[names.index("Install Claude Code")]
    run = steps[names.index("Run real Claude Code e2e against a fake model")]
    assert names.index("Install dependencies") < names.index("Install Claude Code")
    assert names.index("Install Claude Code") < names.index(run["name"])
    assert install["uses"] == "./.github/actions/install-claude-code"
    assert run["env"] == {
        "CAO_MUST_RUN": "e2e-claude-fake",
        "CAO_E2E_CLAUDE_BIN": "/usr/local/bin/claude",
    }
    assert "-m e2e test/e2e/test_claude_code_fake_llm.py" in run["run"]
    assert "-u PYTEST_ADDOPTS" in run["run"] and "secrets." not in str(run)
    assert install["timeout-minutes"] and run["timeout-minutes"]

    action = yaml.safe_load(
        (CI_WORKFLOW.parents[1] / "actions" / "install-claude-code" / "action.yml").read_text()
    )
    (step,) = action["runs"]["steps"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", step["env"]["CLAUDE_CODE_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{64}", step["env"]["CLAUDE_CODE_SHA256"])
    script = step["run"]
    # The mismatch branch itself must stop the run before anything is installed.
    compare = script.index('if [ "${ACTUAL_SHA256}" != "${CLAUDE_CODE_SHA256}" ]; then')
    install = script.index("sudo install")
    mismatch = script[compare:install]
    assert "sha256sum claude" in script[:compare]
    # Split on the `fi` keyword line, not the substring: "file" or "verification"
    # in the error text must not end the branch early.
    branch = re.split(r"^\s*fi\s*$", mismatch, maxsplit=1, flags=re.M)[0]
    assert "exit 1" in branch, "a hash mismatch must exit before install"
    assert "install.sh" not in script and "| bash" not in script and "| sh" not in script


def _filtered_jobs_mapping() -> dict[str, str]:
    program = ast.parse(_filtered_python())
    return next(
        ast.literal_eval(statement.value)
        for statement in program.body
        if isinstance(statement, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "filtered_jobs"
            for target in statement.targets
        )
    )


def test_every_filtered_condition_and_gate_mapping_refer_to_the_same_filter():
    jobs = _ci_jobs()
    mapping = _filtered_jobs_mapping()
    expected = {
        **{
            job_id: name
            for name in ("antigravity", "claude", "codex", "kiro")
            for job_id in (f"provider-{name}", f"provider-{name}-lint")
        },
        "robotics-transport": "transport",
        "robotics-factory": "factory",
        "docs-build": "docs",
        "hermes-cao-shelf-page": "hermes_shelf",
        "cao-shelf-apps": "cao_shelf",
        "remote-ec2-cdk": "remote_ec2_cdk",
    }
    assert mapping == expected
    assert set(jobs["filtered-gate"]["needs"]) == set(mapping) | {"changed-paths"}
    # `python` reaches ci.yml as `unit_matrix`, the Unit Tests legs it selects.
    assert set(jobs["changed-paths"]["outputs"]) == (
        set(FILTERS) | set(EXCLUDE_FILTERS) - {"python"} | {"unit_matrix"}
    )
    for job_id, filter_name in mapping.items():
        assert jobs[job_id]["if"] == (
            "${{ needs.changed-paths.outputs." + filter_name + " == 'true' }}"
        )


def test_all_new_jobs_hold_only_the_permissions_they_need():
    jobs = _ci_jobs()
    for job_id in _filtered_jobs_mapping() | {"changed-paths": ""}:
        assert jobs[job_id]["permissions"] == {"contents": "read"}
    for gate_id in ("filtered-gate", "ci-gate"):
        assert jobs[gate_id]["permissions"] == {}


@pytest.mark.parametrize(
    ("job_id", "target"),
    [
        ("provider-antigravity", "test/providers/test_antigravity_cli_*.py"),
        ("provider-claude", "test/providers/test_claude_code_*.py"),
        ("provider-claude", "test/providers/test_busy_pattern_settled_output_guard.py"),
        ("provider-codex", "test/providers/test_codex_*.py"),
        ("provider-kiro", "test/providers/test_kiro_cli_*.py"),
        ("robotics-transport", "examples/showcases/robotics/cross-zone-transport"),
        ("robotics-factory", "examples/showcases/robotics/hierarchical-factory"),
        ("cao-shelf-apps", '"$SHELF/shelf-core/tests"'),
        ("cao-shelf-apps", '"$SHELF/kiro-crew/tests"'),
        ("cao-shelf-apps", '"$SHELF/hermes/tests"'),
        ("cao-shelf-apps", "pytest -c e2e/pytest.ini e2e/rig"),
        ("cao-shelf-apps", '"$SHELF/shelf-core/scripts/check_fixtures.py"'),
        ("cao-shelf-apps", "npm run test:coverage"),
        # the non-test gates (#1698 review F6): deleting one of these must fail a test
        ("cao-shelf-apps", "uv run black --check --config pyproject.toml $PY_DIRS"),
        ("cao-shelf-apps", "uv run isort --check-only --settings-path pyproject.toml $PY_DIRS"),
        ("cao-shelf-apps", 'mypy --strict --config-file mypy.ini "$SHELF/shelf-core/cao_shelf"'),
        ("cao-shelf-apps", '"$SHELF/kiro-crew/backend/server.py"'),
        ("cao-shelf-apps", 'shellcheck --norc -x -P SCRIPTDIR "$SHELF/kiro-crew/install.sh"'),
        ("cao-shelf-apps", 'shellcheck --norc -x -P SCRIPTDIR "$SHELF/hermes/install.sh"'),
        ("cao-shelf-apps", 'shellcheck --norc -x -P SCRIPTDIR "$EXAMPLE"/e2e/rig/*.sh'),
        ("cao-shelf-apps", "node scripts/gen-types.mjs --check"),
        ("cao-shelf-apps", "npm run lint"),
        ("cao-shelf-apps", "npm run typecheck"),
        ("cao-shelf-apps", "python3 scripts/inputs_hash.py --check"),
        ("cao-shelf-apps", "git diff --exit-code -- bundle/"),
        ("cao-shelf-apps", "npm run check:bundle"),
        # the Hermes page gates: deleting one of these must fail a test
        ("hermes-cao-shelf-page", "npm run typecheck"),
        ("hermes-cao-shelf-page", "npm run lint"),
        ("hermes-cao-shelf-page", "npm run test:coverage"),
        (
            "hermes-cao-shelf-page",
            "python3 ../../kiro-crew/ui/scripts/inputs_hash.py --stamp ../desktop/.inputs-sha256 --check .",
        ),
        ("hermes-cao-shelf-page", "npm run build"),
        ("hermes-cao-shelf-page", "git diff --exit-code -- ../desktop/"),
        ("hermes-cao-shelf-page", "npm run check:bundle"),
        ("hermes-cao-shelf-page", "npm test"),
    ],
)
def test_moved_jobs_keep_the_filtered_test_targets(job_id: str, target: str):
    job = _ci_jobs()[job_id]
    runs = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert target in runs or any(step.get("working-directory") == target for step in job["steps"])


def _shelf_steps() -> list[dict]:
    return _ci_jobs()["cao-shelf-apps"]["steps"]


def _shelf_step(name_start: str) -> dict:
    (step,) = [s for s in _shelf_steps() if s.get("name", "").startswith(name_start)]
    return step


@pytest.mark.parametrize(
    ("name_start", "cov_target", "floor"),
    [
        ("Backend tests", '--cov="$SHELF/shelf-core/cao_shelf"', 91),
        ("Hermes plugin route tests", '--cov="$SHELF/hermes/dashboard"', 94),
    ],
)
def test_the_cao_shelf_python_floors_stay_in_place(name_start: str, cov_target: str, floor: int):
    run = _shelf_step(name_start)["run"]
    assert cov_target in run and "--cov-branch" in run
    assert f"--cov-fail-under={floor}" in run


def test_the_cao_shelf_rig_runs_after_npm_ci_and_may_not_skip_for_a_missing_install():
    names = [s.get("name", "") for s in _shelf_steps()]
    npm_ci = names.index("Install Kiro Crew page dependencies (exact pins, install scripts off)")
    rig = names.index("Kiro Crew rig tests")
    assert npm_ci < rig
    assert _shelf_step("Kiro Crew rig tests")["env"] == {"CAO_SHELF_NO_SKIPS": "1"}
    assert _shelf_step("Kiro Crew App tests")["env"] == {"CAO_SHELF_NO_SKIPS": "1"}


def test_the_cao_shelf_gates_name_their_config_files():
    """A nearer unowned pytest.ini or mypy.ini must not replace the owned ones (#1698 review F1)."""
    assert "pytest -c e2e/pytest.ini" in _shelf_step("Kiro Crew rig tests")["run"]
    run = _shelf_step("Backend type check")["run"]
    assert run.count("mypy --strict --config-file mypy.ini") == 2
    # every pytest run in the job names the root config
    for step in _shelf_steps():
        for line in str(step.get("run", "")).splitlines():
            if " pytest " in f" {line} ":
                assert "pytest -c " in line, (step.get("name"), line)
    fmt = _shelf_step("Python format")["run"]
    assert "black --check --config pyproject.toml" in fmt
    assert "isort --check-only --settings-path pyproject.toml" in fmt


def test_the_cao_shelf_suites_also_run_on_python_3_11():
    step = _shelf_step("Backend and Hermes route tests on Python 3.11")
    assert "uv sync --locked --all-extras --dev --python 3.11" in step["run"]
    for suite in ("shelf-core", "kiro-crew", "hermes"):
        assert f'"$SHELF/{suite}/tests"' in step["run"]
    # its own environment, so the 3.12 steps before it keep theirs
    assert step["env"]["UV_PROJECT_ENVIRONMENT"] != ".venv"


def test_ci_gate_must_run_with_minimal_permissions_and_no_checkout():
    """A required future gate must still report after a failed or cancelled job."""
    for gate_id in ("ci-gate", "filtered-gate"):
        gate = _ci_jobs()[gate_id]
        assert gate["if"] == "${{ always() }}"
        assert gate["permissions"] == {}
        assert all(
            not step.get("uses", "").startswith("actions/checkout@")
            for step in gate["steps"]
            if isinstance(step, dict)
        )
        assert "${{" not in gate["steps"][0]["run"]


def test_dependency_review_job_matches_the_gate_skip_rule():
    """The job must run exactly when ci-gate requires its result."""
    job = _ci_jobs()["dependency-review"]
    assert job["if"] == (
        "github.event_name == 'pull_request' && " f"github.repository == '{UPSTREAM_REPOSITORY}'"
    )


@pytest.mark.parametrize(("needs", "event_name", "repository"), GATE_CASE_DATA)
def test_ci_gate_exit_code_matches_the_documented_rule(
    needs: dict[str, str], event_name: str, repository: str
):
    assert _gate_exit_code(needs, event_name, repository) == _expected_exit_code(
        needs, event_name, repository
    )


@pytest.mark.parametrize("job_id, filter_name", _filtered_jobs_mapping().items())
def test_filtered_job_verdict(job_id: str, filter_name: str):
    for result, path_value, expected in (
        ("success", "true", 0),
        ("failure", "true", 1),
        ("skipped", "false", 0),
        ("skipped", "true", 1),
        ("skipped", "", 1),
        ("failure", "false", 1),
        ("cancelled", "false", 1),
    ):
        assert _filtered_exit_code({job_id: result}, {filter_name: path_value}) == expected


def test_changed_paths_failure_never_allows_a_skip():
    assert (
        _filtered_exit_code(
            {"changed-paths": "failure", "docs-build": "skipped"}, {"docs": "false"}
        )
        == 1
    )


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        (
            "dependency-review condition requires both exceptions",
            'or repository != "awslabs/cli-agent-orchestrator"',
            'and repository != "awslabs/cli-agent-orchestrator"',
        ),
        ("failures exit nonzero", "sys.exit(1)", "sys.exit(0)"),
        (
            "cancelled and skipped jobs fail",
            'result != "success"',
            'result == "failure"',
        ),
        (
            "only dependency-review may skip",
            'job_id == "dependency-review"',
            "True",
        ),
        ("always gate condition is retained", "if: ${{ always() }}", ""),
        (
            "always gate condition is not replaced",
            "if: ${{ always() }}",
            "if: ${{ !cancelled() }}",
        ),
    ],
)
def test_ci_gate_mutants_fail_the_gate_contract(tmp_path: Path, name: str, before: str, after: str):
    """Each review mutant must violate an assertion above on a scratch workflow."""
    mutant = tmp_path / f"{name}.yml"
    source = CI_WORKFLOW.read_text()
    prefix, separator, gate_source = source.partition("  ci-gate:\n")
    assert separator and gate_source.count(before) == 1
    mutant.write_text(prefix + separator + gate_source.replace(before, after))

    if name.startswith("always gate"):
        assert _ci_jobs(mutant)["ci-gate"].get("if") != "${{ always() }}"
        return

    mismatches = [
        (needs, event_name, repository)
        for needs, event_name, repository in GATE_CASE_DATA
        if _gate_exit_code(needs, event_name, repository, mutant)
        != _expected_exit_code(needs, event_name, repository)
    ]
    assert mismatches, f"{name} unexpectedly passed the independent rule grid"


def test_unit_tests_always_run_and_drop_only_the_3_11_leg_for_non_python_changes():
    """The suite reads docs, skills and workflows, so it may never be skipped."""
    jobs = _ci_jobs()
    job = jobs["test"]
    assert "if" not in job
    # A list: the string "changed-paths" would make it a filtered, skippable job.
    assert job["needs"] == ["changed-paths"]
    assert "test" in jobs["ci-gate"]["needs"]
    assert "test" not in jobs["filtered-gate"]["needs"]
    assert job["name"] == "Unit Tests (${{ matrix.label }})"
    assert job["strategy"] == {
        # One failed part must not cancel the others: re-running failed jobs then
        # repeats that part alone.
        "fail-fast": False,
        "matrix": "${{ fromJSON(needs.changed-paths.outputs.unit_matrix) }}",
    }
    # The leg that claims the must-run gate, uploads its coverage and installs
    # Trivy is the one that always runs.
    steps = {step.get("name"): step for step in job["steps"]}
    assert steps["Install Trivy for inventory regressions"]["if"] == (
        "matrix.python-version == '3.12'"
    )
    assert steps["Upload the part's coverage and report"]["if"] == (
        "matrix.python-version == '3.12'"
    )


def test_changed_paths_is_bounded_because_unit_tests_and_filtered_jobs_wait_on_it():
    timeout = _ci_jobs()["changed-paths"].get("timeout-minutes")
    assert isinstance(timeout, int) and 0 < timeout <= 10, timeout


def test_the_pinned_claude_version_lives_only_in_the_install_action():
    """Docs and ci.yml point at CLAUDE_CODE_VERSION instead of copying it, so a bump
    that edits only action.yml leaves nothing stale (#1873 review)."""
    root = CI_WORKFLOW.parents[2]
    action = yaml.safe_load((root / ".github/actions/install-claude-code/action.yml").read_text())
    version = action["runs"]["steps"][0]["env"]["CLAUDE_CODE_VERSION"]
    for relpath in (".github/workflows/ci.yml", "DEVELOPMENT.md"):
        assert version not in (root / relpath).read_text(), relpath


def test_only_the_3_12_unit_leg_measures_coverage():
    """#1726: 3.11 runs the same selection with --no-cov; 3.12 keeps the gate and the uploads."""
    steps = _ci_jobs()["test"]["steps"]
    run = next(step for step in steps if step.get("name") == "Run unit tests with coverage")
    assert run["env"]["PYTEST_ADDOPTS"] == (
        "${{ matrix.python-version == '3.11' && '--no-cov' || '' }}"
    )
    assert "--no-cov" not in run["run"], "3.12 must keep measuring coverage"
    # A part covers less than the suite, so no limit may be checked on one.
    assert "--cov-fail-under" not in run["run"]
    upload = next(step for step in steps if "upload-artifact@" in step.get("uses", ""))
    assert upload.get("if") == "matrix.python-version == '3.12'"


def test_the_limits_are_checked_only_after_every_part_is_combined():
    """#1726: a part alone passes no floor, and a missing part must not pass one either."""
    jobs = _ci_jobs()
    run = next(
        step for step in jobs["test"]["steps"] if step.get("name") == "Run unit tests with coverage"
    )
    assert run["env"]["CAO_TEST_PART"] == "${{ matrix.part }}"
    assert run["env"]["CAO_TEST_PART_REPORT"] == ("unit-part/report-${{ strategy.job-index }}.json")
    # Packing binds the coverage file to its report; the check refuses any other file.
    pack = next(s for s in jobs["test"]["steps"] if s.get("name") == "Pack the part's coverage")
    assert pack["if"] == "matrix.python-version == '3.12'"
    assert pack["env"] == {"JOB_INDEX": "${{ strategy.job-index }}"}
    assert pack["run"] == (
        'uv run python scripts/unit_test_parts.py pack "unit-part/report-$JOB_INDEX.json"'
    )
    upload = next(s for s in jobs["test"]["steps"] if "upload-artifact@" in s.get("uses", ""))
    # strategy.job-index is unique per leg; `/` in matrix.part is not allowed in a name.
    assert upload["with"]["name"] == "unit-part-${{ strategy.job-index }}"
    assert upload["with"]["path"] == "unit-part/"
    # Skipping it would hide a missing part, so a missing file is an error here.
    assert upload["with"]["if-no-files-found"] == "error"

    ratchet = jobs["coverage-ratchet"]
    assert ratchet["needs"] == ["test", "cao-mcp-apps"]
    assert 10 <= ratchet["timeout-minutes"] <= 30, "a hang must not hold the gate for 360 min"
    # A failed 3.11 leg or MCP Apps job must not cost the Codecov upload. A failed part
    # still fails this job: its artifact is missing. ci-gate fails on every other result.
    assert ratchet["if"] == "${{ !cancelled() }}"
    assert "continue-on-error" not in ratchet
    assert not any("if" in s or "continue-on-error" in s for s in ratchet["steps"])
    download = next(
        s for s in ratchet["steps"] if s.get("with", {}).get("pattern") == "unit-part-*"
    )
    assert download["with"]["path"] == "unit-parts" and download["with"]["merge-multiple"]
    names = [step.get("name") for step in ratchet["steps"]]
    combine = next(s for s in ratchet["steps"] if s.get("name") == "Check and combine the parts")
    assert combine["env"] == {"UV_PYTHON": "3.12", "CAO_MUST_RUN": "unit"}
    order = [
        "scripts/unit_test_parts.py check unit-parts",
        "coverage combine unit-parts/coverage-*",
        "coverage xml",
        "coverage json",
        # Unrounded like pytest-cov's --cov-fail-under: without a precision,
        # coverage.py rounds 79.6 up to 80 and passes it.
        "coverage report --show-missing --precision=2 --fail-under=80",
    ]
    positions = [combine["run"].index(command) for command in order]
    assert positions == sorted(positions)
    assert names.index(combine["name"]) < names.index("Upload coverage to Codecov")
    assert names.index(combine["name"]) < names.index("Coverage ratchet")
    # The frontend summary is missing when MCP Apps fails, so the upload comes first.
    frontend = names.index("Download frontend coverage summary")
    assert names.index("Upload coverage to Codecov") < frontend


def test_a_part_can_be_re_run_days_later():
    """Re-running one failed job needs the other jobs' artifacts from the first attempt."""
    jobs = _ci_jobs()
    uploads = [
        step["with"]["retention-days"]
        for job_id in ("test", "cao-mcp-apps")
        for step in jobs[job_id]["steps"]
        if "upload-artifact@" in step.get("uses", "")
        and step["with"]["name"].startswith(("unit-part-", "coverage-ratchet-"))
    ]
    assert uploads == [7, 7]


# Bare names too: `from sys import version_info`, `platform.python_version_tuple()`.
# Known limit: feature detection (a 3.11-only `except ImportError` fallback) reads
# no version name, so this cannot see it.
_READS_PYTHON_VERSION = re.compile(
    r"\b(?:version_info|hexversion|python_version(?:_tuple)?)\b"
    r"|\bsys\.version\b|\bsys\.implementation\.version\b"
)


def test_no_source_module_branches_on_the_python_version():
    """The 3.11 leg skips coverage because it would cover the same lines as 3.12.
    A version check in src/ would make 3.11-only lines invisible to the floor."""
    pattern = _READS_PYTHON_VERSION
    src = Path(__file__).resolve().parents[1] / "src"
    hits = [
        str(path.relative_to(src))
        for path in sorted(src.rglob("*.py"))
        if pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert not hits, (
        f"{hits} branch on the Python version: measure coverage on 3.11 again "
        "(drop PYTEST_ADDOPTS=--no-cov in ci.yml) or keep the check out of src/"
    )


@pytest.mark.parametrize(
    "source",
    [
        "import sys\nif sys.version_info >= (3, 12): pass\n",
        "from sys import version_info\n",
        "import sys\nNEW = sys.hexversion > 0x030C0000\n",
        "import platform\nV = platform.python_version_tuple()\n",
        "from platform import python_version\n",
        "import sys\nOLD = sys.version.startswith('3.11')\n",
        "import sys\nNEW = sys.implementation.version >= (3, 12)\n",
    ],
)
def test_the_version_guard_catches_each_way_to_read_the_python_version(source: str):
    assert _READS_PYTHON_VERSION.search(source)


def test_every_codecov_upload_names_its_report_with_files():
    """codecov-action v5+ takes `files`; `file` is ignored with a warning (#1726)."""
    uploads = [
        (job_id, step)
        for job_id, job in _ci_jobs().items()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("codecov/codecov-action@")
    ]
    assert uploads
    for job_id, step in uploads:
        assert "file" not in step.get("with", {}), job_id
        assert step["with"]["files"] == "./coverage.xml", job_id


def test_no_xdist_group_mark_while_unit_tests_use_worksteal():
    """``--dist worksteal`` ignores ``xdist_group`` marks without a warning, so a
    mark added to keep two tests off the same worker would silently not apply
    (#1939). Fail instead, and say what to change."""
    # The step's run command only: the workflow's comments name worksteal too.
    unit = next(
        step["run"]
        for step in _ci_jobs()["test"]["steps"]
        if step.get("name") == "Run unit tests with coverage"
    )
    if not re.search(r"--dist[= ]worksteal\b", unit):
        pytest.skip("Unit Tests no longer use --dist worksteal")
    this_file = Path(__file__).resolve()
    offenders = sorted(
        str(path.relative_to(REPO_ROOT))
        for root in ("test", "examples")
        for path in (REPO_ROOT / root).rglob("*.py")
        if path.resolve() != this_file
        and "node_modules" not in path.parts
        and "xdist_group" in path.read_text(encoding="utf-8", errors="replace")
    )
    assert not offenders, (
        f"{offenders} use an xdist_group mark, which --dist worksteal ignores. "
        "Switch the Unit Tests step in ci.yml back to --dist loadgroup (and the "
        "comment, the cao-contributing skill row and test_must_run_gate.py's XDIST), "
        "or isolate the shared resource instead of grouping."
    )
