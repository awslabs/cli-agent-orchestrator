"""Decide which path-filtered CI jobs must run for the current event."""

import fnmatch
import json
import os
import subprocess
from pathlib import Path

FILTERS = {
    "antigravity": (
        "src/cli_agent_orchestrator/providers/antigravity_cli.py",
        "test/providers/test_antigravity_cli_*.py",
        "test/providers/fixtures/agy_*.txt",
        "pyproject.toml",
    ),
    "claude": (
        "src/cli_agent_orchestrator/providers/claude_code.py",
        "test/providers/test_claude_code_*.py",
        "test/providers/test_busy_pattern_settled_output_guard.py",
        "pyproject.toml",
    ),
    "codex": (
        "src/cli_agent_orchestrator/providers/codex.py",
        "test/providers/test_codex_*.py",
        "test/providers/fixtures/codex_*.txt",
        "pyproject.toml",
    ),
    "kiro": (
        "src/cli_agent_orchestrator/providers/kiro_cli.py",
        "test/providers/test_kiro_cli_*.py",
        "test/providers/fixtures/kiro_cli_*.txt",
        "pyproject.toml",
    ),
    "transport": (
        "examples/showcases/robotics/cross-zone-transport/**",
        "src/cli_agent_orchestrator/schemas/agent_profile.schema.json",
        "src/cli_agent_orchestrator/models/provider.py",
        "src/cli_agent_orchestrator/utils/enforcement.py",
    ),
    "factory": (
        "examples/showcases/robotics/hierarchical-factory/**",
        "src/cli_agent_orchestrator/schemas/agent_profile.schema.json",
        "src/cli_agent_orchestrator/models/provider.py",
        "src/cli_agent_orchestrator/utils/enforcement.py",
    ),
    "docs": (
        "docusaurus/**",
        "patches/**",
        "vendor/**",
        "scripts/test-braces-security.cjs",
        "examples/showcases/robotics/cross-zone-transport/images/**",
        "examples/showcases/robotics/hierarchical-factory/images/**",
        ".github/workflows/gh-pages.yml",
    ),
    "hermes_shelf": (
        "apps/cao-shelf/hermes/desktop/**",
        "apps/cao-shelf/hermes/tests/page/**",
        "apps/cao-shelf/hermes/ui/**",
        # the shared UI modules: hermes/ui/vite.config.ts aliases shelf-core-ui to this tree
        "apps/cao-shelf/shelf-core/ui/**",
        # hermes/ui/vite.config.ts imports the shipped-set recorder; tsc reads its interface
        "scripts/shipped-packages.mjs",
        "scripts/shipped-packages.d.mts",
        # the drift check in the job runs the Kiro Crew hasher with this page's stamp file
        "apps/cao-shelf/kiro-crew/ui/scripts/inputs_hash.py",
        # the recorded Claude Code forms page.test.mjs renders (Copilot 5097499334)
        "test/providers/fixtures/claude_code_2351_ask_user_question.txt",
        "test/providers/fixtures/claude_code_2358_ask_*.txt",
    ),
    # The cao-shelf-apps job runs the apps and the Kiro Crew example's rig. It also reads the
    # cao-ops-mcp tools, including the ones plugins register (the manifest's disabledTools check),
    # the Python dependencies and the mypy settings.
    "cao_shelf": (
        "apps/cao-shelf/**",
        "examples/ui/apps/cao-shelf/**",
        "src/cli_agent_orchestrator/ops_mcp_server/**",
        "src/cli_agent_orchestrator/plugins/**",
        # shelf-core's tests check its patterns against CAO's own: the files they read or import
        "src/cli_agent_orchestrator/constants.py",
        "src/cli_agent_orchestrator/models/provider.py",
        "src/cli_agent_orchestrator/providers/kiro_identity.py",
        "src/cli_agent_orchestrator/services/terminal_service.py",
        # the start failure reasons CAO declares (shelf-core's start_error_reasons tests)
        "src/cli_agent_orchestrator/utils/start_failure.py",
        "test/providers/fixtures/claude_code_2351_ask_user_question.txt",
        # the AskUserQuestion forms recorded on 2.1.358 (shelf-core and the Hermes page tests)
        "test/providers/fixtures/claude_code_2358_ask_*.txt",
        "test/providers/fixtures/claude_code_896_herdr_two_question_page1.txt",
        # the 2.1.330 review and named-session pages (shelf-core's prompt form tests)
        "test/providers/fixtures/claude_code_896_herdr_review_page*.txt",
        "test/providers/fixtures/claude_code_896_herdr_named_session_two_question_preview_page*.txt",
        "pyproject.toml",
        "uv.lock",
        "mypy.ini",
        # the page's vite.config.ts imports the shipped-set recorder; tsc reads its interface
        "scripts/shipped-packages.mjs",
        "scripts/shipped-packages.d.mts",
        # the job runs the dependency gate's check of the page's real build record
        "scripts/dependency_security.py",
        ".github/dependency-security/policy.json",
        "test/test_dependency_security_review.py",
        "test/test_dependency_security_shipped.py",
    ),
    # The remote-ec2-cdk job runs the remote EC2 sample's CDK tests under the must_run gate.
    "remote_ec2_cdk": (
        "examples/deploy/ec2/**",
        "test/_must_run.py",
    ),
}

for name in FILTERS:
    FILTERS[name] += (".github/workflows/ci.yml", "scripts/ci_changed_paths.py")

# Exclude-based filters: True unless EVERY changed path matches one of the
# patterns. A path nobody listed (a new directory, a new file type) therefore
# selects the job, so a forgotten entry costs CI time and never skips work.
EXCLUDE_FILTERS = {
    # `python`: a change that can make the unit suite differ between Python
    # versions. The unit suite reads these files but does not parse or run them
    # as Python, so PRs changing only these run Unit Tests on 3.12 alone (#1726).
    # They must still run it once: many unit tests read docs, skills and
    # workflows. Python files under docs/ (docs/examples/*.py) are not excluded.
    "python": (
        "*.md",
        "*.png",
        "*.gif",
        "*.jpg",
        "*.svg",
        "*.mmd",
        "*.mp4",
        "*.webm",
        "web/*",
        "tui/*",
        "cao_mcp_apps/*",
        "changelog.d/*",
    ),
}

# Paths an exclude pattern above matches but that still select the filter.
# The unit suite ast.parses or execs the ```python blocks in these Markdown files
# (test/services/test_script_lint.py, test/test_authoring_sequence_is_documented.py,
# examples/basics/skills/fixture/apply_checklist.py), with the running
# interpreter's grammar, so 3.12-only syntax in them fails only on 3.11.
# test_ci_changed_paths.py finds such files and fails if one is missing here.
EXCLUDE_EXCEPTIONS = {
    "python": (
        "skills/cao-workflow/*",
        "src/cli_agent_orchestrator/skills/cao-workflow/*",
        "docs/workflows.md",
        "examples/basics/skills/fixture/*",
    ),
}

# How many runners share the unit suite of each Python version (#1726). 1 = no split.
UNIT_TEST_PARTS = {"3.11": 1, "3.12": 3}


def unit_matrix(python_changed: bool) -> dict[str, list[dict[str, str]]]:
    """The Unit Tests legs: 3.12 always, 3.11 only when the `python` filter selects it."""
    legs = []
    for version, parts in UNIT_TEST_PARTS.items():
        if version != "3.12" and not python_changed:
            continue
        for part in range(1, parts + 1):
            label = f"{version}, part {part} of {parts}" if parts > 1 else version
            legs.append({"python-version": version, "part": f"{part}/{parts}", "label": label})
    return {"include": legs}


def changed_revisions(event_name: str, event: dict) -> tuple[str, str]:
    if event_name == "pull_request":
        return event["pull_request"]["base"]["sha"], os.environ["GITHUB_SHA"]
    raise ValueError(f"unsupported event: {event_name}")


def merge_base_side(base: str, head: str, event: dict) -> str:
    """The base side of GitHub's PR merge commit, or `base` if `head` is not that commit.

    `pull_request.base.sha` is the base branch as of the PR's last update. GitHub
    builds the merge commit on the base branch as it is now, so when main has
    moved, diffing from `base.sha` also counts everything main gained since,
    and a docs PR that is a day behind main runs every job (#1726). The merge
    commit's first parent is the base it was actually built on. Trust it only
    when the second parent is the PR head, so a plain checkout of the PR head
    never makes its own previous commit the base.
    """
    pr_head = event.get("pull_request", {}).get("head", {}).get("sha")
    if not pr_head:
        return base
    try:
        parents = subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", head],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split()
    except (subprocess.CalledProcessError, OSError):
        return base
    # rev-list prints the commit, then its parents: a merge has exactly two.
    if len(parents) == 3 and parents[2] == pr_head:
        return parents[1]
    return base


def matching_filters(paths: list[str]) -> dict[str, bool]:
    # `git diff -z` ends with a NUL, so the split leaves an empty name. It must
    # not count as a changed path: no exclude pattern matches "", so it would
    # select every exclude-based filter on every PR.
    paths = [path for path in paths if path]
    results = {
        name: any(fnmatch.fnmatchcase(path, pattern) for path in paths for pattern in patterns)
        for name, patterns in FILTERS.items()
    }
    for name, patterns in EXCLUDE_FILTERS.items():
        exceptions = EXCLUDE_EXCEPTIONS.get(name, ())
        results[name] = any(
            any(fnmatch.fnmatchcase(path, pattern) for pattern in exceptions)
            or not any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)
            for path in paths
        )
    return results


def main() -> None:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    event_name = os.environ["GITHUB_EVENT_NAME"]
    if event_name in ("push", "merge_group"):
        print(f"{event_name}: run every filtered job")
        results = dict.fromkeys([*FILTERS, *EXCLUDE_FILTERS], True)
    else:
        base, head = changed_revisions(event_name, event)
        if not base or not head or base == "0" * 40:
            raise ValueError("no valid change range; refusing to skip jobs")
        payload_base = base
        base = merge_base_side(base, head, event)
        source = "pull_request.base.sha" if base == payload_base else "merge commit's first parent"
        print(f"diff {base}..{head} (base: {source})")
        changes = (
            subprocess.check_output(
                ["git", "diff", "--name-only", "--no-renames", "-z", base, head]
            )
            .decode()
            .split("\0")
        )
        results = matching_filters(changes)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for name, matched in results.items():
            output.write(f"{name}={str(matched).lower()}\n")
            print(f"{name}: {'run' if matched else 'skip'}")
        output.write(f"unit_matrix={json.dumps(unit_matrix(results['python']))}\n")


if __name__ == "__main__":
    main()
