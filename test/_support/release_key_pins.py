"""Reviewed copies of the workflow jobs that name ``RELEASE_DEPLOY_KEY``.

The key can push to ``main`` past review. Checkout leaves it on the runner, so every
later step of the job can use it, and so can anything that changes what those steps
run: ``env`` (``BASH_ENV`` runs code before each bash step), ``container``,
``services``, ``runs-on``. So the whole job is compared with a copy here, not selected
keys: any key added to it fails, whatever its name or value. ``WORKFLOW_PINS`` does the
same for everything outside ``jobs:`` in the file.

The copies hold what ``load_workflow`` returns: every scalar is a string, and comments
are gone. Two guards in test_release_key_proof.py read the text instead, for what that
drops: a plain number, boolean or null that GitHub reads as another value, such as
``3.10``, ``True`` or ``~``, and, in every workflow file, a CR with no LF after it.

The copies do not cover:

- the scripts the steps run, the packages they install, or the code behind a pinned action;
- the other jobs in the same files, ``preflight`` in release.yml and ``published`` in
  repin-agent-plugin.yml, which decide whether the key job runs and with what inputs;
- any cache a pinned job restores, which another job or workflow may have written;
- anything else a pinned job takes from another job, such as its outputs.

To change one of these jobs, change the workflow and its copy in the same PR, and
review the copy as a change to what the key can do.
"""

from pprint import pformat
from typing import Any, Dict, Optional, Tuple


class _Absent:
    """Stands for a missing key or step. An object, because YAML can hold any string."""

    def __repr__(self) -> str:
        return "<absent>"


_ABSENT = _Absent()


def _show(value: Any) -> str:
    return pformat(value, sort_dicts=False)


def _step_label(step: Any) -> str:
    if step is _ABSENT:
        return repr(_ABSENT)
    if not isinstance(step, dict):
        return "not a mapping"
    return str(step.get("name") or step.get("uses") or "no name")


def _first_key(expected: Dict[str, Any], actual: Dict[str, Any]) -> Optional[Tuple[str, Any, Any]]:
    """The first key that differs and its two values, or ``None`` if the mappings are equal."""
    for key in [*expected, *(key for key in actual if key not in expected)]:
        want, got = expected.get(key, _ABSENT), actual.get(key, _ABSENT)
        if want != got:
            return key, want, got
    return None


def first_difference(expected: Dict[str, Any], actual: Dict[str, Any]) -> str:
    """Describe the first top-level key that differs, or ``""`` if the mappings are equal.

    Only that key's two values are shown. For ``steps`` it is the first step that
    differs, with its index and both step names. If the two names are the same, they do
    not say what changed, so the first key that differs inside the step is named too, and
    only that key's two values are shown. Otherwise both whole steps are shown.
    """
    difference = _first_key(expected, actual)
    if difference is None:
        return ""
    key, want, got = difference
    place = f"key {key!r}"
    if key == "steps" and isinstance(want, list) and isinstance(got, list):
        index = next(
            (i for i, (a, b) in enumerate(zip(want, got)) if a != b), min(len(want), len(got))
        )
        want = want[index] if index < len(want) else _ABSENT
        got = got[index] if index < len(got) else _ABSENT
        labels = _step_label(want), _step_label(got)
        place = f"step {index} (expected {labels[0]!r}, actual {labels[1]!r})"
        if labels[0] == labels[1] and isinstance(want, dict) and isinstance(got, dict):
            inside = _first_key(want, got)
            if inside is not None:
                key, want, got = inside
                place += f", key {key!r}"
    return f"first difference: {place}\nExpected:\n{_show(want)}\nActual:\n{_show(got)}"


def assert_matches_pin(where: str, pin: Dict[str, Any], actual: Dict[str, Any]) -> None:
    """Fail unless ``actual`` equals its reviewed copy, naming the first difference only."""
    # The verdict is the comparison itself; first_difference only explains a failure.
    assert pin == actual, (
        f"{where} is not its reviewed copy in test/_support/release_key_pins.py; {first_difference(pin, actual)}\n"
        "If the change is meant, review it as a change to what can use RELEASE_DEPLOY_KEY, "
        "and update the copy."
    )


#: Everything outside ``jobs`` in each workflow file that holds one of the jobs below:
#: when and where it runs, and what its jobs inherit. ``defaults`` is absent in all
#: three, and ``env`` is absent in release-key-proof.yml.
WORKFLOW_PINS: Dict[str, Dict[str, Any]] = {
    "release.yml": {
        "name": "Release",
        "on": {
            "workflow_dispatch": {
                "inputs": {
                    "bump": {
                        "description": "Version bump type",
                        "required": "true",
                        "type": "choice",
                        "options": ["patch", "minor", "major"],
                    }
                }
            },
            "schedule": [{"cron": "17 9 * * 1"}],
        },
        "permissions": {"contents": "read"},
        "env": {"UV_LOCKED": "1"},
        "concurrency": {"group": "release", "cancel-in-progress": "false"},
    },
    "release-key-proof.yml": {
        "name": "Release key proof",
        "on": {
            "workflow_dispatch": {
                "inputs": {
                    "require_environment_source": {
                        "description": "Fail if the release key is also visible outside the release-deploy environment",
                        "type": "boolean",
                        "default": "false",
                    }
                }
            }
        },
        "permissions": {"contents": "read"},
    },
    "repin-agent-plugin.yml": {
        "name": "Repin agent-plugin packages",
        "on": {
            "workflow_run": {"workflows": ["Publish to PyPI"], "types": ["completed"]},
            "workflow_dispatch": "",
        },
        "permissions": {"contents": "read"},
        "env": {"UV_LOCKED": "1"},
    },
}

#: The whole of each job that names the key. None sets ``defaults`` or ``shell``, so every
#: ``run`` step keeps ``bash -e``, and none lets a step be skipped or fail.
JOB_PINS: Dict[Tuple[str, str], Dict[str, Any]] = {
    ("release.yml", "release"): {
        "needs": "preflight",
        "if": (
            "github.repository == 'awslabs/cli-agent-orchestrator' && "
            "needs.preflight.outputs.should_release == 'true'"
        ),
        "runs-on": "ubuntu-latest",
        "environment": "release-deploy",
        "permissions": {"contents": "write"},
        "steps": [
            {
                "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                "with": {"fetch-depth": "0", "ssh-key": "${{ secrets.RELEASE_DEPLOY_KEY }}"},
            },
            {
                "name": "Set up Python",
                "uses": "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
                "with": {"python-version": "3.12"},
            },
            {
                "name": "Set up uv",
                "uses": "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951",
            },
            {
                "name": "Bump version and promote the changelog",
                "id": "bump",
                "env": {"BUMP": "${{ needs.preflight.outputs.bump }}"},
                "run": (
                    'python scripts/bump_version.py "$BUMP"\n'
                    "VERSION=$(grep '^version = ' pyproject.toml | head -1 | cut -d'\"' -f2)\n"
                    'echo "version=$VERSION" >> "$GITHUB_OUTPUT"\n'
                ),
            },
            {
                "name": "Refuse a version the publish workflow would refuse",
                "env": {"VERSION": "${{ steps.bump.outputs.version }}"},
                "run": (
                    'python scripts/assert_release_version.py --tag "v$VERSION" --index '
                    "https://test.pypi.org --index https://pypi.org"
                ),
            },
            {
                "name": "Refuse a release whose CAO Dojo trace is missing or stale",
                "run": "make check-agui-trace-release AGUI_PY=python",
            },
            {
                "name": "Commit, tag and push atomically",
                "env": {"VERSION": "${{ steps.bump.outputs.version }}"},
                "run": 'python scripts/release_commit.py --version "$VERSION"',
            },
            {
                "name": "Create GitHub Release",
                "uses": "softprops/action-gh-release@b8fc24e13ab96efed5a0dd7ec0e96411a26065e3",
                "with": {
                    "tag_name": "v${{ steps.bump.outputs.version }}",
                    "generate_release_notes": "true",
                },
            },
            {
                "name": "Say how this release reaches PyPI",
                "env": {"VERSION": "${{ steps.bump.outputs.version }}"},
                "run": (
                    "{\n"
                    '  echo "## v$VERSION is tagged and has a GitHub Release"\n'
                    "  echo\n"
                    '  echo "To publish it: Actions -> Publish to PyPI -> Run workflow, use '
                    'workflow from"\n'
                    '  echo "tag \\`v$VERSION\\`, environment \\`release\\` (TestPyPI, smoke test, '
                    'then the"\n'
                    '  echo "maintainer-approved PyPI upload). Another maintainer approves the '
                    'PyPI step."\n'
                    "  echo\n"
                    '  echo "Until it is on PyPI, the next scheduled release refuses."\n'
                    '} >> "$GITHUB_STEP_SUMMARY"\n'
                ),
            },
        ],
    },
    # Gets no key: it runs outside the environment and learns only whether a secret of that
    # name is visible there, which is what lets a run say where the proof's key came from.
    ("release-key-proof.yml", "source"): {
        "name": "Is the key visible outside the environment",
        "if": "github.repository == 'awslabs/cli-agent-orchestrator'",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "5",
        "permissions": {},
        "steps": [
            {
                "name": "Look for the key outside the environment",
                "env": {
                    "KEY_OUTSIDE": "${{ secrets.RELEASE_DEPLOY_KEY != '' }}",
                    "REQUIRE_ENVIRONMENT_SOURCE": "${{ inputs.require_environment_source }}",
                },
                "run": (
                    'if [ "$KEY_OUTSIDE" != "true" ]; then\n'
                    '  echo "No RELEASE_DEPLOY_KEY is visible outside the release-deploy '
                    'environment." >> "$GITHUB_STEP_SUMMARY"\n'
                    '  echo "A green proof job below means the environment itself holds a working '
                    'key." >> "$GITHUB_STEP_SUMMARY"\n'
                    "  exit 0\n"
                    "fi\n"
                    'message="RELEASE_DEPLOY_KEY is also visible outside the release-deploy '
                    "environment (a repository or organization secret). A green proof job shows "
                    'that a key works, not that the environment holds it."\n'
                    'echo "$message" >> "$GITHUB_STEP_SUMMARY"\n'
                    'if [ "$REQUIRE_ENVIRONMENT_SOURCE" = "true" ]; then\n'
                    '  echo "::error::$message"\n'
                    "  exit 1\n"
                    "fi\n"
                    'echo "::warning::$message"\n'
                ),
            }
        ],
    },
    # The order matters. An empty key makes checkout fall back to the workflow token over
    # HTTPS, so the first step refuses that, and the remote is checked to be SSH before
    # anything that would otherwise pass without the key.
    ("release-key-proof.yml", "proof"): {
        "name": "Check out with the release key",
        "if": "github.repository == 'awslabs/cli-agent-orchestrator'",
        "needs": "source",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "10",
        "environment": "release-deploy",
        "steps": [
            {
                "name": "The environment provides the key",
                "env": {"KEY_PRESENT": "${{ secrets.RELEASE_DEPLOY_KEY != '' }}"},
                "run": (
                    'if [ "$KEY_PRESENT" != "true" ]; then\n'
                    '  echo "::error::RELEASE_DEPLOY_KEY is empty in the release-deploy '
                    'environment"\n'
                    "  exit 1\n"
                    "fi\n"
                ),
            },
            {
                "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                "with": {"ssh-key": "${{ secrets.RELEASE_DEPLOY_KEY }}"},
            },
            {
                "name": "The checkout used SSH",
                "run": (
                    'url="$(git remote get-url origin)"\n'
                    'case "$url" in\n'
                    '  git@github.com:*) echo "origin is $url" ;;\n'
                    '  *) echo "::error::origin is $url, not an SSH remote; the key was not used"; '
                    "exit 1 ;;\n"
                    "esac\n"
                ),
            },
            {
                "name": "The key can read the repository",
                "run": "git ls-remote --exit-code origin refs/heads/main",
            },
            {
                "name": "The key can write (dry run, nothing is pushed)",
                "run": "git push --dry-run origin HEAD:refs/heads/release-key-proof-dry-run",
            },
        ],
    },
    ("repin-agent-plugin.yml", "regenerate-agent-plugin"): {
        "name": "Regenerate the committed agent-plugin packages",
        "needs": "published",
        "if": "needs.published.outputs.published == 'true'",
        "concurrency": {"group": "repin-agent-plugin", "cancel-in-progress": "false"},
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "30",
        "environment": "release-deploy",
        "permissions": {"contents": "write"},
        "steps": [
            {
                "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                "with": {
                    "ref": "main",
                    "fetch-depth": "0",
                    "ssh-key": "${{ secrets.RELEASE_DEPLOY_KEY }}",
                },
            },
            {"uses": "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951"},
            {"name": "Install the project", "run": "uv sync --locked --all-extras --dev"},
            {
                "name": "Regenerate with both gates required",
                "run": (
                    "set -euo pipefail\n"
                    "for attempt in 1 2 3 4 5; do\n"
                    "  if uv run python scripts/build_agent_plugin.py --require-bounded-client; "
                    "then\n"
                    '    echo "regenerated on attempt ${attempt}"\n'
                    "    exit 0\n"
                    "  fi\n"
                    '  echo "attempt ${attempt} failed; PyPI may not have indexed the release yet"\n'
                    "  sleep 30\n"
                    "done\n"
                    'echo "::error::Could not regenerate the agent-plugin packages after 5 '
                    'attempts."\n'
                    "exit 1\n"
                ),
            },
            {
                "name": "Commit the regenerated packages if they changed",
                "run": (
                    "set -euo pipefail\n"
                    "if git diff --quiet -- agent-plugin/ .claude-plugin/ .agents/plugins/; then\n"
                    '  echo "agent-plugin/ and the marketplace catalogs already match the '
                    'published release; nothing to commit"\n'
                    "  exit 0\n"
                    "fi\n"
                    'version="$(uv run python -c \'import sys; sys.path.insert(0, "scripts"); '
                    "import build_agent_plugin as b; print(b.package_version())')\"\n"
                    'git config user.name "github-actions[bot]"\n'
                    'git config user.email "41898282+github-actions[bot]@users.noreply.github.com"\n'
                    "git add agent-plugin/ .claude-plugin/ .agents/plugins/\n"
                    'git commit -m "chore(agent-plugin): repin packages to v${version}"\n'
                    "git push origin HEAD:main\n"
                ),
            },
            {
                "name": "Assert the committed packages now pin the current version exactly",
                "run": "uv run python scripts/build_agent_plugin.py --check --require-current-pin",
            },
        ],
    },
}
