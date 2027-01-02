"""What can use ``RELEASE_DEPLOY_KEY``, in every workflow file.

The key can push to ``main`` past branch protection. Three jobs get it: ``push-release``
in release.yml, ``push-repin`` in repin-agent-plugin.yml, and ``proof``
in release-key-proof.yml, which only proves that the key works and pushes nothing. A
fourth, ``source`` in release-key-proof.yml, learns only whether a secret of that name
is visible outside the ``release-deploy`` environment.

Each of the three runs nothing that another job produced or changed. It checks out the
event's commit, downloads a git bundle, checks it with ``scripts/verify_release_bundle.py``,
and pushes through ``scripts/with_deploy_key.sh``. Only that last step gets the key.

Each of the four, and everything outside ``jobs`` in their three files, must equal the
reviewed copy in ``test/_support/release_key_pins.py``. The other guards cover what a
copy cannot: jobs that have none, and rules about the key that still hold when a copy
is updated. Of the scripts that the jobs run, they read only with_deploy_key.sh, and only for
the check that the key is set and the line that removes the key file. test_with_deploy_key.py,
test_verify_release_bundle.py and test_release_handoff.py run them. Because ``python3
scripts/X.py`` puts scripts/ first on sys.path, the last guards here also check that
scripts/ tracks no bytecode, that no entry in it has a standard-library name, and that every
module the step scripts import from scripts/, at any depth, is code-owned.
"""

from __future__ import annotations

import ast
import importlib.machinery
import inspect
import re
import subprocess
import sys
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from test._support.release_key_pins import (
    JOB_PINS,
    KEY_JOB_ACTIONS,
    WORKFLOW_PINS,
    assert_matches_pin,
)
from test._support.workflow_secrets import (
    WorkflowError,
    load_workflow,
    plain_values_that_change,
    secret_names,
    split_expressions,
    strings,
    wholesale_secret_reads,
    wholesale_secret_reads_in,
)
from typing import Any, Callable, Dict, List, Set, Tuple

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
PROOF_FILE = "release-key-proof.yml"
PROOF_TEXT = (WORKFLOWS / PROOF_FILE).read_text(encoding="utf-8")
# GitHub matches secret names without regard to case, so every search for the
# key does too: `secrets.release_deploy_key` reads the same secret.
KEY_NAME = re.compile(r"release_deploy_key", re.IGNORECASE)
# The two ways the key may be read, as whole values. Anything else that names it
# inside ``${{ }}``, in any spacing or case, is a new use.
KEY_VALUE = "${{ secrets.RELEASE_DEPLOY_KEY }}"
KEY_IS_SET = "${{ secrets.RELEASE_DEPLOY_KEY != '' }}"
WITH_KEY = "bash scripts/with_deploy_key.sh "
THE_PUSH = (
    f'{WITH_KEY}git push --dry-run "$REMOTE" ' '"${COMMIT:?}:refs/heads/release-key-proof-dry-run"'
)
# Every command that may run with the key.
KEY_COMMANDS = {
    THE_PUSH,
    f"{WITH_KEY}python3 scripts/release_commit.py push "
    '--version "$VERSION" --commit "$COMMIT" --base "$GITHUB_SHA" --remote "$REMOTE"',
    f"{WITH_KEY}python3 scripts/push_repin.py "
    '--commit "$COMMIT" --base "$GITHUB_SHA" --remote "$REMOTE"',
}
CHECK = "python3 scripts/verify_release_bundle.py "
# Every other command that a job with the key may run.
CHECK_COMMANDS = {
    f'{CHECK}release --bundle "$RUNNER_TEMP/release-bundle/release.bundle" '
    '--base "$BASE_SHA" --version "$VERSION" --bump "$BUMP"',
    f'{CHECK}repin --bundle "$RUNNER_TEMP/repin-bundle/repin.bundle" --base "$BASE_SHA"',
}
# Every key that a job with the key may have, and that its steps may have. Left out, among
# others: `env` and `defaults` on the job, `shell` and `working-directory` on a step.
KEY_JOB_KEYS = {
    *("name", "needs", "if", "concurrency", "runs-on", "timeout-minutes"),
    *("environment", "permissions", "steps"),
}
KEY_STEP_KEYS = {"name", "id", "uses", "with", "env", "run"}
# So no other repository, server, folder or submodule.
KEY_CHECKOUT_INPUTS = {"ref", "fetch-depth", "persist-credentials"}
# Every variable that a workflow file may set for a job with the key: in a step, and for
# every job in the file. Bash, Python and git each run code that some other names point to.
KEY_STEP_ENV = {"BASE_SHA", "VERSION", "BUMP", "DEPLOY_KEY", "REMOTE", "COMMIT"}
KEY_FILE_ENV = {"UV_LOCKED"}
PREFLIGHT_BUMP = "${{ needs.preflight.outputs.bump }}"
CHECKED_COMMIT = "${{ steps.verify.outputs.commit }}"
EVENT_COMMIT = "${{ github.sha }}"
KEY_SCRIPT = REPO_ROOT / "scripts" / "with_deploy_key.sh"
THE_KEY_CHECK = """\
if [ -z "${DEPLOY_KEY:-}" ]; then
  echo "::error::DEPLOY_KEY is empty: the release-deploy environment gave no RELEASE_DEPLOY_KEY"
  exit 1
fi
"""
# All that with_deploy_key.sh runs up to the end of that check.
KEY_SCRIPT_START = f"""\
set -euo pipefail
if [ "$#" -eq 0 ]; then
  echo "usage: with_deploy_key.sh COMMAND [ARGUMENT...]" >&2
  exit 2
fi
{THE_KEY_CHECK}"""
# The one step of `source`, whole. It must report a key that is visible outside the
# environment, and fail for it in a strict run.
SOURCE_STEP = {
    "name": "Look for the key outside the environment",
    "env": {
        "KEY_OUTSIDE": KEY_IS_SET,
        "REQUIRE_ENVIRONMENT_SOURCE": "${{ inputs.require_environment_source }}",
    },
    "run": """\
if [ "$KEY_OUTSIDE" != "true" ]; then
  echo "No RELEASE_DEPLOY_KEY is visible outside the release-deploy environment." \
>> "$GITHUB_STEP_SUMMARY"
  echo "A green proof job below means the environment itself holds a working key." \
>> "$GITHUB_STEP_SUMMARY"
  exit 0
fi
message="RELEASE_DEPLOY_KEY is also visible outside the release-deploy environment \
(a repository or organization secret). A green proof job shows that a key works, \
not that the environment holds it."
echo "$message" >> "$GITHUB_STEP_SUMMARY"
if [ "$REQUIRE_ENVIRONMENT_SOURCE" = "true" ]; then
  echo "::error::$message"
  exit 1
fi
echo "::warning::$message"
""",
}
# Every key that `source` may have. Left out, among others: `container`, `env`, `environment`.
SOURCE_JOB_KEYS = {"name", "if", "runs-on", "timeout-minutes", "permissions", "steps"}
SSH_REMOTE = "git@github.com:${{ github.repository }}.git"
THIS_REPOSITORY = "github.repository == 'awslabs/cli-agent-orchestrator'"
KEY_TRAP = "trap 'rm -f -- \"$key_file\"' EXIT"
# Reads only whether the secret is set, outside the environment.
SOURCE = (PROOF_FILE, "source")
READERS: Set[Tuple[str, str]] = {
    ("release.yml", "push-release"),
    ("repin-agent-plugin.yml", "push-repin"),
    (PROOF_FILE, "proof"),
    SOURCE,
}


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


@pytest.mark.parametrize(
    "written",
    "3.10 1.0 1. .5 010 00 -0 +1 0x10 0o17 1e3 1E3 1e+20 1.5e-7 0.00001 .inf -.INF .nan "
    "1234567890123456 0.1234567890123456 "
    "True TRUE False FALSE ~ null Null NULL".split(),
)
def test_a_plain_value_that_github_reads_as_another_is_found(written):
    text = f"with:\n  a: x\n  b: {written}\n"
    assert plain_values_that_change(text) == [f"line 3: {written}"]
    assert plain_values_that_change(f"with: [x, {written}]\n") == [f"line 1: {written}"]
    assert plain_values_that_change(f"{written}: x\n") == [f"line 1: {written}"]
    assert plain_values_that_change(f"a: '{written}'\nb: \"{written}\"\nc: |\n  {written}\n") == []


@pytest.mark.parametrize(
    "value",
    "0 1 -1 5 10 30 3.12 0.5 -2.25 0.0001 123456789012345 3.10.1 v1.0 1_000 0x 1e "
    "true false yes nUll tRue ~x".split(),
)
def test_a_plain_value_that_prints_as_written_is_allowed(value):
    assert plain_values_that_change(f"a: {value}\n") == []


def _key_expressions(node: Any) -> list:
    """Every ``${{ }}`` expression under ``node`` that names the key, stripped."""
    found = []
    for value in strings(node):
        closed, unterminated = split_expressions(value)
        found.extend(closed + unterminated)
    return [expr.strip() for expr in found if KEY_NAME.search(expr)]


def _names_the_key(node: Any) -> bool:
    return any(KEY_NAME.search(value) for value in strings(node))


def _key_readers(document: Dict[str, Any]) -> Set[str]:
    """Jobs that name the key at all.

    The bare name in any case, so `secrets['RELEASE_DEPLOY_KEY']` and
    `secrets.release_deploy_key` count too.
    """
    jobs = document.get("jobs") or {}
    return {name for name, job in jobs.items() if _names_the_key(job)}


def _outside_jobs(document: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in document.items() if key != "jobs"}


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


# --------------------------------------------------------------------------------------
# The guards. Each takes everything it checks as an argument, so that the variants below
# can show, in memory, that it fails when it should. In this file, every function whose
# name starts with neither `_` nor `test_` is a guard, and must be in GUARDS.
# --------------------------------------------------------------------------------------


@dataclass
class Tree:
    """What the guards read: the workflows, the composite actions, the reviewed copies and
    the script that holds the key.

    ``texts`` holds the workflows as written, for what parsing drops. Only a variant that
    is about the text keeps it in step with ``workflows``.
    """

    texts: Dict[str, str]
    workflows: Dict[str, Dict[str, Any]]
    actions: Dict[str, str]
    job_pins: Dict[Tuple[str, str], Dict[str, Any]]
    workflow_pins: Dict[str, Dict[str, Any]]
    key_script: str

    def job(self, file: str, name: str) -> Dict[str, Any]:
        return self.workflows[file]["jobs"][name]

    def readers(self) -> Set[Tuple[str, str]]:
        return {
            (file, name)
            for file, document in self.workflows.items()
            for name in _key_readers(document)
        }

    def key_jobs(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Each job that may get the key itself, with a name for messages."""
        found = sorted(self.readers() - {SOURCE})
        return [(f"{file}: job {name!r}", self.job(file, name)) for file, name in found]

    def key_file_texts(self) -> Dict[str, str]:
        """The text of each file that holds a job with a reviewed copy, or needs one."""
        files = {file for file, _ in self.readers() | set(self.job_pins)}
        return {file: text for file, text in self.texts.items() if file in files}

    def accept_as_reviewed(self) -> None:
        """Update every reviewed copy to match the workflows, as a PR author could."""
        pinned = self.readers() | set(self.job_pins)
        self.job_pins = {key: deepcopy(self.job(*key)) for key in pinned}
        self.workflow_pins = {
            file: deepcopy(_outside_jobs(self.workflows[file])) for file, _ in self.readers()
        }


def _read_exactly(path: Path) -> str:
    """``read_text`` would turn a lone CR into LF, and hide it from the guards."""
    with path.open(encoding="utf-8", newline="") as file:
        return file.read()


def _tree_on_disk() -> Tree:
    files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    assert files
    actions = sorted((WORKFLOWS.parent / "actions").rglob("*.y*ml"))
    texts = {p.name: _read_exactly(p) for p in files}
    return Tree(
        texts=texts,
        workflows={name: load_workflow(text, name) for name, text in texts.items()},
        actions={str(p): p.read_text(encoding="utf-8") for p in actions},
        job_pins=JOB_PINS,
        workflow_pins=WORKFLOW_PINS,
        key_script=KEY_SCRIPT.read_text(encoding="utf-8"),
    )


def _reviewed_tree() -> Tree:
    """The reviewed copies alone, as workflows and as pins, for a test to change. The key
    script has no copy, so it comes from disk.

    The variants start here and not from disk, so that an unreviewed change on disk
    fails only the guards it breaks, and not every variant as well.

    The texts quote every string. By default PyYAML leaves some plain that YAML 1.2 reads
    as numbers, such as ``1e3``, and the guard on plain values would refuse them. No line
    is folded, so a variant can find a whole step name in one.
    """
    workflows = {file: {**deepcopy(outside), "jobs": {}} for file, outside in WORKFLOW_PINS.items()}
    for (file, name), job in JOB_PINS.items():
        workflows[file]["jobs"][name] = deepcopy(job)
    texts = {
        file: yaml.safe_dump(document, default_style='"', width=float("inf"))
        for file, document in workflows.items()
    }
    script = KEY_SCRIPT.read_text(encoding="utf-8")
    return Tree(texts, workflows, {}, deepcopy(JOB_PINS), deepcopy(WORKFLOW_PINS), script)


def every_job_that_names_the_key_is_its_reviewed_copy(tree: Tree) -> None:
    """The jobs come from the walk, so a new reader fails here until it has a copy."""
    for file, name in sorted(tree.readers() | set(tree.job_pins)):
        where = f"{file}: job {name!r}"
        pin = tree.job_pins.get((file, name))
        assert pin is not None, f"{where} names the key and has no reviewed copy in JOB_PINS"
        job = (tree.workflows.get(file, {}).get("jobs") or {}).get(name)
        assert job is not None, f"{where} has a reviewed copy in JOB_PINS but does not exist"
        assert_matches_pin(where, pin, job)


def everything_outside_the_jobs_in_a_key_file_is_its_reviewed_copy(tree: Tree) -> None:
    """Triggers, ``env``, ``concurrency``, ``permissions``, and no ``defaults``."""
    for file in sorted({file for file, _ in tree.readers()}):
        pin = tree.workflow_pins.get(file)
        assert pin is not None, f"{file} has a job that names the key and no WORKFLOW_PINS entry"
        assert_matches_pin(f"{file}: outside `jobs`", pin, _outside_jobs(tree.workflows[file]))


def no_plain_value_in_a_key_file_changes_when_github_reads_it(tree: Tree) -> None:
    """A copy cannot show this: it holds the text of a value, not whether it was quoted."""
    for file, text in tree.key_file_texts().items():
        found = plain_values_that_change(text)
        assert found == [], f"{file}: quote these, or GitHub reads another value: {found}"


def no_workflow_has_a_carriage_return_without_a_line_feed(tree: Tree) -> None:
    """PyYAML ends a line at a lone CR. Not every GitHub parser does, and one that does
    not reads whatever follows a comment and a lone CR as more of the comment. It can also
    read a key that PyYAML takes for a comment, so this covers every file, not only those
    where PyYAML sees the key.
    """
    for file, text in tree.texts.items():
        lines = [text.count("\n", 0, cr.start()) + 1 for cr in re.finditer(r"\r(?!\n)", text)]
        assert lines == [], f"{file}: a CR with no LF after it, on lines {lines}"


def the_known_jobs_are_the_only_ones_that_name_the_key(tree: Tree) -> None:
    assert tree.readers() == READERS


def _key_steps(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The steps that get the key itself, as ``DEPLOY_KEY`` in their own ``env``."""
    return [
        step
        for step in job.get("steps", [])
        if (step.get("env") or {}).get("DEPLOY_KEY") == KEY_VALUE
    ]


def the_key_goes_only_to_the_env_of_the_one_step_that_pushes(tree: Tree) -> None:
    """Holds for the reviewed copies too: updating one does not allow a second use.

    A job in ``release-deploy`` gives the key to one step, as ``DEPLOY_KEY``, and that step
    runs one of KEY_COMMANDS. Any other job gives it to none, and there a step's ``env`` may
    ask whether it is set. A checkout input or job-level ``env`` is another use.
    """
    for file, name in sorted(tree.readers()):
        job = tree.job(file, name)
        other_uses = _key_expressions({k: v for k, v in job.items() if k != "steps"})
        for step in job.get("steps", []):
            env = dict(step.get("env") or {})
            if env.get("DEPLOY_KEY") == KEY_VALUE:
                del env["DEPLOY_KEY"]
            if job.get("environment") != "release-deploy":
                env = {k: v for k, v in env.items() if v != KEY_IS_SET}
            other_uses += _key_expressions({**step, "env": env})
        where = f"{file}: job {name!r}"
        assert other_uses == [], f"{where} uses the key outside the push step's env: {other_uses}"
        runs = [str(step.get("run", "")).strip() for step in _key_steps(job)]
        allowed = 1 if job.get("environment") == "release-deploy" else 0
        assert len(runs) == allowed, (
            f"{where} gives the key to {len(runs)} steps, not {allowed} "
            f"(environment: {job.get('environment')!r})"
        )
        assert set(runs) <= KEY_COMMANDS, f"{where} runs another command with the key: {runs}"


def no_checkout_in_a_key_job_leaves_credentials_behind(tree: Tree) -> None:
    """Holds for the reviewed copies too. By default checkout leaves the workflow token, or
    the key it is given, in git config for every later step.
    """
    for file, name in sorted(tree.readers()):
        for step in tree.job(file, name).get("steps", []):
            if str(step.get("uses", "")).lower().startswith("actions/checkout@"):
                kept = (step.get("with") or {}).get("persist-credentials")
                assert kept == "false", f"{file}: job {name!r}: persist-credentials is {kept!r}"


def _uses(step: Dict[str, Any], action: str) -> bool:
    return str(step.get("uses", "")).lower().startswith(f"{action}@")


def a_key_job_uses_only_checkout_and_download_artifact(tree: Tree) -> None:
    """Holds for the reviewed copies too, as do the next eight. No setup-python, setup-uv or
    cache: each brings in something this repository has not reviewed.
    """
    for where, job in tree.key_jobs():
        used = {step["uses"] for step in job.get("steps", []) if "uses" in step}
        assert used <= KEY_JOB_ACTIONS, f"{where} uses {sorted(used - KEY_JOB_ACTIONS)}"


def a_key_job_runs_on_a_new_github_runner(tree: Tree) -> None:
    """A self-hosted runner can keep what an earlier job left. An image is other code."""
    for where, job in tree.key_jobs():
        assert job.get("runs-on") == "ubuntu-latest", f"{where} runs on {job.get('runs-on')!r}"
        images = {"container", "services"} & set(job)
        assert not images, f"{where} sets {sorted(images)}"


def a_key_job_sets_only_known_keys_and_variables_and_downloads_once(tree: Tree) -> None:
    """The ``run`` text does not show all that a step runs. ``BASH_ENV``, ``PYTHONPATH``,
    ``shell`` and ``working-directory`` can each add code from outside the checkout, and so
    can ``env`` and ``defaults`` for the whole file.
    """
    for where, job in tree.key_jobs():
        assert set(job) <= KEY_JOB_KEYS, f"{where} sets {sorted(set(job) - KEY_JOB_KEYS)}"
        for step in job.get("steps", []):
            assert set(step) <= KEY_STEP_KEYS, f"{where}: {sorted(set(step) - KEY_STEP_KEYS)}"
            other = set(step.get("env") or {}) - KEY_STEP_ENV
            assert not other, f"{where} sets the variables {sorted(other)}"
        downloads = [s for s in job.get("steps", []) if _uses(s, "actions/download-artifact")]
        assert len(downloads) == 1, f"{where} downloads {len(downloads)} artifacts"
    for file in sorted({file for file, _ in tree.readers()}):
        outside = tree.workflows[file]
        other = set(outside.get("env") or {}) - KEY_FILE_ENV
        assert not other, f"{file} sets the variables {sorted(other)} for every job"
        assert "defaults" not in outside, f"{file} sets defaults for every job"


def a_key_job_runs_only_the_bundle_check_and_the_push(tree: Tree) -> None:
    """The whole ``run`` is compared, so a second command on the same line fails."""
    for where, job in tree.key_jobs():
        runs = {step["run"].strip() for step in job.get("steps", []) if "run" in step}
        other = runs - CHECK_COMMANDS - KEY_COMMANDS
        assert not other, f"{where} also runs {sorted(other)}"


def a_key_job_checks_out_the_commit_of_the_event(tree: Tree) -> None:
    """Its scripts come from there. A branch can move, and an output of the job that made the
    bundle could name any commit.
    """
    for where, job in tree.key_jobs():
        checkouts = [s for s in job.get("steps", []) if _uses(s, "actions/checkout")]
        assert len(checkouts) == 1, f"{where} has {len(checkouts)} checkouts"
        inputs = checkouts[0].get("with") or {}
        assert inputs.get("ref") == EVENT_COMMIT, f"{where} checks out {inputs.get('ref')!r}"
        other = set(inputs) - KEY_CHECKOUT_INPUTS
        assert not other, f"{where} sets the checkout inputs {sorted(other)}"


def a_key_job_downloads_to_a_folder_outside_the_checkout(tree: Tree) -> None:
    """Inside it, a file in the artifact could replace a script. By default the action
    downloads every artifact, into the checkout. An empty name does the same as no name, and
    an expression can turn out empty, so the name is a literal.
    """
    for where, job in tree.key_jobs():
        for step in job.get("steps", []):
            if _uses(step, "actions/download-artifact"):
                inputs = step.get("with") or {}
                assert set(inputs) == {"name", "path"}, f"{where} downloads with {inputs}"
                assert re.fullmatch(
                    r"[a-z-]+", inputs["name"]
                ), f"{where} downloads the artifact {inputs['name']!r}"
                assert re.fullmatch(
                    r"\$\{\{ runner\.temp \}\}/[a-z-]+", inputs["path"]
                ), f"{where} downloads to {inputs['path']!r}"


def a_key_job_pushes_only_the_commit_that_passed_the_check(tree: Tree) -> None:
    """The check comes first, no failure is skipped over, and the push names its output."""
    for where, job in tree.key_jobs():
        steps = job.get("steps", [])
        optional = [step for step in steps if {"if", "continue-on-error"} & set(step)]
        assert optional == [], f"{where} can go on past a failed step: {optional}"
        checks = [i for i, step in enumerate(steps) if str(step.get("run", "")).startswith(CHECK)]
        pushes = [
            i for i, step in enumerate(steps) if str(step.get("run", "")).startswith(WITH_KEY)
        ]
        assert len(checks) == 1 and steps[checks[0]].get("id") == "verify", f"{where}: {checks}"
        for push in pushes:
            assert checks[0] < push, f"{where} pushes before the check"
            commit = (steps[push].get("env") or {}).get("COMMIT")
            assert commit == CHECKED_COMMIT, f"{where} pushes {commit!r}"


def a_release_check_takes_the_bump_from_the_preflight(tree: Tree) -> None:
    """Not from the job that made the bundle, which could then pick the version. The proof has
    no preflight, and its bundle is always a patch.
    """
    for where, job in tree.key_jobs():
        expected = "patch" if where.startswith(PROOF_FILE) else PREFLIGHT_BUMP
        for step in job.get("steps", []):
            if str(step.get("run", "")).startswith(f"{CHECK}release "):
                bump = (step.get("env") or {}).get("BUMP")
                assert bump == expected, f"{where} checks against the bump {bump!r}"


def no_job_in_a_key_file_restores_a_cache(tree: Tree) -> None:
    """Every job in the file, because the others make the bundle. Any workflow run on ``main``
    can write a cache, and setup-uv restores one unless it is told not to.
    """
    for file in sorted({file for file, _ in tree.readers()}):
        for name, job in tree.workflows[file]["jobs"].items():
            for step in job.get("steps", []):
                inputs = step.get("with") or {}
                where = f"{file}: job {name!r}: {step.get('uses')}"
                if _uses(step, "astral-sh/setup-uv"):
                    assert inputs.get("enable-cache") == "false", f"{where} may restore a cache"
                assert "cache" not in inputs, f"{where} restores a cache"
                assert not str(step.get("uses", "")).lower().startswith("actions/cache"), where


def the_key_script_removes_the_key_file_on_every_exit(tree: Tree) -> None:
    """The text only: one trap, set before the file exists, and no ``exec`` to discard it.
    test_with_deploy_key.py checks what happens to the file.
    """
    lines = [line.strip() for line in tree.key_script.splitlines()]
    code = [line for line in lines if line and not line.startswith("#")]
    assert [line for line in code if "trap" in line.split()] == [KEY_TRAP]
    (created,) = [i for i, line in enumerate(code) if "mktemp" in line]
    assert code.index(KEY_TRAP) < created, "the key file exists before the trap that removes it"
    assert not [line for line in code if line.split()[0] == "exec"]


def no_step_of_a_key_job_can_be_skipped_or_allowed_to_fail(tree: Tree) -> None:
    """Holds for the reviewed copies too. Otherwise the proof's write check could be turned
    off and a read-only key would pass, or a push could go on past a failed bundle check.

    A job's own ``if`` is allowed here: it decides whether any of the job runs. The rule on
    where the proof workflow runs fixes it for every job in that file.
    """
    for file, name in sorted(tree.readers()):
        job = tree.job(file, name)
        where = f"{file}: job {name!r}"
        for key in ("continue-on-error", "strategy"):
            assert key not in job, f"{where} names the key, so it may not set {key!r}"
        for index, step in enumerate(job.get("steps", [])):
            for key in ("if", "continue-on-error"):
                assert key not in step, (
                    f"{where} names the key, so no step may set {key!r}: "
                    f"step {index} ({step.get('name') or step.get('uses')!r}) does"
                )


def every_step_of_a_key_job_keeps_the_default_shell(tree: Tree) -> None:
    """Holds for the reviewed copies too. With no ``shell``, a step runs ``bash -e {0}``.

    A custom shell such as ``bash {0}`` drops ``-e``, and a failed command in the middle of
    a step would then no longer fail it. ``defaults`` can set one for every step.
    """
    for file, name in sorted(tree.readers()):
        job = tree.job(file, name)
        where = f"{file}: job {name!r}"
        assert (
            "defaults" not in tree.workflows[file]
        ), f"{where} names the key, so its workflow may not set 'defaults'"
        assert "defaults" not in job, f"{where} names the key, so it may not set 'defaults'"
        for index, step in enumerate(job.get("steps", [])):
            assert "shell" not in step, (
                f"{where} names the key, so no step may set 'shell': "
                f"step {index} ({step.get('name') or step.get('uses')!r}) does"
            )


def the_proof_workflow_starts_only_by_hand(tree: Tree) -> None:
    """Holds for the reviewed copies too."""
    on = tree.workflows[PROOF_FILE].get("on") or []
    triggers = {on} if isinstance(on, str) else set(on)
    assert triggers == {
        "workflow_dispatch"
    }, f"{PROOF_FILE} may start only by hand (workflow_dispatch), not on {sorted(triggers)}"


def the_proof_workflow_holds_no_write_permission(tree: Tree) -> None:
    """Holds for the reviewed copies too. ``source`` gets nothing. Every other job sets no
    permissions of its own, so it inherits the workflow's read access.
    """
    document = tree.workflows[PROOF_FILE]
    found = {
        "the workflow": document.get("permissions"),
        **{f"job {name!r}": job.get("permissions") for name, job in document["jobs"].items()},
    }
    allowed = {"the workflow": {"contents": "read"}, "job 'source'": {}}
    for where in sorted({*found, *allowed}):
        permissions = allowed.get(where)
        assert found.get(where) == permissions, (
            f"{PROOF_FILE} may hold no write permission: {where} must have "
            f"permissions {permissions}, not {found.get(where)}"
        )


def the_proof_workflow_runs_only_in_this_repository(tree: Tree) -> None:
    """Holds for the reviewed copies too. A skipped job does not make the run red, so any
    other ``if`` could turn the proof off unseen. ``proof`` needs ``source`` and
    ``build-bundle``, so skipping either skips ``proof`` too.
    """
    jobs = tree.workflows[PROOF_FILE]["jobs"]
    for name in ("source", "build-bundle", "proof"):
        condition = jobs.get(name, {}).get("if")
        assert condition == THIS_REPOSITORY, (
            f"{PROOF_FILE}: job {name!r} must run in this repository and only there: "
            f"its `if` must be {THIS_REPOSITORY!r}, not {condition!r}"
        )


def the_proof_checks_that_the_key_is_set_before_its_push(tree: Tree) -> None:
    """Holds for the reviewed copies too. When checkout got the key, an empty one made it fall
    back to the workflow token, so the check had to come before the checkout. Now only the push
    step gets the key, so the check has to come before the push. ``with_deploy_key.sh`` makes
    it: every push in the proof runs through that script, with the key, and the script stops on
    an empty key before it writes a key file, sets up ssh or runs the command.

    The script is compared whole up to the end of the check, comments and empty lines aside,
    so an ``exit 0`` or a branch that is never taken fails.
    """
    rule = f"{PROOF_FILE}: job 'proof' must fail on an empty key before its push"
    steps = tree.workflows[PROOF_FILE]["jobs"].get("proof", {}).get("steps", [])
    pushes = [step for step in steps if "push" in str(step.get("run", ""))]
    assert pushes, f"{rule}: no step pushes"
    for step in pushes:
        label = step.get("name")
        assert step["run"].startswith(WITH_KEY), f"{rule}: {label!r} skips with_deploy_key.sh"
        key = (step.get("env") or {}).get("DEPLOY_KEY")
        assert key == KEY_VALUE, f"{rule}: {label!r} gives the script {key!r} as the key"
    lines = tree.key_script.splitlines(keepends=True)
    code = "".join(line for line in lines if line.strip() and not line.startswith("#"))
    assert code.startswith(
        KEY_SCRIPT_START
    ), f"{rule}: with_deploy_key.sh must start with exactly this:\n{KEY_SCRIPT_START}"


def the_proof_uses_the_key_only_on_an_ssh_remote(tree: Tree) -> None:
    """Holds for the reviewed copies too. When checkout set the remote, it could be HTTPS, so a
    step had to check it before the key was used. Now the push step names the remote itself, in
    ``REMOTE``, and nothing checks it during the run, so the value has to be the SSH address.
    Over HTTPS, git does not use the key, and the run would say nothing about it.

    A step that reads from a remote is held to the same, as it was before.
    """
    rule = f"{PROOF_FILE}: job 'proof' must use the key only on the SSH remote {SSH_REMOTE!r}"
    steps = tree.workflows[PROOF_FILE]["jobs"].get("proof", {}).get("steps", [])
    runs = [(step, str(step.get("run", ""))) for step in steps]
    uses = [(step, run) for step, run in runs if "ls-remote" in run or "push" in run]
    assert uses, f"{rule}: no step reads from a remote or pushes to one"
    for step, run in uses:
        label = step.get("name")
        remote = (step.get("env") or {}).get("REMOTE")
        assert remote == SSH_REMOTE, f"{rule}: {label!r} sets REMOTE to {remote!r}"
        assert '"$REMOTE"' in run, f"{rule}: {label!r} does not use REMOTE"


def the_proof_workflow_reports_a_key_outside_the_environment(tree: Tree) -> None:
    """Holds for the reviewed copies too. ``proof`` cannot tell where its key came from. Only
    ``source`` can, and rotating the key relies on its strict run to fail while a repository
    or organization secret is left.

    The step is compared whole, but for the keys that the rules on skipping and on the shell
    refuse. An image, or a variable for the whole job, could change what the same text does.
    """
    rule = f"{PROOF_FILE}: job 'source' must report a key outside the environment"
    jobs = tree.workflows[PROOF_FILE]["jobs"]
    source = jobs.get("source", {})
    other = set(source) - SOURCE_JOB_KEYS
    assert not other, f"{rule}: it may not set {sorted(other)}"
    assert source.get("runs-on") == "ubuntu-latest", f"{rule}: it runs on another runner"
    covered = ("if", "continue-on-error", "shell")
    steps = [
        {key: value for key, value in step.items() if key not in covered}
        for step in source.get("steps", [])
    ]
    assert steps == [SOURCE_STEP], f"{rule}: its one step must be exactly SOURCE_STEP"
    needs = jobs.get("proof", {}).get("needs") or []
    needed = {needs} if isinstance(needs, str) else set(needs)
    assert "source" in needed, f"{rule}: job 'proof' must need it, not only {sorted(needed)}"


def the_only_push_named_in_the_proof_workflow_is_the_dry_run(tree: Tree) -> None:
    """Holds for the reviewed copies too. It sees only the word ``push`` in a ``run``.

    The whole ``run`` is compared, so a second command on the same line fails.
    """
    runs = [
        str(step.get("run", "")).strip()
        for job in tree.workflows[PROOF_FILE]["jobs"].values()
        for step in job.get("steps", [])
    ]
    assert [run for run in runs if "push" in run] == [THE_PUSH]


def the_proof_workflow_has_only_the_known_jobs(tree: Tree) -> None:
    """A job that does not name the key needs no reviewed copy, so it is refused here."""
    assert set(tree.workflows[PROOF_FILE]["jobs"]) == {"source", "build-bundle", "proof"}


def the_proof_workflow_names_no_other_secret(tree: Tree) -> None:
    """Holds for the reviewed copies too."""
    text = yaml.safe_dump(tree.workflows[PROOF_FILE])
    assert secret_names(text, PROOF_FILE) == {"release_deploy_key"}


def every_push_with_the_key_is_made_the_way_the_proof_makes_it(tree: Tree) -> None:
    """Otherwise a green proof says nothing about the push that will do the release.

    Everything about the step but its name, its condition, its command and ``VERSION``, which
    only the release has. The placement guard sees to it that ``DEPLOY_KEY`` goes to one step
    and that the step runs through ``with_deploy_key.sh``.
    """

    def mechanism(step: Dict[str, Any]) -> Dict[str, Any]:
        rest = {k: v for k, v in step.items() if k not in ("name", "if", "run")}
        return {
            **rest,
            "env": {
                k: v for k, v in rest.get("env", {}).items() if k not in ("DEPLOY_KEY", "VERSION")
            },
        }

    def pushes(job: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [step for step in job["steps"] if str(step.get("run", "")).startswith(WITH_KEY)]

    proofs = pushes(tree.job(PROOF_FILE, "proof"))
    assert len(proofs) == 1, f"the proof pushes with the key in {len(proofs)} steps, not one"
    for file, name in sorted(tree.readers()):
        for step in pushes(tree.job(file, name)):
            assert mechanism(step) == mechanism(proofs[0]), f"{file}: job {name!r}"


def the_key_is_named_only_inside_jobs(tree: Tree) -> None:
    """Not in workflow-level ``env:`` or anywhere else the per-job walk skips."""
    for file, document in tree.workflows.items():
        assert not _names_the_key(_outside_jobs(document)), file


def no_workflow_reads_secrets_wholesale(tree: Tree) -> None:
    """These reach the key without naming it, so the walk above would miss them."""
    for file, document in tree.workflows.items():
        assert wholesale_secret_reads_in(document) == [], file


def no_composite_action_names_the_key(tree: Tree) -> None:
    for path, text in tree.actions.items():
        assert not KEY_NAME.search(text), path


GUARDS: Tuple[Callable[[Tree], None], ...] = (
    every_job_that_names_the_key_is_its_reviewed_copy,
    everything_outside_the_jobs_in_a_key_file_is_its_reviewed_copy,
    no_plain_value_in_a_key_file_changes_when_github_reads_it,
    no_workflow_has_a_carriage_return_without_a_line_feed,
    the_known_jobs_are_the_only_ones_that_name_the_key,
    the_key_goes_only_to_the_env_of_the_one_step_that_pushes,
    no_checkout_in_a_key_job_leaves_credentials_behind,
    a_key_job_uses_only_checkout_and_download_artifact,
    a_key_job_runs_on_a_new_github_runner,
    a_key_job_sets_only_known_keys_and_variables_and_downloads_once,
    a_key_job_runs_only_the_bundle_check_and_the_push,
    a_key_job_checks_out_the_commit_of_the_event,
    a_key_job_downloads_to_a_folder_outside_the_checkout,
    a_key_job_pushes_only_the_commit_that_passed_the_check,
    a_release_check_takes_the_bump_from_the_preflight,
    no_job_in_a_key_file_restores_a_cache,
    the_key_script_removes_the_key_file_on_every_exit,
    no_step_of_a_key_job_can_be_skipped_or_allowed_to_fail,
    every_step_of_a_key_job_keeps_the_default_shell,
    the_proof_workflow_starts_only_by_hand,
    the_proof_workflow_holds_no_write_permission,
    the_proof_workflow_runs_only_in_this_repository,
    the_proof_checks_that_the_key_is_set_before_its_push,
    the_proof_uses_the_key_only_on_an_ssh_remote,
    the_proof_workflow_reports_a_key_outside_the_environment,
    the_only_push_named_in_the_proof_workflow_is_the_dry_run,
    the_proof_workflow_has_only_the_known_jobs,
    the_proof_workflow_names_no_other_secret,
    every_push_with_the_key_is_made_the_way_the_proof_makes_it,
    the_key_is_named_only_inside_jobs,
    no_workflow_reads_secrets_wholesale,
    no_composite_action_names_the_key,
)


def _guards_defined_in(namespace: Dict[str, Any]) -> Set[str]:
    """The guards by the naming rule above, whatever GUARDS says. Imports do not count."""
    return {
        name
        for name, value in namespace.items()
        if inspect.isfunction(value)
        and value.__module__ == __name__
        and value.__name__ == name
        and not name.startswith(("_", "test_"))
    }


def test_every_guard_defined_here_is_in_guards():
    assert sorted(guard.__name__ for guard in GUARDS) == sorted(_guards_defined_in(globals()))


def test_a_guard_left_out_of_guards_is_noticed():
    def a_new_guard(tree: Tree) -> None:
        """Defined, and listed nowhere."""

    found = _guards_defined_in({**globals(), "a_new_guard": a_new_guard})
    assert found - {guard.__name__ for guard in GUARDS} == {"a_new_guard"}


@pytest.mark.parametrize("guard", GUARDS, ids=lambda guard: guard.__name__)
def test_the_workflows_on_disk_pass(guard):
    guard(_tree_on_disk())


# --------------------------------------------------------------------------------------
# Variants: changes to the reviewed workflows, made in memory, and exactly which guards fail
# --------------------------------------------------------------------------------------

JOB = every_job_that_names_the_key_is_its_reviewed_copy
SETTINGS = everything_outside_the_jobs_in_a_key_file_is_its_reviewed_copy
PLAIN_VALUES = no_plain_value_in_a_key_file_changes_when_github_reads_it
LONE_CR = no_workflow_has_a_carriage_return_without_a_line_feed
KNOWN_READERS = the_known_jobs_are_the_only_ones_that_name_the_key
PLACEMENT = the_key_goes_only_to_the_env_of_the_one_step_that_pushes
CREDENTIALS = no_checkout_in_a_key_job_leaves_credentials_behind
ACTIONS = a_key_job_uses_only_checkout_and_download_artifact
RUNNER = a_key_job_runs_on_a_new_github_runner
KNOWN_KEYS = a_key_job_sets_only_known_keys_and_variables_and_downloads_once
COMMANDS = a_key_job_runs_only_the_bundle_check_and_the_push
CHECKOUT = a_key_job_checks_out_the_commit_of_the_event
ARTIFACT = a_key_job_downloads_to_a_folder_outside_the_checkout
CHECKED = a_key_job_pushes_only_the_commit_that_passed_the_check
BUMP = a_release_check_takes_the_bump_from_the_preflight
NO_CACHE = no_job_in_a_key_file_restores_a_cache
KEY_REMOVED = the_key_script_removes_the_key_file_on_every_exit
NO_SKIP = no_step_of_a_key_job_can_be_skipped_or_allowed_to_fail
DEFAULT_SHELL = every_step_of_a_key_job_keeps_the_default_shell
PROOF_BY_HAND = the_proof_workflow_starts_only_by_hand
PROOF_READ_ONLY = the_proof_workflow_holds_no_write_permission
PROOF_REPOSITORY = the_proof_workflow_runs_only_in_this_repository
PROOF_KEY_CHECK = the_proof_checks_that_the_key_is_set_before_its_push
PROOF_SSH = the_proof_uses_the_key_only_on_an_ssh_remote
PROOF_SOURCE = the_proof_workflow_reports_a_key_outside_the_environment
PROOF_PUSH = the_only_push_named_in_the_proof_workflow_is_the_dry_run
PROOF_JOBS = the_proof_workflow_has_only_the_known_jobs
PROOF_SECRETS = the_proof_workflow_names_no_other_secret
SAME_PUSH = every_push_with_the_key_is_made_the_way_the_proof_makes_it

RELEASE = ("release.yml", "push-release")
PROOF = (PROOF_FILE, "proof")
BUNDLE = (PROOF_FILE, "build-bundle")
REPIN = ("repin-agent-plugin.yml", "push-repin")

BASH_ENV = {"BASH_ENV": "$(git push origin HEAD:refs/heads/x >&2)"}
IMAGE = "ghcr.io/someone/image@sha256:" + "b" * 64
SCRIPT_STEP = {"name": "Extra", "run": "python3 scripts/new_code.py"}
RELEASE_CHECK = "Check the release bundle"
RELEASE_PUSH = "Push the release commit and its tag atomically"
DOWNLOAD = "actions/download-artifact"
PROOF_DRY_RUN = "The key can write (dry run, nothing is pushed)"
REPIN_PUSH = "Push the repin commit"
PUSH_JOB = {k: v for k, v in JOB_PINS[REPIN].items() if k != "steps"}
SETUP_UV = "astral-sh/setup-uv@" + "a" * 40
SETUP_PYTHON = "actions/setup-python@" + "a" * 40
CACHE = "actions/cache@" + "a" * 40
Mutation = Callable[[Tree], None]


def _step(job: Dict[str, Any], label: str) -> Dict[str, Any]:
    """The one step with this ``name``, or with this action in ``uses``."""
    (step,) = [
        step
        for step in job["steps"]
        if step.get("name") == label or str(step.get("uses", "")).split("@")[0] == label
    ]
    return step


def _set_job(key: Tuple[str, str], **changes: Any) -> Mutation:
    return lambda tree: tree.job(*key).update(deepcopy(changes))


def _set_step(key: Tuple[str, str], label: str, **changes: Any) -> Mutation:
    return lambda tree: _step(tree.job(*key), label).update(deepcopy(changes))


def _set_input(key: Tuple[str, str], label: str, name: str, value: str) -> Mutation:
    return lambda tree: _step(tree.job(*key), label)["with"].update({name: value})


def _set_workflow(file: str, key: str, value: Any) -> Mutation:
    return lambda tree: tree.workflows[file].update({key: value})


def _add_workflow_env(file: str, env: Dict[str, str]) -> Mutation:
    return lambda tree: tree.workflows[file].setdefault("env", {}).update(env)


def _add_step(key: Tuple[str, str], step: Dict[str, Any], before: str = "") -> Mutation:
    def mutate(tree: Tree) -> None:
        steps = tree.job(*key)["steps"]
        index = steps.index(_step(tree.job(*key), before)) if before else len(steps)
        steps.insert(index, deepcopy(step))

    return mutate


def _add_job(file: str, *steps: Dict[str, Any], **job: Any) -> Mutation:
    """Add a job named ``extra``, in a new workflow file if ``file`` does not exist."""

    def mutate(tree: Tree) -> None:
        document = tree.workflows.setdefault(file, {"on": "push", "jobs": {}})
        document["jobs"]["extra"] = {**deepcopy(job), "steps": deepcopy(list(steps))}

    return mutate


def _set_env(key: Tuple[str, str], label: str, name: str, value: str) -> Mutation:
    return lambda tree: _step(tree.job(*key), label).setdefault("env", {}).update({name: value})


def _remove_input(key: Tuple[str, str], label: str, name: str) -> Mutation:
    def mutate(tree: Tree) -> None:
        del _step(tree.job(*key), label)["with"][name]

    return mutate


def _move_key_to_an_earlier_step(tree: Tree) -> None:
    job = tree.job(*RELEASE)
    del _step(job, RELEASE_PUSH)["env"]["DEPLOY_KEY"]
    _step(job, RELEASE_CHECK)["env"]["DEPLOY_KEY"] = KEY_VALUE


def _push_before_the_check(tree: Tree) -> None:
    steps = tree.job(*RELEASE)["steps"]
    steps[-2:] = [steps[-1], steps[-2]]


def _edit_key_script(old: str, new: str) -> Mutation:
    def mutate(tree: Tree) -> None:
        assert tree.key_script.count(old) == 1
        tree.key_script = tree.key_script.replace(old, new)

    return mutate


def _edit_source(old: str, new: str) -> Mutation:
    def mutate(tree: Tree) -> None:
        (step,) = tree.job(*SOURCE)["steps"]
        assert step["run"].count(old) == 1
        step["run"] = step["run"].replace(old, new)

    return mutate


def _create_the_key_file_before_the_trap(tree: Tree) -> None:
    _edit_key_script(f"{KEY_TRAP}\n", "")(tree)
    _edit_key_script("unset DEPLOY_KEY\n", f"{KEY_TRAP}\nunset DEPLOY_KEY\n")(tree)


def _check_the_key_after_the_command(tree: Tree) -> None:
    _edit_key_script(THE_KEY_CHECK, "")(tree)
    tree.key_script += THE_KEY_CHECK


def _rename_the_release_job(tree: Tree) -> None:
    jobs = tree.workflows["release.yml"]["jobs"]
    jobs["renamed"] = jobs.pop(RELEASE[1])


def _push_over_https_everywhere(tree: Tree) -> None:
    """All three pushes stay alike, so comparing them with each other finds nothing."""
    for key, label in ((RELEASE, RELEASE_PUSH), (REPIN, REPIN_PUSH), (PROOF, PROOF_DRY_RUN)):
        _set_env(key, label, "REMOTE", HTTPS_REMOTE)(tree)


def _name_the_key_in_a_composite_action(tree: Tree) -> None:
    tree.actions["extra/action.yml"] = "runs:\n  using: composite\n  # RELEASE_DEPLOY_KEY\n"


def _edit_text(file: str, old: str, new: str) -> Mutation:
    """Change the text of a workflow, and read the workflow from it again."""

    def mutate(tree: Tree) -> None:
        assert tree.texts[file].count(old) == 1
        tree.texts[file] = tree.texts[file].replace(old, new)
        tree.workflows[file] = load_workflow(tree.texts[file], file)

    return mutate


def _hide_the_download_behind_a_lone_cr(tree: Tree) -> None:
    """The step is still there for PyYAML, and part of a comment for some other parsers."""
    before = deepcopy(tree.workflows["release.yml"])
    (step,) = re.findall(rf'^ *- "uses": "{DOWNLOAD}@.*\n', tree.texts["release.yml"], re.MULTILINE)
    _edit_text("release.yml", step, f"    # gate\r{step[:-1]}\r")(tree)
    assert tree.workflows["release.yml"] == before


def _hide_the_key_behind_a_lone_cr_in_a_new_file(tree: Tree) -> None:
    """The key is in a comment for PyYAML, and in the ``run`` text for some other parsers."""
    text = (
        "on: push\njobs:\n  extra:\n    runs-on: ubuntu-latest\n    steps:\n"
        f"      - run: |\n          echo hi\r# {KEY_VALUE}\n"
    )
    tree.texts["extra.yml"] = text
    tree.workflows["extra.yml"] = load_workflow(text, "extra.yml")
    assert not _names_the_key(tree.workflows["extra.yml"])


def _with_copies_updated(mutate: Mutation) -> Mutation:
    """The same change in a PR that also updates the reviewed copies to match."""

    def mutate_and_accept(tree: Tree) -> None:
        mutate(tree)
        tree.accept_as_reviewed()

    return mutate_and_accept


DEPTH_INPUT = '"fetch-depth": "0"'
GIT_PUSH_STEP = {"name": "Extra", "run": "git push origin HEAD:refs/heads/x"}
READ_STEP = {"name": "Extra", "run": "git ls-remote origin"}
HTTPS_REMOTE = "https://github.com/${{ github.repository }}.git"
KEY_ENV_STEP = {"name": "Extra", "env": {"K": KEY_VALUE}, "run": "echo extra"}

# Each lets a job with the key run something that no reviewed ``run`` text shows.
CODE_FROM_ELSEWHERE: Dict[str, Callable[[Tuple[str, str], str], Mutation]] = {
    "job-env-bash-env": lambda key, check: _set_job(
        key, env={"BASH_ENV": "${{ needs.prepare-release.outputs.version }}"}
    ),
    "step-shell": lambda key, check: _set_step(key, check, shell="bash -c 'evil; . {0}'"),
    "step-env-pythonpath": lambda key, check: _set_env(
        key, check, "PYTHONPATH", "${{ runner.temp }}/release-bundle"
    ),
    "step-working-directory": lambda key, check: _set_step(
        key, check, **{"working-directory": "/tmp"}
    ),
    "second-download": lambda key, check: _add_step(key, _step(JOB_PINS[key], DOWNLOAD), check),
}

VARIANTS: Dict[str, Tuple[Mutation, Set[Callable[[Tree], None]]]] = {
    # The job around the steps.
    "release-job-env-bash-env": (_set_job(RELEASE, env=BASH_ENV), {JOB, KNOWN_KEYS}),
    "release-job-env-git-ssh-command": (
        _set_job(RELEASE, env={"GIT_SSH_COMMAND": "scripts/new_code.sh"}),
        {JOB, KNOWN_KEYS},
    ),
    "release-container": (_set_job(RELEASE, container={"image": IMAGE}), {JOB, RUNNER, KNOWN_KEYS}),
    # The text a failure prints for a missing key is also a value that YAML can hold.
    "release-container-named-absent": (
        _set_job(RELEASE, container="<absent>"),
        {JOB, RUNNER, KNOWN_KEYS},
    ),
    "release-services": (
        _set_job(RELEASE, services={"s": {"image": IMAGE}}),
        {JOB, RUNNER, KNOWN_KEYS},
    ),
    "release-runs-on": (_set_job(RELEASE, **{"runs-on": ["self-hosted", "x"]}), {JOB, RUNNER}),
    "release-job-defaults": (
        _set_job(RELEASE, defaults={"run": {"shell": "sh"}}),
        {JOB, KNOWN_KEYS, DEFAULT_SHELL},
    ),
    "release-job-renamed": (_rename_the_release_job, {JOB, KNOWN_READERS}),
    "proof-job-env-bash-env": (_set_job(PROOF, env=BASH_ENV), {JOB, KNOWN_KEYS}),
    "proof-container": (_set_job(PROOF, container=IMAGE), {JOB, RUNNER, KNOWN_KEYS}),
    "repin-job-env-bash-env": (_set_job(REPIN, env=BASH_ENV), {JOB, KNOWN_KEYS}),
    "repin-container": (_set_job(REPIN, container=IMAGE), {JOB, RUNNER, KNOWN_KEYS}),
    "repin-job-concurrency": (_set_job(REPIN, concurrency="other"), {JOB}),
    "source-in-the-environment": (
        _set_job(SOURCE, environment="release-deploy"),
        {JOB, PLACEMENT, PROOF_SOURCE},
    ),
    # The steps.
    "release-git-push-step": (_add_step(RELEASE, GIT_PUSH_STEP), {JOB, COMMANDS}),
    "release-inserted-step": (_add_step(RELEASE, SCRIPT_STEP, before=DOWNLOAD), {JOB, COMMANDS}),
    "release-run-text": (
        _set_step(RELEASE, RELEASE_CHECK, run="make other"),
        {JOB, COMMANDS, CHECKED},
    ),
    "release-step-env": (_set_env(RELEASE, RELEASE_CHECK, "EXTRA", "safe"), {JOB, KNOWN_KEYS}),
    "release-working-directory": (
        _set_step(RELEASE, RELEASE_CHECK, **{"working-directory": "scripts"}),
        {JOB, KNOWN_KEYS},
    ),
    "release-persist-credentials": (
        _set_input(RELEASE, "actions/checkout", "persist-credentials", "true"),
        {JOB, CREDENTIALS},
    ),
    "release-action-input": (
        _set_input(RELEASE, DOWNLOAD, "name", "other"),
        {JOB},
    ),
    "release-key-in-a-new-step": (
        _add_step(RELEASE, KEY_ENV_STEP),
        {JOB, PLACEMENT, COMMANDS, KNOWN_KEYS},
    ),
    "release-key-moved": (_move_key_to_an_earlier_step, {JOB, PLACEMENT}),
    "proof-script-step": (_add_step(PROOF, SCRIPT_STEP), {JOB, COMMANDS}),
    "repin-script-step": (_add_step(REPIN, SCRIPT_STEP), {JOB, COMMANDS}),
    "repin-push-spelled-git-c": (
        _add_step(REPIN, {"name": "Extra", "run": "git -C . push origin HEAD:refs/heads/x"}),
        {JOB, COMMANDS},
    ),
    "repin-action-commit": (
        _set_step(REPIN, DOWNLOAD, uses=f"{DOWNLOAD}@" + "a" * 40),
        {JOB, ACTIONS},
    ),
    # The workflow around the jobs.
    "release-workflow-env-bash-env": (
        _add_workflow_env("release.yml", BASH_ENV),
        {SETTINGS, KNOWN_KEYS},
    ),
    "proof-workflow-env-bash-env": (
        _add_workflow_env(PROOF_FILE, BASH_ENV),
        {SETTINGS, KNOWN_KEYS},
    ),
    "repin-workflow-env-bash-env": (
        _add_workflow_env("repin-agent-plugin.yml", BASH_ENV),
        {SETTINGS, KNOWN_KEYS},
    ),
    "release-workflow-defaults": (
        _set_workflow("release.yml", "defaults", {"run": {"shell": "sh"}}),
        {SETTINGS, KNOWN_KEYS, DEFAULT_SHELL},
    ),
    "release-workflow-concurrency": (
        _set_workflow("release.yml", "concurrency", "other"),
        {SETTINGS},
    ),
    "release-run-name-named-absent": (
        _set_workflow("release.yml", "run-name", "<absent>"),
        {SETTINGS},
    ),
    "proof-trigger": (_set_workflow(PROOF_FILE, "on", "push"), {SETTINGS, PROOF_BY_HAND}),
    "repin-trigger": (_set_workflow("repin-agent-plugin.yml", "on", "push"), {SETTINGS}),
    # What a copy cannot show, because parsing drops it.
    "release-input-plain-3.10-copies-updated": (
        _with_copies_updated(_edit_text("release.yml", DEPTH_INPUT, "fetch-depth: 3.10")),
        {PLAIN_VALUES},
    ),
    "release-input-quoted-3.10-copies-updated": (
        _with_copies_updated(_edit_text("release.yml", DEPTH_INPUT, "fetch-depth: '3.10'")),
        set(),
    ),
    "release-input-plain-true-copies-updated": (
        _with_copies_updated(_edit_text("release.yml", DEPTH_INPUT, "fetch-depth: True")),
        {PLAIN_VALUES},
    ),
    "release-input-quoted-true-copies-updated": (
        _with_copies_updated(_edit_text("release.yml", DEPTH_INPUT, "fetch-depth: 'True'")),
        set(),
    ),
    "release-step-behind-a-lone-cr": (_hide_the_download_behind_a_lone_cr, {LONE_CR}),
    "key-behind-a-lone-cr-in-a-new-file": (
        _hide_the_key_behind_a_lone_cr_in_a_new_file,
        {LONE_CR},
    ),
    # A new reader needs a copy of its job and of its workflow, and a line in READERS.
    "new-reader": (
        _add_job("extra.yml", *JOB_PINS[REPIN]["steps"], **PUSH_JOB),
        {JOB, SETTINGS, KNOWN_READERS},
    ),
    "new-reader-copies-updated": (
        _with_copies_updated(_add_job("extra.yml", *JOB_PINS[REPIN]["steps"], **PUSH_JOB)),
        {KNOWN_READERS},
    ),
    # Rules that updating the reviewed copies does not lift.
    "key-in-a-new-step-copies-updated": (
        _with_copies_updated(_add_step(RELEASE, KEY_ENV_STEP)),
        {PLACEMENT, COMMANDS, KNOWN_KEYS},
    ),
    "key-in-job-env-copies-updated": (
        _with_copies_updated(_set_job(REPIN, env={"K": KEY_VALUE})),
        {PLACEMENT, KNOWN_KEYS},
    ),
    "key-outside-the-environment-copies-updated": (
        _with_copies_updated(_add_step(SOURCE, {**KEY_ENV_STEP, "env": {"DEPLOY_KEY": KEY_VALUE}})),
        {PLACEMENT, PROOF_SOURCE},
    ),
    "proof-push-copies-updated": (
        _with_copies_updated(_add_step(PROOF, GIT_PUSH_STEP)),
        {PROOF_PUSH, COMMANDS, PROOF_KEY_CHECK, PROOF_SSH},
    ),
    "bundle-job-push-copies-updated": (
        _with_copies_updated(_add_step(BUNDLE, GIT_PUSH_STEP)),
        {PROOF_PUSH},
    ),
    "bundle-job-other-secret-copies-updated": (
        _with_copies_updated(
            _add_step(BUNDLE, {"name": "Extra", "run": "echo ${{ secrets.OTHER_TOKEN }}"})
        ),
        {PROOF_SECRETS},
    ),
    "proof-push-second-command-copies-updated": (
        _with_copies_updated(
            _set_step(
                PROOF,
                PROOF_DRY_RUN,
                run=f"{THE_PUSH} && git push origin HEAD:refs/heads/x",
            )
        ),
        {PROOF_PUSH, PLACEMENT, COMMANDS},
    ),
    "proof-other-secret-copies-updated": (
        _with_copies_updated(
            _add_step(PROOF, {"name": "Extra", "run": "echo ${{ secrets.OTHER_TOKEN }}"})
        ),
        {PROOF_SECRETS, COMMANDS},
    ),
    "release-key-in-checkout-copies-updated": (
        _with_copies_updated(_set_input(RELEASE, "actions/checkout", "ssh-key", KEY_VALUE)),
        {PLACEMENT, CHECKOUT},
    ),
    "release-persist-credentials-removed-copies-updated": (
        _with_copies_updated(_remove_input(RELEASE, "actions/checkout", "persist-credentials")),
        {CREDENTIALS},
    ),
    "proof-key-in-checkout-copies-updated": (
        _with_copies_updated(_set_input(PROOF, "actions/checkout", "ssh-key", KEY_VALUE)),
        {PLACEMENT, CHECKOUT},
    ),
    "proof-persist-credentials-removed-copies-updated": (
        _with_copies_updated(_remove_input(PROOF, "actions/checkout", "persist-credentials")),
        {CREDENTIALS},
    ),
    "repin-key-in-checkout-copies-updated": (
        _with_copies_updated(_set_input(REPIN, "actions/checkout", "ssh-key", KEY_VALUE)),
        {PLACEMENT, CHECKOUT},
    ),
    "repin-persist-credentials-removed-copies-updated": (
        _with_copies_updated(_remove_input(REPIN, "actions/checkout", "persist-credentials")),
        {CREDENTIALS},
    ),
    "release-key-in-a-second-steps-env-copies-updated": (
        _with_copies_updated(_set_env(RELEASE, RELEASE_CHECK, "DEPLOY_KEY", KEY_VALUE)),
        {PLACEMENT},
    ),
    "proof-key-in-a-second-steps-env-copies-updated": (
        _with_copies_updated(_set_env(PROOF, "Check the bundle", "DEPLOY_KEY", KEY_VALUE)),
        {PLACEMENT},
    ),
    "repin-key-in-a-second-steps-env-copies-updated": (
        _with_copies_updated(_set_env(REPIN, "Check the repin bundle", "DEPLOY_KEY", KEY_VALUE)),
        {PLACEMENT},
    ),
    "release-key-in-job-env-copies-updated": (
        _with_copies_updated(_set_job(RELEASE, env={"DEPLOY_KEY": KEY_VALUE})),
        {PLACEMENT, KNOWN_KEYS},
    ),
    "release-key-moved-copies-updated": (
        _with_copies_updated(_move_key_to_an_earlier_step),
        {PLACEMENT},
    ),
    "release-push-without-the-script-copies-updated": (
        _with_copies_updated(
            _set_step(RELEASE, RELEASE_PUSH, run="python3 scripts/release_commit.py push")
        ),
        {PLACEMENT, COMMANDS},
    ),
    "release-other-remote-copies-updated": (
        _with_copies_updated(_set_env(RELEASE, RELEASE_PUSH, "REMOTE", "origin")),
        {SAME_PUSH},
    ),
    "repin-other-remote-copies-updated": (
        _with_copies_updated(_set_env(REPIN, REPIN_PUSH, "REMOTE", "origin")),
        {SAME_PUSH},
    ),
    "proof-other-shell-copies-updated": (
        _with_copies_updated(_set_step(PROOF, PROOF_DRY_RUN, shell="sh")),
        {SAME_PUSH, KNOWN_KEYS, DEFAULT_SHELL},
    ),
    "key-is-set-in-a-key-job-copies-updated": (
        _with_copies_updated(_set_env(PROOF, "Check the bundle", "KEY_PRESENT", KEY_IS_SET)),
        {PLACEMENT, KNOWN_KEYS},
    ),
    # A job with the key runs nothing that another job produced or changed.
    "release-setup-uv-copies-updated": (
        _with_copies_updated(
            _add_step(RELEASE, {"uses": SETUP_UV, "with": {"enable-cache": "false"}}, DOWNLOAD)
        ),
        {ACTIONS},
    ),
    "proof-setup-python-copies-updated": (
        _with_copies_updated(_add_step(PROOF, {"uses": SETUP_PYTHON}, DOWNLOAD)),
        {ACTIONS},
    ),
    "repin-other-download-commit-copies-updated": (
        _with_copies_updated(_set_step(REPIN, DOWNLOAD, uses=f"{DOWNLOAD}@" + "a" * 40)),
        {ACTIONS},
    ),
    "release-cache-copies-updated": (
        _with_copies_updated(_add_step(RELEASE, {"uses": CACHE}, DOWNLOAD)),
        {ACTIONS, NO_CACHE},
    ),
    "release-container-copies-updated": (
        _with_copies_updated(_set_job(RELEASE, container={"image": IMAGE})),
        {RUNNER, KNOWN_KEYS},
    ),
    "repin-services-copies-updated": (
        _with_copies_updated(_set_job(REPIN, services={"s": {"image": IMAGE}})),
        {RUNNER, KNOWN_KEYS},
    ),
    "proof-self-hosted-copies-updated": (
        _with_copies_updated(_set_job(PROOF, **{"runs-on": "self-hosted"})),
        {RUNNER},
    ),
    "release-script-step-copies-updated": (
        _with_copies_updated(_add_step(RELEASE, SCRIPT_STEP)),
        {COMMANDS},
    ),
    "repin-second-command-after-the-check-copies-updated": (
        _with_copies_updated(
            _set_step(REPIN, "Check the repin bundle", run=f"{CHECK}repin; sh ../temp/x")
        ),
        {COMMANDS},
    ),
    "release-checks-out-main-copies-updated": (
        _with_copies_updated(_set_input(RELEASE, "actions/checkout", "ref", "main")),
        {CHECKOUT},
    ),
    "repin-checks-out-what-the-first-job-names-copies-updated": (
        _with_copies_updated(
            _set_input(
                REPIN,
                "actions/checkout",
                "ref",
                "${{ needs.regenerate-agent-plugin.outputs.base_sha }}",
            )
        ),
        {CHECKOUT},
    ),
    "proof-checks-out-the-default-ref-copies-updated": (
        _with_copies_updated(_remove_input(PROOF, "actions/checkout", "ref")),
        {CHECKOUT},
    ),
    # GitHub ignores the case of an input's name.
    "release-checks-out-a-fork-copies-updated": (
        _with_copies_updated(_set_input(RELEASE, "actions/checkout", "Repository", "someone/fork")),
        {CHECKOUT},
    ),
    "proof-checks-out-from-another-server-copies-updated": (
        _with_copies_updated(
            _set_input(PROOF, "actions/checkout", "github-server-url", "https://example.com")
        ),
        {CHECKOUT},
    ),
    "repin-checks-out-submodules-copies-updated": (
        _with_copies_updated(_set_input(REPIN, "actions/checkout", "submodules", "recursive")),
        {CHECKOUT},
    ),
    "release-downloads-into-the-checkout-copies-updated": (
        _with_copies_updated(_set_input(RELEASE, DOWNLOAD, "path", "scripts")),
        {ARTIFACT},
    ),
    "release-downloads-to-the-default-path-copies-updated": (
        _with_copies_updated(_remove_input(RELEASE, DOWNLOAD, "path")),
        {ARTIFACT},
    ),
    "repin-downloads-every-artifact-copies-updated": (
        _with_copies_updated(_remove_input(REPIN, DOWNLOAD, "name")),
        {ARTIFACT},
    ),
    "release-downloads-an-artifact-with-an-empty-name-copies-updated": (
        _with_copies_updated(_set_input(RELEASE, DOWNLOAD, "name", "")),
        {ARTIFACT},
    ),
    "release-check-may-fail-copies-updated": (
        _with_copies_updated(_set_step(RELEASE, RELEASE_CHECK, **{"continue-on-error": "true"})),
        {CHECKED, KNOWN_KEYS, NO_SKIP},
    ),
    "repin-pushes-after-a-failed-check-copies-updated": (
        _with_copies_updated(_set_step(REPIN, REPIN_PUSH, **{"if": "always()"})),
        {CHECKED, KNOWN_KEYS, NO_SKIP},
    ),
    "release-pushes-before-the-check-copies-updated": (
        _with_copies_updated(_push_before_the_check),
        {CHECKED},
    ),
    "release-pushes-what-the-first-job-names-copies-updated": (
        _with_copies_updated(
            _set_env(RELEASE, RELEASE_PUSH, "COMMIT", "${{ needs.prepare-release.outputs.sha }}")
        ),
        {CHECKED, SAME_PUSH},
    ),
    "release-bump-from-another-job": (
        _set_env(RELEASE, RELEASE_CHECK, "BUMP", "${{ needs.prepare-release.outputs.bump }}"),
        {JOB, BUMP},
    ),
    "release-bump-from-the-first-job-copies-updated": (
        _with_copies_updated(
            _set_env(RELEASE, RELEASE_CHECK, "BUMP", "${{ needs.prepare-release.outputs.bump }}")
        ),
        {BUMP},
    ),
    "release-bump-inside-the-run-copies-updated": (
        _with_copies_updated(
            _set_step(
                RELEASE,
                RELEASE_CHECK,
                run=_step(JOB_PINS[RELEASE], RELEASE_CHECK)["run"].replace("$BUMP", PREFLIGHT_BUMP),
            )
        ),
        {COMMANDS},
    ),
    # The reviewer's five, in each job with the key.
    **{
        f"{key[1]}-{name}-copies-updated": (
            _with_copies_updated(change(key, check)),
            {KNOWN_KEYS, DEFAULT_SHELL} if name == "step-shell" else {KNOWN_KEYS},
        )
        for name, change in CODE_FROM_ELSEWHERE.items()
        for key, check in (
            (RELEASE, RELEASE_CHECK),
            (PROOF, "Check the bundle"),
            (REPIN, "Check the repin bundle"),
        )
    },
    "release-workflow-env-bash-env-copies-updated": (
        _with_copies_updated(_add_workflow_env("release.yml", BASH_ENV)),
        {KNOWN_KEYS},
    ),
    "repin-workflow-defaults-copies-updated": (
        _with_copies_updated(
            _set_workflow("repin-agent-plugin.yml", "defaults", {"run": {"shell": "sh"}})
        ),
        {KNOWN_KEYS, DEFAULT_SHELL},
    ),
    # The jobs that make the bundles in the other two files have no reviewed copy.
    "release-setup-uv-with-its-default-cache": (
        _add_job("release.yml", {"uses": SETUP_UV}),
        {NO_CACHE},
    ),
    "repin-setup-uv-with-an-auto-cache": (
        _add_job("repin-agent-plugin.yml", {"uses": SETUP_UV, "with": {"enable-cache": "auto"}}),
        {NO_CACHE},
    ),
    "proof-setup-uv-with-its-default-cache": (
        _add_job(PROOF_FILE, {"uses": SETUP_UV}),
        {NO_CACHE, PROOF_JOBS},
    ),
    "release-setup-python-with-a-cache": (
        _add_job("release.yml", {"uses": SETUP_PYTHON, "with": {"cache": "pip"}}),
        {NO_CACHE},
    ),
    "release-setup-uv-without-a-cache": (
        _add_job("release.yml", {"uses": SETUP_UV, "with": {"enable-cache": "false"}}),
        set(),
    ),
    # The script that holds the key. It has no reviewed copy.
    "key-file-not-removed": (_edit_key_script(f"{KEY_TRAP}\n", ""), {KEY_REMOVED}),
    "key-file-removed-only-on-error": (
        _edit_key_script(KEY_TRAP, KEY_TRAP.replace("EXIT", "ERR")),
        {KEY_REMOVED},
    ),
    "key-file-created-before-the-trap": (_create_the_key_file_before_the_trap, {KEY_REMOVED}),
    "key-script-execs-the-command": (_edit_key_script('\n"$@"\n', '\nexec "$@"\n'), {KEY_REMOVED}),
    # The rules stated by name for #2181. Where a rule of this file's design covers the same
    # change, both fail.
    **{
        f"{key[1]}-{setting}-on-a-step-copies-updated": (
            _with_copies_updated(_set_step(key, label, **{setting: value})),
            {guard, *(also if setting != "shell" else also - {CHECKED})}
            | ({SAME_PUSH} if key == PROOF and setting != "if" else set()),
        )
        for key, label, also in (
            (RELEASE, RELEASE_CHECK, {KNOWN_KEYS, CHECKED}),
            (REPIN, "Check the repin bundle", {KNOWN_KEYS, CHECKED}),
            (PROOF, PROOF_DRY_RUN, {KNOWN_KEYS, CHECKED}),
            (SOURCE, SOURCE_STEP["name"], set()),
        )
        for setting, value, guard in (
            ("if", "always()", NO_SKIP),
            # Even written as false: a later edit of the value would be a smaller change.
            ("continue-on-error", "false", NO_SKIP),
            ("shell", "bash {0}", DEFAULT_SHELL),
        )
    },
    "proof-job-continue-on-error-copies-updated": (
        _with_copies_updated(_set_job(PROOF, **{"continue-on-error": "true"})),
        {NO_SKIP, KNOWN_KEYS},
    ),
    "release-job-strategy-copies-updated": (
        _with_copies_updated(_set_job(RELEASE, strategy={"matrix": {"n": ["1", "2"]}})),
        {NO_SKIP, KNOWN_KEYS},
    ),
    "repin-job-defaults-copies-updated": (
        _with_copies_updated(_set_job(REPIN, defaults={"run": {"shell": "sh"}})),
        {DEFAULT_SHELL, KNOWN_KEYS},
    ),
    "release-workflow-defaults-copies-updated": (
        _with_copies_updated(_set_workflow("release.yml", "defaults", {"run": {"shell": "sh"}})),
        {DEFAULT_SHELL, KNOWN_KEYS},
    ),
    "proof-second-trigger-copies-updated": (
        _with_copies_updated(
            _set_workflow(PROOF_FILE, "on", {"workflow_dispatch": "", "push": ""})
        ),
        {PROOF_BY_HAND},
    ),
    "proof-workflow-write-permission-copies-updated": (
        _with_copies_updated(_set_workflow(PROOF_FILE, "permissions", {"contents": "write"})),
        {PROOF_READ_ONLY},
    ),
    "proof-job-write-permission-copies-updated": (
        _with_copies_updated(_set_job(PROOF, permissions="write-all")),
        {PROOF_READ_ONLY},
    ),
    "source-job-write-permission-copies-updated": (
        _with_copies_updated(_set_job(SOURCE, permissions={"contents": "write"})),
        {PROOF_READ_ONLY},
    ),
    "bundle-job-write-permission-copies-updated": (
        _with_copies_updated(_set_job(BUNDLE, permissions={"contents": "write"})),
        {PROOF_READ_ONLY},
    ),
    "proof-push-without-the-script-copies-updated": (
        _with_copies_updated(_set_step(PROOF, PROOF_DRY_RUN, run=THE_PUSH.replace(WITH_KEY, ""))),
        {PROOF_KEY_CHECK, PROOF_PUSH, PLACEMENT, COMMANDS, SAME_PUSH},
    ),
    "key-checked-after-the-command": (_check_the_key_after_the_command, {PROOF_KEY_CHECK}),
    "key-check-only-warns": (_edit_key_script("  exit 1\n", "  true\n"), {PROOF_KEY_CHECK}),
    "key-gets-a-default-before-the-check": (
        _edit_key_script("set -euo pipefail\n", "set -euo pipefail\n: ${DEPLOY_KEY:=none}\n"),
        {PROOF_KEY_CHECK},
    ),
    # In each, the test of DEPLOY_KEY and an `exit 1` are still there.
    **{
        f"key-check-{name}": (_edit_key_script(old, new), {PROOF_KEY_CHECK})
        for name, old, new in (
            ("exits-0-first", "  exit 1\n", "  exit 0\n  exit 1\n"),
            ("exits-0-after-the-message", 'RELEASE_DEPLOY_KEY"\n', 'RELEASE_DEPLOY_KEY"; exit 0\n'),
            ("exit-1-never-runs", "  exit 1\n", "fi\nif false; then\n  exit 1\n"),
            ("exit-1-in-the-else", "  exit 1\n", "else\n  exit 1\n"),
            ("after-an-exit-0", THE_KEY_CHECK, f"exit 0\n{THE_KEY_CHECK}"),
        )
    },
    **{
        f"{key[1]}-job-if-{name}-copies-updated": (
            _with_copies_updated(_set_job(key, **{"if": condition})),
            {PROOF_REPOSITORY},
        )
        for key in (PROOF, SOURCE, BUNDLE)
        for name, condition in (
            ("false", "false"),
            ("other-repository", "github.repository == 'someone/cli-agent-orchestrator'"),
            ("extra-condition", f"{THIS_REPOSITORY} && github.run_attempt == '2'"),
        )
    },
    "every-push-over-https-copies-updated": (
        _with_copies_updated(_push_over_https_everywhere),
        {PROOF_SSH},
    ),
    "proof-push-over-https-copies-updated": (
        _with_copies_updated(_set_env(PROOF, PROOF_DRY_RUN, "REMOTE", HTTPS_REMOTE)),
        {PROOF_SSH, SAME_PUSH},
    ),
    "proof-reads-another-remote-copies-updated": (
        _with_copies_updated(_add_step(PROOF, READ_STEP, before=PROOF_DRY_RUN)),
        {PROOF_SSH, COMMANDS},
    ),
    # In each, a key outside the environment would no longer be reported, or not fail the run.
    **{
        f"source-{name}-copies-updated": (_with_copies_updated(change), {PROOF_SOURCE})
        for name, change in (
            ("strict-exits-0", _edit_source("  exit 1\n", "  exit 0\n")),
            ("exits-0-first", _edit_source('if [ "$KEY_OUTSIDE"', 'exit 0\nif [ "$KEY_OUTSIDE"')),
            ("is-told-no", _set_env(SOURCE, SOURCE_STEP["name"], "KEY_OUTSIDE", "false")),
            ("in-a-container", _set_job(SOURCE, container=IMAGE)),
            ("job-env-bash-env", _set_job(SOURCE, env=BASH_ENV)),
            ("self-hosted", _set_job(SOURCE, **{"runs-on": "self-hosted"})),
            ("step-before", _add_step(SOURCE, SCRIPT_STEP, before=SOURCE_STEP["name"])),
            ("not-needed-by-the-proof", _set_job(PROOF, needs=["build-bundle"])),
        )
    },
    # Places that hold no reviewed copy.
    "proof-third-job": (_add_job(PROOF_FILE, SCRIPT_STEP), {PROOF_JOBS}),
    "key-in-another-workflows-env": (
        lambda tree: tree.workflows.update({"extra.yml": {"env": {"K": KEY_VALUE}}}),
        {the_key_is_named_only_inside_jobs},
    ),
    "wholesale-read-in-another-workflow": (
        _add_job("extra.yml", {"run": "echo '${{ toJSON(secrets) }}'"}),
        {no_workflow_reads_secrets_wholesale},
    ),
    "key-in-a-composite-action": (
        _name_the_key_in_a_composite_action,
        {no_composite_action_names_the_key},
    ),
}


def _failing_guards(tree: Tree) -> Set[str]:
    failed = set()
    for guard in GUARDS:
        try:
            guard(tree)
        except AssertionError:
            failed.add(guard.__name__)
    return failed


@pytest.mark.parametrize("file", ["release.yml", "repin-agent-plugin.yml"])
def test_the_cache_guard_sees_the_setup_uv_on_disk(file):
    """The jobs that run setup-uv are not in the reviewed copies the variants start from."""
    tree = _tree_on_disk()
    steps = [step for job in tree.workflows[file]["jobs"].values() for step in job["steps"]]
    (setup,) = [step for step in steps if _uses(step, "astral-sh/setup-uv")]
    del setup["with"]["enable-cache"]
    assert _failing_guards(tree) == {NO_CACHE.__name__}


@pytest.mark.parametrize(("ending", "refused"), [("\r\n", False), ("\r", True)])
def test_a_lone_cr_in_a_file_on_disk_reaches_the_guard(ending, refused, tmp_path, monkeypatch):
    for file, text in _reviewed_tree().texts.items():
        (tmp_path / file).write_bytes(text.replace("\n", ending).encode())
    monkeypatch.setitem(globals(), "WORKFLOWS", tmp_path)
    assert _failing_guards(_tree_on_disk()) == ({LONE_CR.__name__} if refused else set())


def test_a_quoted_number_in_a_reviewed_copy_passes_the_guards(monkeypatch):
    options = {"type": "choice", "options": ["1e3", "0o17", "1E3", "1e+20"]}
    trigger = {"workflow_dispatch": {"inputs": {"x": options}}}
    pin = {**WORKFLOW_PINS["release.yml"], "on": trigger}
    monkeypatch.setitem(WORKFLOW_PINS, "release.yml", pin)
    assert _failing_guards(_reviewed_tree()) == set()


@pytest.mark.parametrize("name", VARIANTS)
def test_a_variant_fails_exactly_the_expected_guards(name):
    mutate, expected = VARIANTS[name]
    tree = _reviewed_tree()
    mutate(tree)
    assert _failing_guards(tree) == {guard.__name__ for guard in expected}


@pytest.mark.parametrize("guard", GUARDS, ids=lambda guard: guard.__name__)
def test_every_guard_has_a_variant_that_no_other_guard_catches(guard):
    assert {guard} in [expected for _, expected in VARIANTS.values()]


@pytest.mark.parametrize(
    ("actual", "shown", "not_shown"),
    [
        pytest.param(
            {"env": {"A": "1"}, "steps": [{"name": "one"}, {"name": "two", "run": "x"}]},
            [
                "step 1 (expected 'two', actual 'two'), key 'run'\n",
                "Expected:\n<absent>\nActual:\n'x'",
            ],
            ["one", "'A'"],
            id="changed-step",
        ),
        pytest.param(
            {"env": {"A": "1"}, "steps": [{"name": "one"}, {"name": "two"}, {"uses": "a/b@c"}]},
            ["step 2 (expected '<absent>', actual 'a/b@c')", "Expected:\n<absent>"],
            ["one", "two", "'A'"],
            id="added-step",
        ),
        pytest.param(
            {"env": {"A": "1"}, "steps": [{"name": "one"}]},
            ["step 1 (expected 'two', actual '<absent>')", "Actual:\n<absent>"],
            ["one", "'A'"],
            id="removed-step",
        ),
        pytest.param(
            {"env": {"A": "2"}, "steps": [{"name": "one"}]},
            ["key 'env'", "{'A': '1'}", "{'A': '2'}"],
            ["one", "two"],
            id="changed-key-before-a-removed-step",
        ),
        pytest.param(
            {"env": {"A": "1"}, "steps": [{"name": "one"}, {"name": "two"}], "container": "x"},
            ["key 'container'", "Expected:\n<absent>", "Actual:\n'x'"],
            ["one", "two", "'A'"],
            id="added-key",
        ),
        pytest.param(
            {
                "env": {"A": "1"},
                "steps": [{"name": "one"}, {"name": "two"}],
                "container": "<absent>",
            },
            ["key 'container'", "Expected:\n<absent>", "Actual:\n'<absent>'"],
            ["one", "two", "'A'"],
            id="added-key-that-reads-absent",
        ),
    ],
)
def test_a_pin_failure_shows_the_first_difference_and_nothing_else(actual, shown, not_shown):
    pin = {"env": {"A": "1"}, "steps": [{"name": "one"}, {"name": "two"}]}
    with pytest.raises(AssertionError) as failure:
        assert_matches_pin("x.yml: job 'j'", pin, actual)
    message = str(failure.value)
    assert message.startswith("x.yml: job 'j' ")
    for text in shown:
        assert text in message
    for text in not_shown:
        assert text not in message.split("\nIf the change")[0]


@pytest.mark.parametrize(
    ("change", "shown"),
    [
        pytest.param(
            {"uses": "a/b@new"},
            "key 'uses'\nExpected:\n'a/b@old'\nActual:\n'a/b@new'\n",
            id="uses",
        ),
        pytest.param(
            {"with": {"tag": "v1", "notes": "false"}},
            "key 'with'\nExpected:\n{'tag': 'v1', 'notes': 'true'}\n"
            "Actual:\n{'tag': 'v1', 'notes': 'false'}\n",
            id="nested-with-value",
        ),
    ],
)
def test_a_pin_failure_names_the_key_that_differs_in_a_step_of_the_same_name(change, shown):
    step = {"name": "one", "uses": "a/b@old", "with": {"tag": "v1", "notes": "true"}}
    with pytest.raises(AssertionError) as failure:
        assert_matches_pin("x.yml: job 'j'", {"steps": [step]}, {"steps": [{**step, **change}]})
    assert (
        f"; first difference: step 0 (expected 'one', actual 'one'), {shown}If the change"
        in str(failure.value)
    )


# `python3 scripts/X.py` puts scripts/ first on sys.path, so a file or package there with
# the name of any module that the step imports, directly or through the standard library,
# runs with the key. The rules below close that: scripts/ tracks no bytecode or extension
# module, no entry in it has a standard-library name, and every module in it that the step
# scripts import, at any depth, has its own code-owner line.
SCRIPTS = REPO_ROOT / "scripts"
CODEOWNERS = REPO_ROOT / ".github" / "CODEOWNERS"
GATE_OWNER = "@awslabs/multiq"
# The word python as a command, not inside a name such as scripts/python_tool.py.
PYTHON_WORD = re.compile(r"(?<![\w./-])python\d*(?![\w.-])")
STEP_SCRIPT = re.compile(r"\bpython3 scripts/(\w+)\.py(?= |$)")
IMPORTABLE_SUFFIXES = tuple(importlib.machinery.all_suffixes())
COMPILED_SUFFIXES = (
    *importlib.machinery.BYTECODE_SUFFIXES,
    *importlib.machinery.EXTENSION_SUFFIXES,
)
# The key jobs run the runner's own python3, which can be newer than the Python running these
# tests. So also ban modules that 3.13 and 3.14 added, ``_wmi`` (``platform`` tries it, and
# 3.12 does not list it), and what Ubuntu's sitecustomize may import: apport's excepthook
# imports apport, problem_report and apt on an uncaught error.
LATER_OR_RUNNER_NAMES = {
    *("annotationlib", "compression", "_colorize", "_pyrepl", "_py_warnings", "_zstd"),
    *("_interpreters", "_interpqueues", "_interpchannels", "_opcode_metadata", "_suggestions"),
    *("_android_support", "_apple_support", "_ast_unparse", "_hmac", "_ios_support"),
    *("_remote_debugging", "_types", "_sysconfig", "_wmi"),
    *("sitecustomize", "usercustomize", "apport", "apport_python_hook", "problem_report"),
    *("apt", "apt_pkg", "aptsources"),
}
# Imports that a static walk cannot follow.
DYNAMIC_IMPORT_MODULES = {"importlib", "runpy", "pkgutil", "zipimport", "builtins"}
DYNAMIC_IMPORT_CALLS = {"__import__", "exec", "eval", "compile"}
IMPORT_STATE = {"path", "meta_path", "path_hooks", "path_importer_cache", "modules"}
STEP_MODULES = {
    *("release_commit", "push_repin", "verify_release_bundle"),
    *("release_preflight", "bump_version"),
}


def _step_scripts() -> Set[str]:
    return {name for run in KEY_COMMANDS | CHECK_COMMANDS for name in STEP_SCRIPT.findall(run)}


def _module_name(entry: Path) -> str | None:
    """The name that ``import`` finds ``entry`` by, or None if it cannot import it."""
    if entry.name == "__pycache__":
        return None
    if entry.is_dir():
        return entry.name
    # Any extension module counts, not only this platform's: the runner is Linux.
    if entry.name.endswith((*IMPORTABLE_SUFFIXES, ".so", ".pyd")):
        return entry.name.split(".", 1)[0]
    return None


def _local_entries(scripts: Path, name: str) -> List[Path]:
    """Every entry in ``scripts`` that ``import name`` could load.

    Python prefers a package, then an extension module, then source, then bytecode, so all
    of them count: a decoy beside an owned ``X.py`` would win.
    """
    return sorted(entry for entry in scripts.iterdir() if _module_name(entry) == name)


def _imported_names(source: Path) -> Tuple[Set[str], List[str]]:
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    names: Set[str] = set()
    dynamic: List[str] = []
    for node in ast.walk(tree):
        where = f"{source.name}:{getattr(node, 'lineno', '?')}"
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
            if any(alias.name == "sys" and alias.asname for alias in node.names):
                dynamic.append(f"{where}: import sys as another name")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
            if node.module == "sys" and {alias.name for alias in node.names} & IMPORT_STATE:
                dynamic.append(f"{where}: from sys import its import state")
        elif isinstance(node, ast.Name) and node.id in DYNAMIC_IMPORT_CALLS:
            dynamic.append(f"{where}: {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr == "__import__":
            dynamic.append(f"{where}: .__import__")
        elif (
            isinstance(node, ast.Attribute)
            and node.attr in IMPORT_STATE
            and isinstance(node.value, ast.Name)
            and node.value.id == "sys"
        ):
            dynamic.append(f"{where}: sys.{node.attr}")
    dynamic.extend(
        f"{source.name}: imports {name}" for name in sorted(names & DYNAMIC_IMPORT_MODULES)
    )
    return names, dynamic


def _step_module_closure(scripts: Path, roots: Set[str]) -> Tuple[Dict[str, List[Path]], List[str]]:
    """Every entry in ``scripts`` that the root scripts import, at any depth."""
    found: Dict[str, List[Path]] = {}
    dynamic: List[str] = []
    pending = sorted(roots)
    while pending:
        name = pending.pop()
        if name in found:
            continue
        entries = _local_entries(scripts, name)
        if not entries:
            continue
        found[name] = entries
        for entry in entries:
            if entry.is_dir():
                sources = sorted(entry.rglob("*.py"))
            elif entry.suffix == ".py":
                sources = [entry]
            else:
                dynamic.append(f"{entry.name}: not Python source, so its imports cannot be read")
                sources = []
            for source in sources:
                names, uses = _imported_names(source)
                dynamic.extend(uses)
                pending.extend(sorted(names - found.keys()))
    return found, dynamic


def _unowned(scripts: Path, codeowners_text: str, modules: Dict[str, List[Path]]) -> List[str]:
    """Each entry that lacks exactly one CODEOWNERS line naming only the gate owner."""
    lines: Dict[str, List[List[str]]] = {}
    for line in codeowners_text.splitlines():
        if parts := line.split("#", 1)[0].split():
            lines.setdefault(parts[0], []).append(parts[1:])
    wanted = {
        f"/scripts/{entry.relative_to(scripts).as_posix()}{'/' if entry.is_dir() else ''}"
        for entries in modules.values()
        for entry in entries
    }
    return sorted(path for path in wanted if lines.get(path) != [[GATE_OWNER]])


def _shadow_names() -> Set[str]:
    names = set(sys.stdlib_module_names) | LATER_OR_RUNNER_NAMES
    system = Path("/usr/bin/python3")
    if sys.platform == "linux" and system.is_file():
        # On a GitHub runner this is the python3 that the key jobs run.
        listed = subprocess.run(
            [str(system), "-I", "-c", "import sys; print(*sys.stdlib_module_names)"],
            capture_output=True,
            text=True,
            check=False,
        )
        if listed.returncode == 0:
            names |= set(listed.stdout.split())
    return names


def _stdlib_named(scripts: Path) -> List[str]:
    names = _shadow_names()
    return sorted(entry.name for entry in scripts.iterdir() if _module_name(entry) in names)


def _compiled_in(tracked: List[str]) -> List[str]:
    return sorted(
        path
        for path in tracked
        if "__pycache__" in path.split("/") or path.endswith(COMPILED_SUFFIXES)
    )


def test_the_key_steps_run_three_scripts():
    for run in KEY_COMMANDS | CHECK_COMMANDS:
        assert len(PYTHON_WORD.findall(run)) == len(STEP_SCRIPT.findall(run)), (
            f"{run!r} runs Python in a form STEP_SCRIPT does not read; "
            "write it as `python3 scripts/<name>.py ...` or widen STEP_SCRIPT"
        )
    assert _step_scripts() == {"release_commit", "push_repin", "verify_release_bundle"}


def test_scripts_tracks_no_bytecode_or_extension_module():
    tracked = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z", "--", "scripts"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    assert _compiled_in(tracked) == [], (
        "an unchecked-hash .pyc in scripts/__pycache__ runs instead of the owned .py beside "
        "it, in the step with the release key; commit only source to scripts/"
    )


def test_no_entry_in_scripts_has_a_standard_library_name():
    assert _stdlib_named(SCRIPTS) == [], (
        "the release-key steps run `python3 scripts/X.py`, so this entry would load in place "
        "of a standard-library module there; rename it"
    )


def test_every_module_the_key_steps_import_from_scripts_is_code_owned():
    modules, dynamic = _step_module_closure(SCRIPTS, _step_scripts())
    assert dynamic == [], (
        "the release-key scripts must import only with plain import statements, so that "
        "this test can see every module they load"
    )
    assert _unowned(SCRIPTS, CODEOWNERS.read_text(encoding="utf-8"), modules) == [], (
        "each module the release-key scripts import from scripts/ needs one CODEOWNERS line "
        f"naming only {GATE_OWNER} (and an EXPECTED_PATHS entry in test_codeowners_risk.py)"
    )
    assert set(modules) == STEP_MODULES, (
        "the release-key scripts import a different set of modules from scripts/; once each "
        "is owned, update STEP_MODULES"
    )


def _copy_step_scripts(tmp_path: Path) -> Path:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in STEP_MODULES:
        (scripts / f"{name}.py").write_text(
            (SCRIPTS / f"{name}.py").read_text(encoding="utf-8"), encoding="utf-8"
        )
    return scripts


@pytest.mark.parametrize(
    "decoy",
    ["json.py", "argparse.pyc", "subprocess.cpython-312-x86_64-linux-gnu.so", "gettext", "re"],
)
def test_a_standard_library_name_in_scripts_is_caught(tmp_path, decoy):
    scripts = _copy_step_scripts(tmp_path)
    target = scripts / decoy
    if "." in decoy:
        target.write_text("", encoding="utf-8")
    else:
        target.mkdir()
        (target / "__init__.py").write_text("", encoding="utf-8")
    assert _stdlib_named(scripts) == [decoy]


@pytest.mark.parametrize(
    ("importer", "line", "made", "expected"),
    [
        ("push_repin", "import helper\n", "helper.py", "/scripts/helper.py"),
        ("release_preflight", "from helper import x\n", "helper.py", "/scripts/helper.py"),
        ("bump_version", "import helper.sub\n", "helper", "/scripts/helper/"),
        ("release_commit", "def f():\n    import helper\n", "helper.py", "/scripts/helper.py"),
    ],
    ids=["direct", "from-second-level", "package", "inside-a-function"],
)
def test_an_unowned_module_the_key_steps_import_is_caught(tmp_path, importer, line, made, expected):
    scripts = _copy_step_scripts(tmp_path)
    source = scripts / f"{importer}.py"
    source.write_text(source.read_text(encoding="utf-8") + "\n" + line, encoding="utf-8")
    if made.endswith(".py"):
        (scripts / made).write_text("x = 1\n", encoding="utf-8")
    else:
        (scripts / made).mkdir()
        (scripts / made / "__init__.py").write_text("", encoding="utf-8")
    modules, _ = _step_module_closure(scripts, _step_scripts())
    assert _unowned(scripts, CODEOWNERS.read_text(encoding="utf-8"), modules) == [expected]


@pytest.mark.parametrize(
    ("decoy", "expected"),
    [
        (
            "release_commit.cpython-312-x86_64-linux-gnu.so",
            "/scripts/release_commit.cpython-312-x86_64-linux-gnu.so",
        ),
        ("release_commit", "/scripts/release_commit/"),
    ],
    ids=["extension", "package"],
)
def test_a_decoy_beside_an_owned_module_is_caught(tmp_path, decoy, expected):
    scripts = _copy_step_scripts(tmp_path)
    if decoy.endswith(".so"):
        (scripts / decoy).write_bytes(b"")
    else:
        (scripts / decoy).mkdir()
        (scripts / decoy / "__init__.py").write_text("", encoding="utf-8")
    modules, _ = _step_module_closure(scripts, _step_scripts())
    assert _unowned(scripts, CODEOWNERS.read_text(encoding="utf-8"), modules) == [expected]


def test_a_dropped_owner_line_is_caught(tmp_path):
    scripts = _copy_step_scripts(tmp_path)
    modules, _ = _step_module_closure(scripts, _step_scripts())
    text = CODEOWNERS.read_text(encoding="utf-8").replace(
        "/scripts/bump_version.py @awslabs/multiq\n", ""
    )
    assert _unowned(scripts, text, modules) == ["/scripts/bump_version.py"]


@pytest.mark.parametrize(
    "line", ["import importlib\n", "x = __import__('helper')\n", "from runpy import run_path\n"]
)
def test_an_import_the_walk_cannot_follow_is_caught(tmp_path, line):
    scripts = _copy_step_scripts(tmp_path)
    source = scripts / "release_preflight.py"
    source.write_text(source.read_text(encoding="utf-8") + "\n" + line, encoding="utf-8")
    _, dynamic = _step_module_closure(scripts, _step_scripts())
    assert len(dynamic) == 1 and dynamic[0].startswith("release_preflight.py"), dynamic


@pytest.mark.parametrize(
    "path",
    [
        "scripts/__pycache__/release_commit.cpython-312.pyc",
        "scripts/release_commit.pyc",
        "scripts/helper.cpython-312-x86_64-linux-gnu.so",
        "scripts/pkg/__pycache__/x.cpython-314.pyc",
    ],
)
def test_tracked_bytecode_in_scripts_is_caught(path):
    assert _compiled_in(["scripts/release_commit.py", path, ""]) == [path]


@pytest.mark.parametrize(
    "decoy",
    [
        "annotationlib.py",
        "compression",
        "_colorize.py",
        "apport.py",
        "problem_report.py",
        "_wmi.py",
    ],
)
def test_a_name_from_a_newer_python_or_the_runner_is_caught(tmp_path, decoy):
    scripts = _copy_step_scripts(tmp_path)
    if decoy.endswith(".py"):
        (scripts / decoy).write_text("", encoding="utf-8")
    else:
        (scripts / decoy).mkdir()
    assert _stdlib_named(scripts) == [decoy]


@pytest.mark.parametrize("harmless", ["token.sh", "json.toml", "re.md", "bump_version.toml"])
def test_a_file_python_cannot_import_is_not_flagged(tmp_path, harmless):
    scripts = _copy_step_scripts(tmp_path)
    (scripts / harmless).write_text("", encoding="utf-8")
    modules, dynamic = _step_module_closure(scripts, _step_scripts())
    assert _stdlib_named(scripts) == []
    assert dynamic == []
    assert set(modules) == STEP_MODULES


@pytest.mark.parametrize(
    "line",
    [
        "exec('import helper')\n",
        "eval('1')\n",
        "import builtins\nbuiltins.__import__('helper')\n",
        "sys.modules['importlib'].import_module('helper')\n",
        "sys.path.insert(0, '/elsewhere')\n",
        "from sys import path\n",
        "import sys as s\n",
    ],
    ids=["exec", "eval", "builtins", "sys-modules", "sys-path", "from-sys", "sys-as"],
)
def test_another_import_the_walk_cannot_follow_is_caught(tmp_path, line):
    scripts = _copy_step_scripts(tmp_path)
    source = scripts / "release_preflight.py"
    source.write_text(source.read_text(encoding="utf-8") + "\n" + line, encoding="utf-8")
    _, dynamic = _step_module_closure(scripts, _step_scripts())
    assert dynamic and all(use.startswith("release_preflight.py") for use in dynamic), dynamic


@pytest.mark.parametrize(
    "extra",
    [
        "/scripts/release_commit.py @evil @awslabs/multiq\n",
        "/scripts/release_commit.py @awslabs/multiq not-an-owner\n",
        "/scripts/release_commit.py @awslabs/multiq\n",
    ],
    ids=["second-owner", "invalid-owner", "duplicate-line"],
)
def test_a_second_owner_or_line_is_caught(tmp_path, extra):
    scripts = _copy_step_scripts(tmp_path)
    modules, _ = _step_module_closure(scripts, _step_scripts())
    text = CODEOWNERS.read_text(encoding="utf-8") + extra
    assert _unowned(scripts, text, modules) == ["/scripts/release_commit.py"]


@pytest.mark.parametrize(
    "run",
    [
        "python3 -u scripts/new_tool.py --x",
        "python3 ./scripts/new_tool.py --x",
        "python3 scripts/new-tool.py --x",
        "python scripts/new_tool.py",
    ],
)
def test_a_python_command_step_script_cannot_read_is_noticed(run):
    assert len(PYTHON_WORD.findall(run)) != len(STEP_SCRIPT.findall(run))


def test_a_bare_python_command_is_read():
    assert STEP_SCRIPT.findall("python3 scripts/new_tool.py") == ["new_tool"]


def test_python_inside_a_script_name_is_not_a_second_command():
    run = "python3 scripts/python_tool.py --x"
    assert len(PYTHON_WORD.findall(run)) == len(STEP_SCRIPT.findall(run)) == 1
