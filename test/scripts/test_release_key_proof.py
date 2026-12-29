"""The release-key proof workflow can only prove; it cannot release or push.

``release-key-proof.yml`` is the one workflow besides the release chain that
reads ``RELEASE_DEPLOY_KEY``, a key that can push to ``main`` past branch
protection. These tests pin the properties that keep it harmless: it starts
only by hand, it declares the ``release-deploy`` environment (so the key is
given only on a ref that environment allows), it holds no write permission,
and its only push is a dry run.

The ``Is the key visible outside the environment`` (``source``) job runs outside
the environment and learns only whether a secret of that name is visible there.
It is what lets a run say where the key came from, which the ``proof`` job cannot
tell.

These tests also pin WHO reads the key, across every workflow file, so a new reader
has to be added here on purpose.
"""

from __future__ import annotations

import re
from pathlib import Path
from test._support.workflow_secrets import secret_names
from typing import Any, Dict, Set, Tuple

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
PROOF_PATH = WORKFLOWS / "release-key-proof.yml"
PROOF_TEXT = PROOF_PATH.read_text(encoding="utf-8")
PROOF: Dict[Any, Any] = yaml.safe_load(PROOF_TEXT)
# GitHub matches secret names without regard to case, so every search for the
# key does too: `secrets.release_deploy_key` reads the same secret.
KEY_NAME = re.compile(r"release_deploy_key", re.IGNORECASE)
# `git push`, and also `git -C <dir> push` and other spellings with options
# between the two words.
GIT_PUSH = re.compile(r"\bgit\b.*\bpush\b")
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
# The two ways the key may be read, as whole expressions. Anything else that
# names it inside ``${{ }}``, in any spacing or case, is a new use.
KEY_VALUE = "secrets.RELEASE_DEPLOY_KEY"
KEY_IS_SET = "secrets.RELEASE_DEPLOY_KEY != ''"
THE_PUSH = "git push --dry-run origin HEAD:refs/heads/release-key-proof-dry-run"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "name: clean\n# see ${{ secrets.COMMENT_ONLY }}\n",
            set(),
            id="yaml-comment",
        ),
        pytest.param(
            "run: |\n  # ${{ secrets.SHELL_COMMENT }}\n",
            {"shell_comment"},
            id="shell-comment",
        ),
        pytest.param(
            "value: ${{ SECRETS.CODECOV_TOKEN }}\n",
            {"codecov_token"},
            id="uppercase-dot",
        ),
        pytest.param(
            "value: \"${{ Secrets['X'] }}\"\n",
            {"x"},
            id="titlecase-bracket",
        ),
        pytest.param(
            "if: ${{ secrets.IF_TOKEN != '' }}\n",
            {"if_token"},
            id="if-value",
        ),
        pytest.param(
            "env:\n  TOKEN: ${{ secrets.ENV_TOKEN }}\n",
            {"env_token"},
            id="env-value",
        ),
        pytest.param(
            '"${{ secrets.KEY_TOKEN }}": value\n',
            {"key_token"},
            id="mapping-key",
        ),
        pytest.param(
            "value: ${{ secrets . SPACED }}\n",
            {"spaced"},
            id="spaces-around-dot",
        ),
        pytest.param(
            "value: \"${{ secrets[ 'SPACED_BRACKET' ] }}\"\n",
            {"spaced_bracket"},
            id="spaces-inside-brackets",
        ),
    ],
)
def test_secret_names_scan_evaluated_yaml(text, expected):
    assert secret_names(text) == expected


def _job() -> Dict[str, Any]:
    return PROOF["jobs"]["proof"]


def _source() -> Dict[str, Any]:
    return PROOF["jobs"]["source"]


def _key_expressions(node: Any) -> list:
    """Every ``${{ }}`` expression under ``node`` that names the key, stripped."""
    found = EXPRESSION.findall(yaml.safe_dump(node, width=10_000))
    return [expr.strip() for expr in found if KEY_NAME.search(expr)]


def _run_lines() -> list:
    lines = []
    for step in _job()["steps"]:
        lines.extend(str(step.get("run", "")).splitlines())
    return [line.strip() for line in lines if line.strip()]


class TestTheProofCannotDoHarm:
    def test_it_starts_only_by_hand(self):
        # PyYAML folds the key `on:` to True.
        assert set(PROOF[True]) == {"workflow_dispatch"}

    def test_the_job_declares_the_release_deploy_environment(self):
        assert _job()["environment"] == "release-deploy"

    def test_the_jobs_are_the_proof_and_the_source_check(self):
        assert set(PROOF["jobs"]) == {"source", "proof"}

    def test_it_holds_no_write_permission(self):
        assert PROOF["permissions"] == {"contents": "read"}
        assert "permissions" not in _job()
        assert _source()["permissions"] == {}

    def test_it_runs_only_in_this_repository(self):
        for job in PROOF["jobs"].values():
            assert job["if"] == "github.repository == 'awslabs/cli-agent-orchestrator'"

    def test_each_job_has_a_timeout(self):
        """A stalled git call over SSH would otherwise hold a runner for 360 minutes."""
        assert _job()["timeout-minutes"] == 10
        assert _source()["timeout-minutes"] == 5

    def test_every_push_is_a_dry_run(self):
        pushes = [line for line in _run_lines() if GIT_PUSH.search(line)]
        assert pushes, "the write check is gone"
        for line in pushes:
            assert "--dry-run" in line, line

    def test_the_dry_run_does_not_target_a_real_branch(self):
        (push,) = [line for line in _run_lines() if GIT_PUSH.search(line)]
        assert push.endswith("HEAD:refs/heads/release-key-proof-dry-run")

    def test_the_push_step_runs_the_one_dry_run_and_nothing_else(self):
        """Line-by-line checks pass a second command on the same line; this does not."""
        runs = [str(step.get("run", "")).strip() for step in _job()["steps"]]
        assert [run for run in runs if "push" in run] == [THE_PUSH]
        assert not any("push" in str(step.get("run", "")) for step in _source()["steps"])

    def test_it_reads_no_other_secret(self):
        assert secret_names(PROOF_TEXT) == {"release_deploy_key"}

    def test_the_only_action_is_the_checkout_the_release_uses(self):
        used = {step["uses"] for step in _job()["steps"] if "uses" in step}
        release = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
        release_checkouts = {
            step["uses"]
            for step in release["jobs"]["release"]["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout@")
        }
        assert used == release_checkouts


class TestTheProofCannotPassWithoutTheKey:
    """An empty secret makes actions/checkout fall back to the token over HTTPS."""

    def test_an_empty_key_fails_before_the_checkout(self):
        steps = _job()["steps"]
        guard = next(i for i, step in enumerate(steps) if "KEY_PRESENT" in str(step.get("env")))
        checkout = next(i for i, step in enumerate(steps) if "uses" in step)
        assert guard < checkout
        assert steps[guard]["env"] == {"KEY_PRESENT": "${{ secrets.RELEASE_DEPLOY_KEY != '' }}"}
        run = steps[guard]["run"]
        assert 'if [ "$KEY_PRESENT" != "true" ]; then' in run
        assert "exit 1" in run

    def test_the_key_value_is_passed_only_to_the_checkout(self):
        """Every expression that names the key, in any spacing or case, is accounted for."""
        for step in _job()["steps"]:
            expressions = _key_expressions(step)
            if "uses" in step:
                assert step["uses"].startswith("actions/checkout@")
                assert step["with"] == {"ssh-key": "${{ secrets.RELEASE_DEPLOY_KEY }}"}
                assert expressions == [KEY_VALUE]
            elif expressions:
                assert expressions == [KEY_IS_SET], step.get("name")
                assert step["env"] == {"KEY_PRESENT": "${{ secrets.RELEASE_DEPLOY_KEY != '' }}"}
        assert _key_expressions({k: v for k, v in _job().items() if k != "steps"}) == []

    def test_no_step_can_be_skipped_or_allowed_to_fail(self):
        """Otherwise the write check could be turned off and a read-only key would pass."""
        for job in PROOF["jobs"].values():
            assert "continue-on-error" not in job
            assert "strategy" not in job
            for step in job["steps"]:
                assert "if" not in step, step.get("name")
                assert "continue-on-error" not in step, step.get("name")

    def test_every_run_step_keeps_the_default_shell(self):
        """With no ``shell:``, a step runs ``bash -e {0}``.

        A custom shell such as ``bash {0}`` drops ``-e``, and a failed command in
        the middle of a step would then no longer fail it. No step needs one.
        """
        assert "defaults" not in PROOF
        for job in PROOF["jobs"].values():
            assert "defaults" not in job
            for step in job["steps"]:
                assert "shell" not in step, step.get("name")

    def test_the_key_is_not_in_the_job_environment(self):
        """A job-level ``env:`` would hand the key to every step, not only the checkout."""
        assert not KEY_NAME.search(yaml.safe_dump(_job().get("env", {})))
        for step in _job()["steps"]:
            if "uses" not in step:
                assert "${{ secrets." not in yaml.safe_dump(step.get("env", {})).replace(
                    "${{ secrets.RELEASE_DEPLOY_KEY != '' }}", ""
                )

    def test_the_remote_must_be_ssh_before_the_key_is_trusted(self):
        text = "\n".join(_run_lines())
        assert "git remote get-url origin" in text
        assert "git@github.com:*)" in text
        ssh_check = text.index("git remote get-url origin")
        assert ssh_check < text.index("git ls-remote") < text.index("git push --dry-run")


class TestTheRunSaysWhereTheKeyCameFrom:
    """In an environment, a missing secret falls back to the repository's.

    So a green ``proof`` job alone does not show the environment holds the key.
    ``source`` runs with no environment and reports whether one is visible there.
    """

    def test_the_source_job_runs_outside_any_environment(self):
        assert "environment" not in _source()

    def test_it_learns_only_whether_the_key_is_set(self):
        (step,) = _source()["steps"]
        assert "uses" not in step
        assert _key_expressions(_source()) == [KEY_IS_SET]
        assert step["env"] == {
            "KEY_OUTSIDE": "${{ secrets.RELEASE_DEPLOY_KEY != '' }}",
            "REQUIRE_ENVIRONMENT_SOURCE": "${{ inputs.require_environment_source }}",
        }

    def test_a_key_outside_the_environment_is_reported_and_can_fail_the_run(self):
        run = _source()["steps"][0]["run"]
        visible = run.index('if [ "$KEY_OUTSIDE" != "true" ]; then')
        strict = run.index('if [ "$REQUIRE_ENVIRONMENT_SOURCE" = "true" ]; then')
        assert visible < run.index("exit 0") < strict < run.index("exit 1")
        assert run.index("exit 1") < run.index("::warning::")
        assert run.count("$GITHUB_STEP_SUMMARY") >= 2

    def test_the_strict_run_is_opt_in(self):
        inputs = PROOF[True]["workflow_dispatch"]["inputs"]
        assert set(inputs) == {"require_environment_source"}
        assert inputs["require_environment_source"]["type"] == "boolean"
        assert inputs["require_environment_source"]["default"] is False

    def test_the_proof_waits_for_the_source_check(self):
        assert _job()["needs"] == "source"


class TestWhoReadsTheReleaseKey:
    """Every workflow file is walked, so a new reader cannot appear unnoticed."""

    READERS: Set[Tuple[str, str]] = {
        ("release.yml", "release"),
        ("repin-agent-plugin.yml", "regenerate-agent-plugin"),
        ("release-key-proof.yml", "proof"),
        # Reads only whether the secret is set, outside the environment.
        ("release-key-proof.yml", "source"),
    }

    @staticmethod
    def _files() -> list:
        files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
        assert files
        return files

    def test_the_readers_are_exactly_the_known_ones(self):
        found: Set[Tuple[str, str]] = set()
        for path in self._files():
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            for name, job in (document.get("jobs") or {}).items():
                # The bare name in any case, so `secrets['RELEASE_DEPLOY_KEY']`
                # and `secrets.release_deploy_key` count too.
                if KEY_NAME.search(yaml.safe_dump(job)):
                    found.add((path.name, name))
        assert found == self.READERS

    def test_the_key_is_named_only_inside_jobs(self):
        """Not in workflow-level ``env:`` or anywhere else the per-job walk skips."""
        for path in self._files():
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            outside_jobs = {key: value for key, value in document.items() if key != "jobs"}
            assert not KEY_NAME.search(yaml.safe_dump(outside_jobs)), path.name

    def test_no_workflow_reads_secrets_wholesale(self):
        """These reach the key without naming it, so the walk above would miss them."""
        for path in self._files():
            text = path.read_text(encoding="utf-8")
            assert not re.search(r"toJSON\(\s*secrets\s*\)", text, re.IGNORECASE), path.name
            assert not re.search(r"secrets\s*:\s*inherit", text, re.IGNORECASE), path.name
            for index in re.findall(r"secrets\s*\[([^\]]*)\]", text, re.IGNORECASE):
                assert re.fullmatch(r"\s*'[A-Za-z0-9_]+'\s*", index), (path.name, index)
            # Inside an expression, `secrets` must be followed by one name:
            # `secrets.NAME` or `secrets['NAME']`. That rules out the object
            # filter `secrets.*`, which yields every secret value, and
            # `secrets` passed whole to any function.
            for expression in EXPRESSION.findall(text):
                for match in re.finditer(
                    r"\bsecrets\b(.{0,3})", expression, re.DOTALL | re.IGNORECASE
                ):
                    assert re.match(r"\s*(\.\s*[A-Za-z_]|\[)", match.group(1)), (
                        path.name,
                        expression.strip(),
                    )

    def test_no_composite_action_reads_it(self):
        actions = REPO_ROOT / ".github" / "actions"
        for path in sorted(actions.rglob("*.y*ml")):
            assert not KEY_NAME.search(path.read_text(encoding="utf-8")), path
