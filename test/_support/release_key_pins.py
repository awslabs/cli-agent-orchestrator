"""Reviewed copies of the workflow jobs that name ``RELEASE_DEPLOY_KEY``.

The key can push to ``main`` past review. So the job that holds it runs only git and the
scripts of the reviewed commit, on a runner of its own, and checks the bundle that a job
without the key hands it (docs/RELEASING.md, "How a push with the key is made"). Any other
key in that job can change what it runs: ``env`` (``BASH_ENV`` runs code before each bash
step), ``container``, ``services``, ``runs-on``. So the whole job is compared with a copy
here, not selected keys: any key added to it fails, whatever its name or value. ``WORKFLOW_PINS`` does the
same for everything outside ``jobs:`` in the file.

The copies hold what ``load_workflow`` returns: every scalar is a string, and comments
are gone. Two guards in test_release_key_proof.py read the text instead, for what that
drops: a plain number, boolean or null that GitHub reads as another value, such as
``3.10``, ``True`` or ``~``, and, in every workflow file, a CR with no LF after it.

The copies do not cover:

- the scripts the steps run. ``scripts/with_deploy_key.sh``, ``scripts/release_commit.py`` and
  ``scripts/verify_release_bundle.py`` have tests of their own;
- the code behind a pinned action;
- the jobs without the key in release.yml and repin-agent-plugin.yml. They decide whether the
  key job runs, and make the bundle it checks. What a bad one can still get pushed is in
  docs/RELEASING.md, "What the bundle check does not cover".

To change one of these jobs, change the workflow and its copy in the same PR, and
review the copy as a change to what the key can do. Other guards in
test_release_key_proof.py hold even when a copy is updated: to use a new version of an
action in a key job, change ``KEY_JOB_ACTIONS`` here too.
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


#: The only actions a job with the key may use, at these commits.
KEY_JOB_ACTIONS = {
    "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
    "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
}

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

#: The whole of each job that names the key, and of the other job in release-key-proof.yml. None sets ``defaults`` or ``shell``, so every
#: ``run`` step keeps ``bash -e``, and none lets a step fail or skips one.
JOB_PINS: Dict[Tuple[str, str], Dict[str, Any]] = {
    ("release.yml", "push-release"): {
        "needs": ["preflight", "prepare-release"],
        "if": "github.repository == 'awslabs/cli-agent-orchestrator'",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "10",
        "environment": "release-deploy",
        "permissions": {"contents": "read"},
        "steps": [
            {
                "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                "with": {
                    "ref": "${{ github.sha }}",
                    "fetch-depth": "0",
                    "persist-credentials": "false",
                },
            },
            {
                "uses": "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
                "with": {
                    "name": "release-bundle",
                    "path": "${{ runner.temp }}/release-bundle",
                },
            },
            {
                "name": "Check the release bundle",
                "id": "verify",
                "env": {
                    "BASE_SHA": "${{ needs.prepare-release.outputs.base_sha }}",
                    "VERSION": "${{ needs.prepare-release.outputs.version }}",
                    "BUMP": "${{ needs.preflight.outputs.bump }}",
                },
                "run": (
                    "python3 scripts/verify_release_bundle.py release "
                    '--bundle "$RUNNER_TEMP/release-bundle/release.bundle" '
                    '--base "$BASE_SHA" --version "$VERSION" --bump "$BUMP"'
                ),
            },
            {
                "name": "Push the release commit and its tag atomically",
                "env": {
                    "DEPLOY_KEY": "${{ secrets.RELEASE_DEPLOY_KEY }}",
                    "REMOTE": "git@github.com:${{ github.repository }}.git",
                    "COMMIT": "${{ steps.verify.outputs.commit }}",
                    "VERSION": "${{ needs.prepare-release.outputs.version }}",
                },
                "run": (
                    "bash scripts/with_deploy_key.sh python3 scripts/release_commit.py push "
                    '--version "$VERSION" --commit "$COMMIT" --base "$GITHUB_SHA" '
                    '--remote "$REMOTE"'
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
    # Gets no key either: it makes the bundle that the proof checks.
    ("release-key-proof.yml", "build-bundle"): {
        "name": "Build a bundle to check",
        "if": "github.repository == 'awslabs/cli-agent-orchestrator'",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "5",
        "outputs": {
            "base_sha": "${{ github.sha }}",
            "version": "${{ steps.commit.outputs.version }}",
        },
        "steps": [
            {
                "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                "with": {
                    "fetch-depth": "1",
                    "persist-credentials": "false",
                },
            },
            {
                "name": "Commit and bundle a release that never happens",
                "id": "commit",
                "run": (
                    "version=$(PYTHONPATH=scripts python3 -c 'import bump_version as b; "
                    'print(b.bump("patch", b.get_version()))\')\n'
                    'sed -i "s/^version = .*/version = \\"$version\\"/" pyproject.toml\n'
                    'python3 scripts/release_commit.py commit --version "$version"\n'
                    'git bundle create "$RUNNER_TEMP/release.bundle" "$GITHUB_SHA..HEAD" '
                    '"refs/tags/v$version"\n'
                    'echo "version=$version" >> "$GITHUB_OUTPUT"\n'
                ),
            },
            {
                "uses": "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
                "with": {
                    "name": "release-bundle",
                    "path": "${{ runner.temp }}/release.bundle",
                    "if-no-files-found": "error",
                    "retention-days": "1",
                },
            },
        ],
    },
    # Checkout keeps no credentials and the remote is an SSH URL, so the dry run cannot pass
    # without the key.
    ("release-key-proof.yml", "proof"): {
        "name": "Push with the release key (dry run)",
        "if": "github.repository == 'awslabs/cli-agent-orchestrator'",
        "needs": ["source", "build-bundle"],
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "10",
        "environment": "release-deploy",
        "steps": [
            {
                "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                "with": {
                    "ref": "${{ github.sha }}",
                    "fetch-depth": "0",
                    "persist-credentials": "false",
                },
            },
            {
                "uses": "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
                "with": {
                    "name": "release-bundle",
                    "path": "${{ runner.temp }}/release-bundle",
                },
            },
            {
                "name": "Check the bundle",
                "id": "verify",
                "env": {
                    "BASE_SHA": "${{ needs.build-bundle.outputs.base_sha }}",
                    "VERSION": "${{ needs.build-bundle.outputs.version }}",
                    "BUMP": "patch",
                },
                "run": (
                    "python3 scripts/verify_release_bundle.py release "
                    '--bundle "$RUNNER_TEMP/release-bundle/release.bundle" '
                    '--base "$BASE_SHA" --version "$VERSION" --bump "$BUMP"'
                ),
            },
            {
                "name": "The key can write (dry run, nothing is pushed)",
                "env": {
                    "DEPLOY_KEY": "${{ secrets.RELEASE_DEPLOY_KEY }}",
                    "REMOTE": "git@github.com:${{ github.repository }}.git",
                    "COMMIT": "${{ steps.verify.outputs.commit }}",
                },
                "run": (
                    'bash scripts/with_deploy_key.sh git push --dry-run "$REMOTE" '
                    '"${COMMIT:?}:refs/heads/release-key-proof-dry-run"'
                ),
            },
        ],
    },
    ("repin-agent-plugin.yml", "push-repin"): {
        "name": "Push the repin commit",
        "needs": "regenerate-agent-plugin",
        "if": "needs.regenerate-agent-plugin.outputs.committed == 'true'",
        "concurrency": {"group": "repin-agent-plugin", "cancel-in-progress": "false"},
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "10",
        "environment": "release-deploy",
        "permissions": {"contents": "read"},
        "steps": [
            {
                "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                "with": {
                    "ref": "${{ github.sha }}",
                    "fetch-depth": "0",
                    "persist-credentials": "false",
                },
            },
            {
                "uses": "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
                "with": {"name": "repin-bundle", "path": "${{ runner.temp }}/repin-bundle"},
            },
            {
                "name": "Check the repin bundle",
                "id": "verify",
                "env": {"BASE_SHA": "${{ needs.regenerate-agent-plugin.outputs.base_sha }}"},
                "run": (
                    "python3 scripts/verify_release_bundle.py repin "
                    '--bundle "$RUNNER_TEMP/repin-bundle/repin.bundle" --base "$BASE_SHA"'
                ),
            },
            {
                "name": "Push the repin commit",
                "env": {
                    "DEPLOY_KEY": "${{ secrets.RELEASE_DEPLOY_KEY }}",
                    "REMOTE": "git@github.com:${{ github.repository }}.git",
                    "COMMIT": "${{ steps.verify.outputs.commit }}",
                },
                "run": (
                    "bash scripts/with_deploy_key.sh git push --atomic "
                    '--force-with-lease="refs/heads/main:${GITHUB_SHA:?}" "$REMOTE" '
                    '"${COMMIT:?}:refs/heads/main"'
                ),
            },
        ],
    },
}
