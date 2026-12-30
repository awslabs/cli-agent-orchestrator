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
from test._support.workflow_secrets import (
    WorkflowError,
    load_workflow,
    secret_names,
    split_expressions,
    strings,
    wholesale_secret_reads,
)
from typing import Any, Dict, Set, Tuple

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
PROOF_PATH = WORKFLOWS / "release-key-proof.yml"
PROOF_TEXT = PROOF_PATH.read_text(encoding="utf-8")
PROOF: Dict[str, Any] = load_workflow(PROOF_TEXT, PROOF_PATH.name)
# GitHub matches secret names without regard to case, so every search for the
# key does too: `secrets.release_deploy_key` reads the same secret.
KEY_NAME = re.compile(r"release_deploy_key", re.IGNORECASE)
# `git push`, and also `git -C <dir> push` and other spellings with options
# between the two words.
GIT_PUSH = re.compile(r"\bgit\b.*\bpush\b")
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
            "secrets.KEY_TOKEN: value\n",
            {"key_token"},
            id="mapping-key",
        ),
        pytest.param(
            "value: ${{ secrets . SPACED }}\n",
            {"spaced"},
            id="spaces-around-dot",
        ),
        pytest.param(
            "value: \"${{ secrets [ 'SPACED_BRACKET' ] }}\"\n",
            {"spaced_bracket"},
            id="spaces-around-brackets",
        ),
    ],
)
def test_secret_names_scan_evaluated_yaml(text, expected):
    assert secret_names(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("env:\n  ALL: ${{ toJSON(secrets) }}\n", id="to-json"),
        pytest.param('env:\n  ALL: "${{ toJSON(\\x73ecrets) }}"\n', id="to-json-yaml-escape"),
        pytest.param("run: |\n  # ${{ toJSON(secrets) }}\n", id="to-json-shell-comment"),
        pytest.param("env:\n  ONE: ${{ secrets[matrix.name] }}\n", id="computed-index"),
        pytest.param('env:\n  ONE: "${{ \\x73ecrets[matrix.name] }}"\n', id="index-yaml-escape"),
        pytest.param("env:\n  ALL: ${{ join(secrets.*) }}\n", id="object-filter"),
        pytest.param("env:\n  ALL: ${{ format('{0}', secrets) }}\n", id="whole-argument"),
        pytest.param("run: |\n  # ${{ join(secrets.*) }}\n", id="object-filter-shell-comment"),
        pytest.param(
            "jobs:\n  call:\n    uses: ./.github/workflows/x.yml\n    secrets: inherit\n",
            id="inherit",
        ),
        pytest.param(
            'jobs:\n  call:\n    uses: ./.github/workflows/x.yml\n    secrets: "\\x69nherit"\n',
            id="inherit-yaml-escape",
        ),
        pytest.param(
            "jobs:\n  a:\n    if: contains(secrets, 'x')\n",
            id="whole-argument-bare-job-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps:\n      - if: contains(secrets, 'x')\n",
            id="whole-argument-bare-step-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    if: contains(secrets.*, 'x')\n",
            id="object-filter-bare-job-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps:\n      - if: contains(secrets.*, 'x')\n",
            id="object-filter-bare-step-if",
        ),
        pytest.param("env:\n  ALL: ${{ toJSON( secrets ) }}\n", id="to-json-spaced"),
        pytest.param("env:\n  ALL: ${{ join(secrets  .  *) }}\n", id="object-filter-spaced"),
        pytest.param(
            "env:\n  ONE: ${{ secrets   [ format('{0}', matrix.name) ] }}\n",
            id="computed-index-spaced",
        ),
        pytest.param(
            "env:\n  ALL: ${{ format('}}') && join(secrets.*, ',') }}\n",
            id="object-filter-after-quoted-braces",
        ),
        pytest.param(
            "env:\n  A: &all \"${{ format('}}') && join(secrets.*, ',') }}\"\n"
            "jobs:\n  a:\n    env:\n      B: *all\n",
            id="object-filter-after-quoted-braces-alias",
        ),
        pytest.param(
            "env:\n  ALL: ${{ format('it''s }}') && join(secrets.*, ',') }}\n",
            id="object-filter-after-escaped-quote-and-braces",
        ),
        pytest.param(
            "env:\n  ALL: ${{ github.ref }} ${{ format('}}') && join(secrets.*, ',') }}\n",
            id="object-filter-in-second-expression",
        ),
        pytest.param("env:\n  ONE: ${{ secrets.TOKEN\n", id="unterminated-expression"),
        pytest.param("env:\n  ONE: ${{ format('x) }}\n", id="unterminated-string"),
        pytest.param("env:\n  ONE: ${{ format('it''s) }}\n", id="unterminated-escaped-quote"),
        pytest.param(
            "jobs:\n  a:\n    if: github.ref == 'x\n",
            id="unterminated-string-bare-job-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps:\n      - if: github.ref == 'it''s\n",
            id="unterminated-escaped-quote-bare-step-if",
        ),
        pytest.param(
            "env:\n  ONE: ${{ secrets[format('A{0}','B')] }}\n", id="computed-index-literals"
        ),
        pytest.param(
            "jobs:\n  a:\n    if: secrets[format('A{0}','B')] != ''\n",
            id="computed-index-literals-bare-job-if",
        ),
        pytest.param(
            "env:\n  ALL: ${{ format('it''s {0}', secrets) }}\n",
            id="whole-argument-after-escaped-quote",
        ),
        pytest.param(
            "jobs:\n  yes:\n    steps:\n      - run: echo '${{ toJSON(secrets) }}'\n"
            "  on:\n    steps:\n      - run: echo hi\n",
            id="to-json-in-a-job-named-yes-beside-on",
        ),
        pytest.param(
            "env:\n  yes: ${{ toJSON(secrets) }}\n  on: x\n",
            id="to-json-in-a-variable-named-yes-beside-on",
        ),
        pytest.param(
            "jobs:\n  call:\n    uses: a/b/.github/workflows/x.yml@v1\n"
            "    secrets: ${{ 'inherit' }}\n",
            id="inherit-in-an-expression",
        ),
        pytest.param(
            "jobs:\n  call:\n    uses: a/b/.github/workflows/x.yml@v1\n"
            "    secrets: ${{ inputs.mode }}\n",
            id="job-secrets-from-an-expression",
        ),
        pytest.param(
            "env:\n  ALL: ${{ inputs.secrets && toJSON(secrets) }}\n",
            id="to-json-after-a-property-named-secrets",
        ),
    ],
)
def test_wholesale_secret_reads_are_found(text):
    assert wholesale_secret_reads(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("name: clean\n# never use secrets: inherit here\n", id="inherit-comment"),
        pytest.param("name: clean\n# never use ${{ toJSON(secrets) }}\n", id="to-json-comment"),
        pytest.param("name: clean\n# not ${{ secrets[matrix.name] }}\n", id="index-comment"),
        pytest.param("name: clean\n# not ${{ join(secrets.*) }}\n", id="object-filter-comment"),
        pytest.param("run: |\n  echo 'secrets: inherit'\n", id="inherit-in-a-string"),
        pytest.param(
            "jobs:\n  call:\n    uses: ./.github/workflows/x.yml\n"
            "    secrets:\n      TOKEN: ${{ secrets.TOKEN }}\n",
            id="secrets-passed-by-name",
        ),
        pytest.param("env:\n  ONE: ${{ secrets['TOKEN'] }}\n", id="quoted-index"),
        pytest.param(
            "jobs:\n  a:\n    if: secrets.TOKEN != ''\n",
            id="named-read-bare-job-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps:\n      - if: secrets['TOKEN'] != ''\n",
            id="named-read-bare-step-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    if: secrets . TOKEN != ''\n",
            id="spaced-dot-bare-job-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps:\n      - if: secrets . TOKEN != ''\n",
            id="spaced-dot-bare-step-if",
        ),
        pytest.param(
            "env:\n  ONE: ${{ secrets . TOKEN }}\n",
            id="spaced-dot-expression",
        ),
        pytest.param(
            "jobs:\n  a:\n    if: secrets   [ 'TOKEN' ] != ''\n",
            id="spaced-bracket-bare-job-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps:\n      - if: secrets   [ 'TOKEN' ] != ''\n",
            id="spaced-bracket-bare-step-if",
        ),
        pytest.param(
            "env:\n  ONE: ${{ secrets   [ 'TOKEN' ] }}\n",
            id="spaced-bracket-expression",
        ),
        pytest.param("env:\n  ONE: ${{ secrets.SECRETS }}\n", id="secret-named-secrets-dot"),
        pytest.param("env:\n  ONE: ${{ secrets['SECRETS'] }}\n", id="secret-named-secrets-bracket"),
        pytest.param("env:\n  ONE: ${{ 'secrets' }}\n", id="literal-word"),
        pytest.param("env:\n  ONE: ${{ format('no secrets here') }}\n", id="literal-sentence"),
        pytest.param("env:\n  ONE: ${{ 'secrets.NAME' }}\n", id="literal-named-shape"),
        pytest.param("env:\n  ONE: ${{ 'toJSON(secrets)' }}\n", id="literal-to-json"),
        pytest.param("env:\n  ONE: ${{ 'secrets[0]' }}\n", id="literal-index"),
        pytest.param("env:\n  ONE: ${{ 'it''s secrets }}' }}\n", id="literal-escaped-quote"),
        pytest.param(
            "jobs:\n  a:\n    if: github.ref != 'no secrets here'\n",
            id="literal-sentence-bare-job-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps:\n      - if: github.ref != 'it''s secrets'\n",
            id="literal-escaped-quote-bare-step-if",
        ),
        pytest.param("env:\n  ONE: ${{ github.event.inputs.secrets }}\n", id="property"),
        pytest.param(
            "env:\n  ONE: ${{ github.event.inputs . secrets }}\n", id="property-spaced-dot"
        ),
        pytest.param("env:\n  ONE: ${{ toJSON(inputs.secrets.*) }}\n", id="property-filter"),
        pytest.param(
            "jobs:\n  a:\n    if: github.event.inputs.scan-secrets == 'true'\n",
            id="longer-name-bare-job-if",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps:\n      - if: inputs.secrets-scan == 'true'\n",
            id="longer-name-bare-step-if",
        ),
    ],
)
def test_wholesale_secret_reads_ignore_comments_literals_and_named_reads(text):
    assert wholesale_secret_reads(text) == []


@pytest.mark.parametrize("check", [load_workflow, secret_names, wholesale_secret_reads])
@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param(
            "jobs:\n  call:\n    ${{ 'secrets' }}: inherit\n",
            "expression in the mapping key",
            id="expression-as-the-secrets-key",
        ),
        pytest.param(
            "${{ 'jobs' }}:\n  call:\n    secrets: inherit\n",
            "expression in the mapping key",
            id="expression-as-the-jobs-key",
        ),
        pytest.param(
            '"${{ secrets.KEY_TOKEN }}": value\n',
            "expression in the mapping key",
            id="expression-as-a-top-level-key",
        ),
        pytest.param(
            "env:\n  A: ${{ toJSON(secrets) }}\n  A: x\n",
            "duplicate mapping key 'A'",
            id="duplicate",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps:\n      - env: {A: '${{ toJSON(secrets) }}', \"\\x41\": x}\n",
            "duplicate mapping key 'A'",
            id="duplicate-nested-and-escaped",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps: !!omap\n      - run: echo '${{ toJSON(secrets) }}'\n",
            "explicit tag",
            id="omap",
        ),
        pytest.param(
            "jobs:\n  a:\n    steps: !!pairs\n      - run: echo '${{ toJSON(secrets) }}'\n",
            "explicit tag",
            id="pairs",
        ),
        pytest.param('env: !!set\n  "${{ toJSON(secrets) }}":\n', "explicit tag", id="set"),
        pytest.param(
            "env: !!str\n  =: x\n  ALL: ${{ toJSON(secrets) }}\n", "explicit tag", id="str-mapping"
        ),
        pytest.param("env:\n  A: !!str x\n", "explicit tag", id="str-scalar"),
        pytest.param("env:\n  A: !mine x\n", "explicit tag", id="custom-tag"),
        pytest.param("env:\n  A: ! x\n", "explicit tag", id="non-specific-tag"),
        pytest.param("%YAML 1.1\n---\nname: x\n", "YAML directive", id="directive"),
        pytest.param("name: x\n---\nname: y\n", "single document", id="two-documents"),
        pytest.param("env:\n  A: x\u2028# ${{ toJSON(secrets) }}\n", r"U\+2028", id="u2028"),
        pytest.param("env:\n  A: x\u2029# ${{ toJSON(secrets) }}\n", r"U\+2029", id="u2029"),
        pytest.param("env:\n  A: x\x85# ${{ toJSON(secrets) }}\n", r"U\+0085", id="u0085"),
        pytest.param("? [a]\n: x\n", "not a scalar", id="sequence-key"),
        pytest.param("", "top level is not a mapping", id="empty"),
        pytest.param("jobs:\n  a:\n", "not a mapping of mappings", id="null-job"),
    ],
)
def test_unusual_yaml_is_refused_with_the_file_and_the_reason(check, text, reason):
    with pytest.raises(WorkflowError, match=reason) as refused:
        check(text, "some-file.yml")
    assert str(refused.value).startswith("some-file.yml: ")


def _job() -> Dict[str, Any]:
    return PROOF["jobs"]["proof"]


def _source() -> Dict[str, Any]:
    return PROOF["jobs"]["source"]


def _key_expressions(node: Any) -> list:
    """Every ``${{ }}`` expression under ``node`` that names the key, stripped."""
    found = []
    for value in strings(node):
        closed, unterminated = split_expressions(value)
        found.extend(closed + unterminated)
    return [expr.strip() for expr in found if KEY_NAME.search(expr)]


def _key_readers(document: Dict[str, Any]) -> Set[str]:
    """Jobs that name the key at all.

    The bare name in any case, so `secrets['RELEASE_DEPLOY_KEY']` and
    `secrets.release_deploy_key` count too.
    """
    jobs = document.get("jobs") or {}
    return {name for name, job in jobs.items() if KEY_NAME.search(yaml.safe_dump(job))}


def _proof_with_extra_step(env: str) -> str:
    """The proof workflow with one more step, holding ``env``, before its last step."""
    before, last = PROOF_TEXT.rsplit("      - name:", 1)
    return f"{before}      - name: Extra\n{env}        run: env\n      - name:{last}"


def test_two_yaml_1_1_booleans_are_two_jobs_to_the_reader_walk():
    text = (
        "jobs:\n"
        "  yes:\n    steps:\n      - run: echo '${{ secrets.RELEASE_DEPLOY_KEY }}'\n"
        "  on:\n    steps:\n      - run: echo hi\n"
    )
    assert _key_readers(load_workflow(text)) == {"yes"}


def test_two_yaml_1_1_booleans_are_two_variables_to_the_key_expressions():
    read = "format('{0}', secrets.RELEASE_DEPLOY_KEY)"
    text = _proof_with_extra_step(
        f"        env:\n          yes: ${{{{ {read} }}}}\n          on: x\n"
    )
    assert read in _key_expressions(load_workflow(text)["jobs"]["proof"])


def test_a_key_read_in_a_tagged_set_is_refused():
    text = _proof_with_extra_step(
        "        env: !!set\n          \"${{ format('{0}', secrets.RELEASE_DEPLOY_KEY) }}\":\n"
    )
    with pytest.raises(WorkflowError, match="explicit tag"):
        load_workflow(text)


def test_key_expressions_see_past_a_quoted_brace_pair():
    step = {"env": {"KEY": "${{ format('}}') && secrets.RELEASE_DEPLOY_KEY }}"}}
    assert _key_expressions(step) == ["format('}}') && secrets.RELEASE_DEPLOY_KEY"]


def _run_lines() -> list:
    lines = []
    for step in _job()["steps"]:
        lines.extend(str(step.get("run", "")).splitlines())
    return [line.strip() for line in lines if line.strip()]


class TestTheProofCannotDoHarm:
    def test_it_starts_only_by_hand(self):
        assert set(PROOF["on"]) == {"workflow_dispatch"}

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
        assert _job()["timeout-minutes"] == "10"
        assert _source()["timeout-minutes"] == "5"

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
        release = load_workflow(
            (WORKFLOWS / "release.yml").read_text(encoding="utf-8"), "release.yml"
        )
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
        inputs = PROOF["on"]["workflow_dispatch"]["inputs"]
        assert set(inputs) == {"require_environment_source"}
        assert inputs["require_environment_source"]["type"] == "boolean"
        assert inputs["require_environment_source"]["default"] == "false"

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
            document = load_workflow(path.read_text(encoding="utf-8"), path.name)
            found |= {(path.name, name) for name in _key_readers(document)}
        assert found == self.READERS

    def test_the_key_is_named_only_inside_jobs(self):
        """Not in workflow-level ``env:`` or anywhere else the per-job walk skips."""
        for path in self._files():
            document = load_workflow(path.read_text(encoding="utf-8"), path.name)
            outside_jobs = {key: value for key, value in document.items() if key != "jobs"}
            assert not KEY_NAME.search(yaml.safe_dump(outside_jobs)), path.name

    def test_no_workflow_reads_secrets_wholesale(self):
        """These reach the key without naming it, so the walk above would miss them."""
        for path in self._files():
            text = path.read_text(encoding="utf-8")
            assert wholesale_secret_reads(text, path.name) == [], path.name

    def test_no_composite_action_reads_it(self):
        actions = REPO_ROOT / ".github" / "actions"
        for path in sorted(actions.rglob("*.y*ml")):
            assert not KEY_NAME.search(path.read_text(encoding="utf-8")), path
