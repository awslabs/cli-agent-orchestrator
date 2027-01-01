"""Keep the path-aware gate's change range and filters trustworthy."""

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st

from scripts import ci_changed_paths
from scripts.ci_changed_paths import (
    EXCLUDE_EXCEPTIONS,
    EXCLUDE_FILTERS,
    FILTERS,
    changed_revisions,
    matching_filters,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
PROVIDER_PATHS = {
    "antigravity": {
        "src/cli_agent_orchestrator/providers/antigravity_cli.py",
        "test/providers/test_antigravity_cli_*.py",
        "test/providers/fixtures/agy_*.txt",
        "pyproject.toml",
    },
    "claude": {
        "src/cli_agent_orchestrator/providers/claude_code.py",
        "test/providers/test_claude_code_*.py",
        "test/providers/test_busy_pattern_settled_output_guard.py",
        "pyproject.toml",
    },
    "codex": {
        "src/cli_agent_orchestrator/providers/codex.py",
        "test/providers/test_codex_*.py",
        "test/providers/fixtures/codex_*.txt",
        "pyproject.toml",
    },
    "kiro": {
        "src/cli_agent_orchestrator/providers/kiro_cli.py",
        "test/providers/test_kiro_cli_*.py",
        "test/providers/fixtures/kiro_cli_*.txt",
        "pyproject.toml",
    },
}
PROVIDER_WORKFLOWS = {
    "antigravity": "test-antigravity-cli-provider.yml",
    "claude": "test-claude-code-provider.yml",
    "codex": "test-codex-provider.yml",
    "kiro": "test-kiro-cli-provider.yml",
}


@pytest.mark.parametrize(("name", "paths"), PROVIDER_PATHS.items())
def test_provider_filters_cover_source_paths_without_dead_workflows(name: str, paths: set[str]):
    assert set(FILTERS[name]) == paths | {
        ".github/workflows/ci.yml",
        "scripts/ci_changed_paths.py",
    }
    assert not (WORKFLOWS / PROVIDER_WORKFLOWS[name]).exists()


def test_filters_do_not_reference_deleted_robotics_workflows():
    assert all(
        not pattern.endswith(("robotics-transport.yml", "robotics-factory.yml"))
        for patterns in FILTERS.values()
        for pattern in patterns
    )


def test_filters_do_not_use_double_star_slash():
    assert all(
        "**/" not in pattern for patterns in FILTERS.values() for pattern in patterns
    ), "GitHub paths treats **/ as zero or more folders, but Python fnmatch does not"


@pytest.mark.parametrize("name", ("transport", "factory"))
def test_robotics_filters_cover_example_and_shared_sources(name: str):
    example = "cross-zone-transport" if name == "transport" else "hierarchical-factory"
    assert {
        f"examples/showcases/robotics/{example}/**",
        "src/cli_agent_orchestrator/models/provider.py",
        "src/cli_agent_orchestrator/schemas/agent_profile.schema.json",
        "src/cli_agent_orchestrator/utils/enforcement.py",
    } <= set(FILTERS[name])


def test_changes_to_detector_or_ci_trigger_every_filtered_job():
    assert all(matching_filters(["scripts/ci_changed_paths.py"]).values())
    assert all(matching_filters([".github/workflows/ci.yml"]).values())


def test_keyless_e2e_is_unfiltered_even_for_unrelated_changes():
    workflow = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    job = workflow["jobs"]["e2e-mock"]
    assert "if" not in job and "needs" not in job
    assert "e2e-mock" not in workflow["jobs"]["filtered-gate"]["needs"]


def test_changed_paths_detector_requires_workflow_code_owner_review():
    entries = [
        line.split("#", 1)[0].split()
        for line in (WORKFLOWS.parent / "CODEOWNERS").read_text().splitlines()
    ]
    assert ["/.github/workflows/", "@awslabs/multiq"] in entries
    assert ["/scripts/ci_changed_paths.py", "@awslabs/multiq"] in entries


def test_docs_pr_build_does_not_share_production_deploy_concurrency_group():
    doc = yaml.safe_load((WORKFLOWS / "gh-pages.yml").read_text())
    assert doc["concurrency"]["group"] == (
        "${{ github.event_name == 'pull_request' && format('docs-pr-{0}', github.ref) || 'pages' }}"
    )
    assert doc["concurrency"]["cancel-in-progress"] is False


def test_pr_uses_checkout_merge_commit(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GITHUB_SHA", "merge")
    assert changed_revisions("pull_request", {"pull_request": {"base": {"sha": "base"}}}) == (
        "base",
        "merge",
    )


def test_filter_matches_nested_docs_and_does_not_match_unrelated():
    assert matching_filters(["docusaurus/src/index.ts"])["docs"]
    assert not any(matching_filters(["README.md"]).values())


@pytest.mark.parametrize(
    "path",
    [
        "apps/cao-shelf/shelf-core/cao_shelf/poller.py",
        "apps/cao-shelf/shelf-core/schemas/shelf.schema.json",
        "apps/cao-shelf/kiro-crew/backend/server.py",
        "apps/cao-shelf/kiro-crew/ui/src/components/AnswerBox.tsx",
        "apps/cao-shelf/kiro-crew/ui/vitest.config.ts",
        "apps/cao-shelf/kiro-crew/install.sh",
        "apps/cao-shelf/hermes/dashboard/plugin_api.py",
        "apps/cao-shelf/hermes/desktop/plugin.js",
        # the example the job runs the rig of
        "examples/ui/apps/cao-shelf/kiro-crew/e2e/rig/fake_cao.py",
        "examples/ui/apps/cao-shelf/kiro-crew/e2e/pytest.ini",
        # read by the job from outside the app folders
        "src/cli_agent_orchestrator/ops_mcp_server/server.py",
        "src/cli_agent_orchestrator/plugins/registry.py",
        # CAO files shelf-core's tests read or import (pr-review F3 on #2048)
        "src/cli_agent_orchestrator/constants.py",
        "src/cli_agent_orchestrator/models/provider.py",
        "src/cli_agent_orchestrator/providers/kiro_identity.py",
        "src/cli_agent_orchestrator/services/terminal_service.py",
        "test/providers/fixtures/claude_code_2351_ask_user_question.txt",
        "test/providers/fixtures/claude_code_2358_ask_multiselect.txt",
        "test/providers/fixtures/claude_code_2358_ask_multiselect_after_1.txt",
        "test/providers/fixtures/claude_code_2358_ask_two_questions.txt",
        "test/providers/fixtures/claude_code_2358_ask_two_questions_after_1.txt",
        "test/providers/fixtures/claude_code_896_herdr_two_question_page1.txt",
        # the shipped-set recorder the page's vite.config.ts imports (and its tsc interface)
        "scripts/shipped-packages.mjs",
        "scripts/shipped-packages.d.mts",
        # the dependency gate code whose check of the page's build record the job runs
        "scripts/dependency_security.py",
        ".github/dependency-security/policy.json",
        "test/test_dependency_security_review.py",
        "test/test_dependency_security_shipped.py",
        "pyproject.toml",
        "uv.lock",
        "mypy.ini",
    ],
)
def test_cao_shelf_changes_select_the_cao_shelf_apps_job(path: str):
    assert matching_filters([path])["cao_shelf"]


@pytest.mark.parametrize(
    "path",
    [
        "examples/ui/ag-ui/README.md",
        "examples/ui/apps/README.md",
        "src/cli_agent_orchestrator/api/main.py",
        "README.md",
    ],
)
def test_unrelated_changes_do_not_select_the_cao_shelf_apps_job(path: str):
    assert not matching_filters([path])["cao_shelf"]


_CAO_FROM = re.compile(r"^\s*from\s+(cli_agent_orchestrator[\w.]*)\s+import[ \t]+([\w \t,]+)", re.M)
_CAO_IMPORT = re.compile(r"^\s*import\s+(cli_agent_orchestrator[\w.]*)", re.M)
_CAO_STRING_IMPORT = re.compile(r"[\"'](cli_agent_orchestrator(?:\.\w+)+)[\"']")
_REPO_PATH = re.compile(r"(?:ROOT\.parents\[2\]|REPO)\s*((?:/\s*\"[^\"]+\"\s*)+)")


def _module_file(module: str) -> Path | None:
    base = ROOT / "src" / Path(*module.split("."))
    for found in (base.with_suffix(".py"), base / "__init__.py"):
        if found.is_file():
            return found
    return None


def _cao_files_the_shelf_tests_use() -> set[str]:
    """Each CAO module the cao-shelf tests import, and each repository file they read by path."""
    used: set[str] = set()
    for test in sorted((ROOT / "apps" / "cao-shelf").glob("*/tests/**/*.py")):
        text = test.read_text(encoding="utf-8")
        modules = _CAO_IMPORT.findall(text) + _CAO_STRING_IMPORT.findall(text)
        for package, names in _CAO_FROM.findall(text):
            # ``from package import module`` imports the module; ``from module import name`` the module
            modules += [
                f"{package}.{name}" if _module_file(f"{package}.{name}") else package
                for name in re.findall(r"\w+", names)
            ]
        for module in modules:
            found = _module_file(module)
            assert found is not None, f"{test}: {module}"
            used.add(found.relative_to(ROOT).as_posix())
        for parts in _REPO_PATH.findall(re.sub(r"\s+", " ", text)):
            relative = "/".join(re.findall(r"\"([^\"]+)\"", parts))
            if not relative.startswith(("apps/", "examples/")):
                used.add(relative)
    return used


def test_the_cao_shelf_filter_covers_every_cao_file_its_tests_use():
    """pr-review F3 on #2048: a change to a CAO file a shelf test reads must run the shelf job."""
    used = _cao_files_the_shelf_tests_use()
    assert "src/cli_agent_orchestrator/providers/kiro_identity.py" in used
    assert "test/providers/fixtures/claude_code_2351_ask_user_question.txt" in used
    assert "test/providers/fixtures/claude_code_2358_ask_multiselect.txt" in used
    assert all((ROOT / path).is_file() for path in used), used
    missed = sorted(path for path in used if not matching_filters([path])["cao_shelf"])
    assert missed == []


@pytest.mark.parametrize(
    "path",
    [
        "apps/cao-shelf/hermes/desktop/plugin.js",
        "apps/cao-shelf/hermes/tests/page/page.test.mjs",
        "apps/cao-shelf/hermes/tests/page/package-lock.json",
        "apps/cao-shelf/hermes/ui/vitest.config.ts",
        "apps/cao-shelf/hermes/ui/src/App.tsx",
        # the shared UI modules: vite.config.ts aliases shelf-core-ui to this tree
        "apps/cao-shelf/shelf-core/ui/logic/shelf.ts",
        # vite.config.ts imports the shipped-set recorder; tsc reads its interface
        "scripts/shipped-packages.mjs",
        "scripts/shipped-packages.d.mts",
        # the drift check runs the Kiro Crew hasher with this page's stamp file
        "apps/cao-shelf/kiro-crew/ui/scripts/inputs_hash.py",
        # the recorded forms page.test.mjs renders (Copilot 5097499334)
        "test/providers/fixtures/claude_code_2351_ask_user_question.txt",
        "test/providers/fixtures/claude_code_2358_ask_multiselect.txt",
        "test/providers/fixtures/claude_code_2358_ask_two_questions.txt",
        "test/providers/fixtures/claude_code_2358_ask_two_questions_after_1.txt",
    ],
)
def test_hermes_page_changes_select_the_hermes_shelf_job(path: str):
    assert matching_filters([path])["hermes_shelf"]


@pytest.mark.parametrize(
    "path",
    [
        # the Python half is the cao-shelf-apps job's, not the page job's
        "apps/cao-shelf/hermes/dashboard/plugin_api.py",
        "apps/cao-shelf/kiro-crew/ui/src/App.tsx",
        # the old location is gone; a change there must not select the page job
        "examples/ui/apps/cao-shelf/hermes/desktop/plugin.js",
        "README.md",
        # shelf-core Python is the cao-shelf-apps job's, not the page job's
        "apps/cao-shelf/shelf-core/cao_shelf/actions.py",
        # a recording the page does not render
        "test/providers/fixtures/claude_code_896_herdr_two_question_page1.txt",
    ],
)
def test_other_changes_do_not_select_the_hermes_shelf_job(path: str):
    assert not matching_filters([path])["hermes_shelf"]


@pytest.mark.parametrize(
    "path",
    [
        "examples/deploy/ec2/cdk/cao_box_stack.py",
        "examples/deploy/ec2/cdk/requirements.txt",
        "examples/deploy/ec2/cdk/snapshot/CaoBox.template.json",
        "examples/deploy/ec2/tests/test_cdk.py",
        "examples/deploy/ec2/README.md",
        # the gate the job runs under
        "test/_must_run.py",
    ],
)
def test_remote_ec2_sample_changes_select_the_cdk_job(path: str):
    assert matching_filters([path])["remote_ec2_cdk"]


@pytest.mark.parametrize(
    "path",
    [
        "examples/deploy/README.md",
        "examples/deploy/ec2-other/app.py",
        "docs/remote.md",
        "src/cli_agent_orchestrator/cli/commands/remote.py",
        "README.md",
    ],
)
def test_other_changes_do_not_select_the_cdk_job(path: str):
    assert not matching_filters([path])["remote_ec2_cdk"]


@pytest.mark.parametrize(
    ("event_name", "payload"),
    [
        ("push", {"before": "base", "after": "head", "commits": [{"modified": ["README.md"]}]}),
        ("push", {"before": "0" * 40, "after": "head"}),
        ("merge_group", {"merge_group": {"base_sha": "base", "head_sha": "head"}}),
        ("merge_group", {"merge_group": {"head_sha": "head"}}),
    ],
)
def test_non_pr_events_select_all_without_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event_name: str, payload: dict
):
    event = tmp_path / "event.json"
    event.write_text(json.dumps(payload))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)

    def unexpected_diff(*args: object, **kwargs: object) -> bytes:
        pytest.fail("push and merge_group must not diff paths")

    monkeypatch.setattr(ci_changed_paths.subprocess, "check_output", unexpected_diff)
    ci_changed_paths.main()
    assert output.read_text().splitlines() == [
        *(f"{name}=true" for name in (*FILTERS, *EXCLUDE_FILTERS)),
        f"unit_matrix={json.dumps(ci_changed_paths.unit_matrix(True))}",
    ]


def test_pull_request_zero_base_refuses_to_write_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # The zero-SHA range guard is reachable only for pull_request events.
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"base": {"sha": "0" * 40}}}))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", "head")
    with pytest.raises(ValueError, match="no valid change range"):
        ci_changed_paths.main()
    assert not output.exists()


@pytest.mark.parametrize(
    ("event_name", "payload", "head"),
    [
        ("pull_request", {"pull_request": {"base": {"sha": ""}}}, "head"),
        ("pull_request", {"pull_request": {"base": {"sha": "base"}}}, ""),
        ("pull_request", {"pull_request": {"base": {}}}, "head"),
        ("workflow_dispatch", {}, "head"),
        ("unknown", {}, "head"),
    ],
)
def test_invalid_ranges_and_events_never_emit_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event_name: str, payload: dict, head: str
):
    event = tmp_path / "event.json"
    event.write_text(json.dumps(payload))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
    monkeypatch.setenv("GITHUB_SHA", head)
    with pytest.raises((ValueError, KeyError)):
        ci_changed_paths.main()
    assert not output.exists()


def test_deleted_file_selects_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"base": {"sha": "base"}}}))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", "head")
    monkeypatch.setattr(
        ci_changed_paths.subprocess,
        "check_output",
        lambda *args, **kwargs: b"src/cli_agent_orchestrator/providers/kiro_cli.py\0",
    )
    ci_changed_paths.main()
    assert "kiro=true\n" in output.read_text()
    assert "docs=false\n" in output.read_text()


def _required_workflow_files() -> set[str]:
    skill = WORKFLOWS.parents[1] / "skills/cao-contributing/references/pr-gating-workflows.md"
    rows = dict(
        re.findall(
            r"^\| \*\*(Secret Scan|cargo-deny|Actions Security)\*\* \(`([^`]+)`\)",
            skill.read_text(),
            re.MULTILINE,
        )
    )
    assert set(rows) == {"Secret Scan", "cargo-deny", "Actions Security"}
    return {"ci.yml", *rows.values()}


@pytest.mark.parametrize("filename", sorted(_required_workflow_files()))
def test_required_workflows_run_for_merge_groups(filename: str):
    spec = yaml.safe_load((WORKFLOWS / filename).read_text())
    triggers = spec.get("on", spec.get(True))
    assert "merge_group" in triggers


def test_secret_scan_covers_the_merge_group_commit_range():
    scan = (WORKFLOWS / "secret-scan.yml").read_text()
    assert "github.event.merge_group.base_sha" in scan
    assert "github.event.merge_group.head_sha" in scan
    assert "github.event_name == 'merge_group'" in scan


def test_pull_request_emits_path_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"base": {"sha": "base"}}}))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", "head")

    def changed_files(command: list[str], **kwargs: object) -> bytes:
        assert command == ["git", "diff", "--name-only", "--no-renames", "-z", "base", "head"]
        return b"docusaurus/src/index.ts\0"

    monkeypatch.setattr(ci_changed_paths.subprocess, "check_output", changed_files)
    ci_changed_paths.main()
    assert "docs=true\n" in output.read_text()
    assert "kiro=false\n" in output.read_text()


def test_unreadable_range_does_not_emit_skip_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"base": {"sha": "base"}}}))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", "head")

    def unreadable_range(command: list[str], **kwargs: object) -> bytes:
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(ci_changed_paths.subprocess, "check_output", unreadable_range)
    with pytest.raises(subprocess.CalledProcessError):
        ci_changed_paths.main()
    assert not output.exists()


def test_renamed_away_provider_file_still_selects_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    original = tmp_path / "src/cli_agent_orchestrator/providers/codex.py"
    original.parent.mkdir(parents=True)
    original.write_text("original provider contents\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    commit = [
        "git",
        "-c",
        "user.name=CI Test",
        "-c",
        "user.email=ci@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "test",
    ]
    subprocess.run(commit, cwd=tmp_path, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path).decode().strip()
    subprocess.run(
        [
            "git",
            "mv",
            str(original.relative_to(tmp_path)),
            str(original.with_name("codex_old.py").relative_to(tmp_path)),
        ],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(commit, cwd=tmp_path, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path).decode().strip()
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"base": {"sha": base}}}))
    output = tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", head)
    ci_changed_paths.main()
    assert "codex=true\n" in output.read_text()


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=CI Test", "-c", "user.email=ci@example.invalid"]
    command = ["git", *identity, "-c", "commit.gpgsign=false", *args]
    return subprocess.check_output(command, cwd=repo, text=True).strip()


def _commit_file(repo: Path, relpath: str, text: str) -> str:
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    _git(repo, "add", relpath)
    _git(repo, "commit", "--quiet", "-m", relpath)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def stale_base_pr(tmp_path: Path) -> dict[str, str]:
    """GitHub's shape for #1794: a docs PR whose base.sha is behind the base its merge
    commit was built on, while main gained a Python change in between."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet", "-b", "main")
    stale = _commit_file(repo, "README.md", "start\n")
    _git(repo, "checkout", "--quiet", "-b", "docs-pr")
    pr_head = _commit_file(repo, "docs/setup/guide.md", "guide\n")
    _git(repo, "checkout", "--quiet", "main")
    main = _commit_file(repo, "src/cli_agent_orchestrator/providers/codex.py", "x = 1\n")
    _git(repo, "merge", "--quiet", "--no-ff", "-m", "merge", pr_head)
    merge = _git(repo, "rev-parse", "HEAD")
    return {"repo": str(repo), "stale": stale, "pr_head": pr_head, "main": main, "merge": merge}


def _run_main(monkeypatch: pytest.MonkeyPatch, case: dict[str, str], event: dict) -> str:
    repo = Path(case["repo"])
    event_path = repo.parent / "event.json"
    event_path.write_text(json.dumps(event))
    output = repo.parent / "output"
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", case["merge"])
    ci_changed_paths.main()
    return output.read_text()


def test_a_pr_behind_main_is_judged_by_its_own_change(
    stale_base_pr: dict[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    event = {
        "pull_request": {
            "base": {"sha": stale_base_pr["stale"]},
            "head": {"sha": stale_base_pr["pr_head"]},
        }
    }
    output = _run_main(monkeypatch, stale_base_pr, event)
    log = capsys.readouterr().out
    assert f"diff {stale_base_pr['main']}..{stale_base_pr['merge']}" in log
    assert "(base: merge commit's first parent)" in log
    assert (
        ci_changed_paths.merge_base_side(stale_base_pr["stale"], stale_base_pr["merge"], event)
        == stale_base_pr["main"]
    )
    assert "python=false\n" in output
    assert "codex=false\n" in output


@pytest.mark.parametrize("head", [None, "0" * 40])
def test_without_a_matching_pr_head_the_payload_base_is_kept(
    stale_base_pr: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    head: str | None,
):
    """No head sha, or one that is not the merge's second parent: fall back to base.sha,
    which can only select more jobs, never fewer."""
    pull_request: dict = {"base": {"sha": stale_base_pr["stale"]}}
    if head:
        pull_request["head"] = {"sha": head}
    output = _run_main(monkeypatch, stale_base_pr, {"pull_request": pull_request})
    assert "(base: pull_request.base.sha)" in capsys.readouterr().out
    assert "python=true\n" in output
    assert "codex=true\n" in output


def test_a_checkout_of_the_pr_head_itself_never_uses_its_parent(
    stale_base_pr: dict[str, str], monkeypatch: pytest.MonkeyPatch
):
    """A non-merge GITHUB_SHA has one parent: its own previous commit must not be the base."""
    event = {"pull_request": {"head": {"sha": stale_base_pr["pr_head"]}}}
    monkeypatch.chdir(stale_base_pr["repo"])
    assert (
        ci_changed_paths.merge_base_side("payload-base", stale_base_pr["pr_head"], event)
        == "payload-base"
    )


def test_an_unreadable_head_keeps_the_payload_base(
    stale_base_pr: dict[str, str], monkeypatch: pytest.MonkeyPatch
):
    """git cannot read the head (not in the repo): keep base.sha, never guess."""
    event = {"pull_request": {"head": {"sha": stale_base_pr["pr_head"]}}}
    monkeypatch.chdir(stale_base_pr["repo"])
    missing = "f" * 40
    assert ci_changed_paths.merge_base_side("payload-base", missing, event) == "payload-base"


def test_a_missing_git_binary_keeps_the_payload_base(monkeypatch: pytest.MonkeyPatch):
    def no_git(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(ci_changed_paths.subprocess, "run", no_git)
    event = {"pull_request": {"head": {"sha": "head"}}}
    assert ci_changed_paths.merge_base_side("payload-base", "merge", event) == "payload-base"


_ALL_FILTER_PATTERNS = sorted({p for patterns in FILTERS.values() for p in patterns})
_LITERAL_FILTER_PAIRS = sorted(
    (name, pattern)
    for name, patterns in FILTERS.items()
    for pattern in patterns
    if not any(ch in pattern for ch in "*?[")
)
_PATH_STRATEGY = st.one_of(
    st.sampled_from(_ALL_FILTER_PATTERNS),
    st.from_regex(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+){0,4}", fullmatch=True),
)


@given(
    base_paths=st.lists(_PATH_STRATEGY, max_size=10),
    extra_paths=st.lists(_PATH_STRATEGY, max_size=10),
)
def test_adding_paths_never_turns_job_from_run_to_skip(
    base_paths: list[str], extra_paths: list[str]
):
    before = matching_filters(base_paths)
    after = matching_filters(base_paths + extra_paths)
    for name, selected in before.items():
        if selected:
            assert after[name], f"Adding {extra_paths!r} caused {name!r} to skip"


@given(
    pair=st.sampled_from(_LITERAL_FILTER_PAIRS),
    other_paths=st.lists(_PATH_STRATEGY, max_size=8),
    insert_at=st.integers(min_value=0, max_value=8),
)
def test_literal_filter_pattern_always_selects_its_job(
    pair: tuple[str, str], other_paths: list[str], insert_at: int
):
    name, literal_path = pair
    paths = list(other_paths)
    paths.insert(min(insert_at, len(paths)), literal_path)
    assert matching_filters(paths)[name]


@given(
    trigger=st.sampled_from([".github/workflows/ci.yml", "scripts/ci_changed_paths.py"]),
    other_paths=st.lists(_PATH_STRATEGY, max_size=8),
    insert_at=st.integers(min_value=0, max_value=8),
)
def test_ci_or_detector_change_selects_every_job(
    trigger: str, other_paths: list[str], insert_at: int
):
    paths = list(other_paths)
    paths.insert(min(insert_at, len(paths)), trigger)
    assert all(matching_filters(paths).values())


@pytest.mark.parametrize(
    "paths",
    [
        ["README.md"],
        ["docs/guide/setup.md", "docs/assets/flow.png"],
        ["docs/assets/flow.mmd", "docs/assets/demo.mp4", "docs/assets/demo.webm"],
        ["src/cli_agent_orchestrator/skills/cao-contributing/SKILL.md"],
        ["web/src/components/TerminalView.tsx", "web/package-lock.json"],
        ["tui/src/main.rs", "tui/Cargo.toml"],
        ["cao_mcp_apps/src/views/run.tsx"],
        ["changelog.d/1726.Changed.md"],
        [],
    ],
)
def test_python_filter_skips_changes_no_python_code_executes(paths: list[str]):
    assert matching_filters(paths)["python"] is False


@pytest.mark.parametrize(
    "paths",
    [
        ["src/cli_agent_orchestrator/providers/codex.py"],
        ["test/providers/fixtures/codex_idle.txt"],
        ["src/cli_agent_orchestrator/schemas/agent_profile.schema.json"],
        ["pyproject.toml"],
        ["uv.lock"],
        ["Makefile"],
        [".github/workflows/ci.yml"],
        [".github/pr-review/review.py"],
        ["scripts/ci_changed_paths.py"],
        # A path nobody listed selects the job: a forgotten entry must cost CI
        # time, never skip the 3.11 leg.
        ["a-new-top-level-dir/config.yaml"],
        ["docs/guide/setup.md", "src/cli_agent_orchestrator/constants.py"],
        # The workflow examples are Python, even under docs/.
        ["docs/examples/loop_example.py"],
        # Unit tests ast.parse and exec the Python blocks in these.
        ["skills/cao-workflow/SKILL.md"],
        ["src/cli_agent_orchestrator/skills/cao-workflow/SKILL.md"],
        ["docs/workflows.md"],
        ["examples/basics/skills/fixture/sample_note.md"],
    ],
)
def test_python_filter_selects_any_other_change(paths: list[str]):
    assert matching_filters(paths)["python"] is True


def test_the_empty_name_after_the_last_nul_is_not_a_changed_path():
    # `git diff -z` output ends with NUL, so main() passes a trailing "".
    assert matching_filters(["docs/guide/setup.md", ""])["python"] is False
    assert matching_filters([""]) == matching_filters([])


def test_a_docs_only_pull_request_emits_python_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"base": {"sha": "base"}}}))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", "head")
    monkeypatch.setattr(
        ci_changed_paths.subprocess,
        "check_output",
        lambda command, **kwargs: b"docs/guide/setup.md\0README.md\0",
    )
    ci_changed_paths.main()
    assert "python=false\n" in output.read_text()
    assert f"unit_matrix={json.dumps(ci_changed_paths.unit_matrix(False))}\n" in output.read_text()


def test_the_unit_matrix_splits_3_12_over_three_runners():
    legs = ci_changed_paths.unit_matrix(True)["include"]
    assert legs == [
        {"python-version": "3.11", "part": "1/1", "label": "3.11"},
        {"python-version": "3.12", "part": "1/3", "label": "3.12, part 1 of 3"},
        {"python-version": "3.12", "part": "2/3", "label": "3.12, part 2 of 3"},
        {"python-version": "3.12", "part": "3/3", "label": "3.12, part 3 of 3"},
    ]
    assert ci_changed_paths.unit_matrix(False) == {"include": legs[1:]}


def test_one_part_undoes_the_split_and_restores_the_check_name(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(ci_changed_paths.UNIT_TEST_PARTS, "3.12", 1)
    assert ci_changed_paths.unit_matrix(False) == {
        "include": [{"python-version": "3.12", "part": "1/1", "label": "3.12"}]
    }


_REPO = Path(__file__).resolve().parents[1]
# A builtin exec/compile or ast.parse call; `re.compile(` has a dot before it.
_PARSES_PYTHON = re.compile(r"(?<![\w.])(?:ast\.parse|exec|compile)\(")
_MARKDOWN_PATH = re.compile(r"[\w./-]*[\w-]\.md\b")


def _markdown_whose_python_is_parsed() -> dict[str, str]:
    """Each tracked Markdown file with a Python block that a test or example file names
    while it also parses or runs Python source, mapped to that file."""
    tracked = set(subprocess.check_output(["git", "ls-files"], cwd=_REPO, text=True).splitlines())
    found: dict[str, str] = {}
    for source in sorted(tracked):
        if not source.endswith(".py") or not source.startswith(("test/", "examples/")):
            continue
        text = (_REPO / source).read_text(encoding="utf-8", errors="replace")
        if not _PARSES_PYTHON.search(text):
            continue
        folder = Path(source).parent
        for mention in set(_MARKDOWN_PATH.findall(text)):
            # A repo-relative path, or one relative to the file or a folder above it.
            for candidate in [
                Path(mention),
                folder / mention,
                *(up / mention for up in folder.parents),
            ]:
                path = candidate.as_posix()
                if path in tracked:
                    if re.search(r"```py(thon)?\b", (_REPO / path).read_text(encoding="utf-8")):
                        found[path] = source
                    break
    return found


def test_every_markdown_file_whose_python_the_unit_suite_parses_keeps_the_3_11_leg():
    from test.test_authoring_sequence_is_documented import REPO, SKILL_COPIES

    parsed = _markdown_whose_python_is_parsed()
    # This test builds its paths from parts, so the census can't read them.
    parsed.update(
        {
            str(path.relative_to(REPO)): "test/test_authoring_sequence_is_documented.py"
            for path in SKILL_COPIES
        }
    )
    # The census must keep finding the files that motivated it.
    assert {
        "skills/cao-workflow/SKILL.md",
        "docs/workflows.md",
        "examples/basics/skills/fixture/sample_note.md",
    } <= set(parsed)
    missing = {path: by for path, by in parsed.items() if not matching_filters([path])["python"]}
    assert (
        not missing
    ), f"add these to EXCLUDE_EXCEPTIONS['python'] (path: file that parses it): {missing}"


def test_exclude_exceptions_only_name_exclude_filters():
    assert set(EXCLUDE_EXCEPTIONS) <= set(EXCLUDE_FILTERS)


def test_exclude_patterns_do_not_use_double_star_slash():
    for patterns in [*EXCLUDE_FILTERS.values(), *EXCLUDE_EXCEPTIONS.values()]:
        assert all("**/" not in pattern for pattern in patterns)
