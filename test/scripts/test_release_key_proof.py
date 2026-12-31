"""What can use ``RELEASE_DEPLOY_KEY``, in every workflow file.

The key can push to ``main`` past branch protection. Three jobs get it: ``release``
in release.yml, ``regenerate-agent-plugin`` in repin-agent-plugin.yml, and ``proof``
in release-key-proof.yml, which only proves that the key works and pushes nothing. A
fourth, ``source`` in release-key-proof.yml, learns only whether a secret of that name
is visible outside the ``release-deploy`` environment.

Each of those jobs, and everything outside ``jobs`` in their three files, must equal the
reviewed copy in ``test/_support/release_key_pins.py``. The other guards cover what a
copy cannot: jobs that have none, and rules about the key that still hold when a copy
is updated. None of them reads the scripts that the jobs run.
"""

from __future__ import annotations

import inspect
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from test._support.release_key_pins import JOB_PINS, WORKFLOW_PINS, assert_matches_pin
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
from typing import Any, Callable, Dict, Set, Tuple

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
THE_PUSH = "git push --dry-run origin HEAD:refs/heads/release-key-proof-dry-run"
THE_KEY_CHECK = """\
if [ "$KEY_PRESENT" != "true" ]; then
  echo "::error::RELEASE_DEPLOY_KEY is empty in the release-deploy environment"
  exit 1
fi"""
THE_SSH_CHECK = """\
url="$(git remote get-url origin)"
case "$url" in
  git@github.com:*) echo "origin is $url" ;;
  *) echo "::error::origin is $url, not an SSH remote; the key was not used"; exit 1 ;;
esac"""
THIS_REPOSITORY = "github.repository == 'awslabs/cli-agent-orchestrator'"
READERS: Set[Tuple[str, str]] = {
    ("release.yml", "release"),
    ("repin-agent-plugin.yml", "regenerate-agent-plugin"),
    (PROOF_FILE, "proof"),
    # Reads only whether the secret is set, outside the environment.
    (PROOF_FILE, "source"),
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
    """What the guards read: the workflows, the composite actions and the reviewed copies.

    ``texts`` holds the workflows as written, for what parsing drops. Only a variant that
    is about the text keeps it in step with ``workflows``.
    """

    texts: Dict[str, str]
    workflows: Dict[str, Dict[str, Any]]
    actions: Dict[str, str]
    job_pins: Dict[Tuple[str, str], Dict[str, Any]]
    workflow_pins: Dict[str, Dict[str, Any]]

    def job(self, file: str, name: str) -> Dict[str, Any]:
        return self.workflows[file]["jobs"][name]

    def readers(self) -> Set[Tuple[str, str]]:
        return {
            (file, name)
            for file, document in self.workflows.items()
            for name in _key_readers(document)
        }

    def key_file_texts(self) -> Dict[str, str]:
        """The text of each file that holds a job with a reviewed copy, or needs one."""
        files = {file for file, _ in self.readers() | set(self.job_pins)}
        return {file: text for file, text in self.texts.items() if file in files}

    def accept_as_reviewed(self) -> None:
        """Update every reviewed copy to match the workflows, as a PR author could."""
        self.job_pins = {key: deepcopy(self.job(*key)) for key in self.readers()}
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
    )


def _reviewed_tree() -> Tree:
    """The reviewed copies alone, as workflows and as pins, for a test to change.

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
    return Tree(texts, workflows, {}, deepcopy(JOB_PINS), deepcopy(WORKFLOW_PINS))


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


def the_key_goes_only_to_checkout_and_only_in_the_environment(tree: Tree) -> None:
    """Holds for the reviewed copies too: updating one does not allow a second use.

    A job in ``release-deploy`` gives the key to one checkout, as ``ssh-key``. Any other
    job gives it to none. Apart from that, a step's ``env`` may ask whether it is set.
    """
    for file, name in sorted(tree.readers()):
        job = tree.job(file, name)
        checkouts = 0
        other_uses = _key_expressions({k: v for k, v in job.items() if k != "steps"})
        for step in job.get("steps", []):
            rest = dict(step)
            inputs = dict(step.get("with") or {})
            if (
                str(step.get("uses", "")).startswith("actions/checkout@")
                and inputs.get("ssh-key") == KEY_VALUE
            ):
                checkouts += 1
                del inputs["ssh-key"]
            rest["with"] = inputs
            env = step.get("env") or {}
            rest["env"] = {k: v for k, v in env.items() if v != KEY_IS_SET}
            other_uses += _key_expressions(rest)
        where = f"{file}: job {name!r}"
        assert other_uses == [], f"{where} uses the key outside checkout's ssh-key: {other_uses}"
        allowed = 1 if job.get("environment") == "release-deploy" else 0
        assert checkouts == allowed, (
            f"{where} gives the key to {checkouts} checkout steps, not {allowed} "
            f"(environment: {job.get('environment')!r})"
        )


def no_step_of_a_key_job_can_be_skipped_or_allowed_to_fail(tree: Tree) -> None:
    """Holds for the reviewed copies too. Otherwise the proof's write check could be turned
    off and a read-only key would pass, or a release could go on past a failed refusal.

    A job's own ``if`` is allowed here: it decides whether any of the job runs. The rule on
    where the proof workflow runs fixes it for ``source`` and ``proof``.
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
    """Holds for the reviewed copies too. ``proof`` inherits the workflow's read access."""
    document = tree.workflows[PROOF_FILE]
    found = {
        "the workflow": document.get("permissions"),
        **{f"job {name!r}": job.get("permissions") for name, job in document["jobs"].items()},
    }
    allowed = {"the workflow": {"contents": "read"}, "job 'proof'": None, "job 'source'": {}}
    for where, permissions in allowed.items():
        assert found.get(where) == permissions, (
            f"{PROOF_FILE} may hold no write permission: {where} must have "
            f"permissions {permissions}, not {found.get(where)}"
        )


def the_proof_workflow_runs_only_in_this_repository(tree: Tree) -> None:
    """Holds for the reviewed copies too. A skipped job does not make the run red, so any
    other ``if`` could turn the proof off unseen. ``proof`` needs ``source``, so skipping
    ``source`` skips both.
    """
    jobs = tree.workflows[PROOF_FILE]["jobs"]
    for name in ("source", "proof"):
        condition = jobs.get(name, {}).get("if")
        assert condition == THIS_REPOSITORY, (
            f"{PROOF_FILE}: job {name!r} must run in this repository and only there: "
            f"its `if` must be {THIS_REPOSITORY!r}, not {condition!r}"
        )


def the_proof_checks_that_the_key_is_set_before_its_checkout(tree: Tree) -> None:
    """Holds for the reviewed copies too. An empty key makes ``actions/checkout`` fall back
    to the workflow token over HTTPS, so the proof must stop before that.

    The whole ``run`` is compared, so an ``exit 0`` or a branch that is never taken fails.
    """
    rule = f"{PROOF_FILE}: job 'proof' must fail on an empty key before its checkout"
    steps = tree.workflows[PROOF_FILE]["jobs"].get("proof", {}).get("steps", [])
    checks = [i for i, step in enumerate(steps) if KEY_IS_SET in (step.get("env") or {}).values()]
    actions = [i for i, step in enumerate(steps) if "uses" in step]
    assert checks, f"{rule}: no step checks that the key is set"
    assert checks[0] < min(
        actions, default=len(steps)
    ), f"{rule}: the check is step {checks[0]}, and step {actions[0]} already uses an action"
    check = steps[checks[0]]
    assert check["env"] == {"KEY_PRESENT": KEY_IS_SET}, f"{rule}: its env is {check['env']}"
    assert (
        str(check.get("run", "")).strip() == THE_KEY_CHECK
    ), f"{rule}: the check must run exactly this, and nothing else:\n{THE_KEY_CHECK}"


def the_proof_checks_that_the_remote_is_ssh_before_it_uses_the_key(tree: Tree) -> None:
    """Holds for the reviewed copies too. Over HTTPS, the read and the dry-run push would
    use the workflow token, and say nothing about the key.

    The whole ``run`` is compared, as for the empty-key check.
    """
    rule = f"{PROOF_FILE}: job 'proof' must fail on a remote that is not SSH before it uses the key"
    steps = tree.workflows[PROOF_FILE]["jobs"].get("proof", {}).get("steps", [])
    runs = [str(step.get("run", "")).strip() for step in steps]
    assert (
        THE_SSH_CHECK in runs
    ), f"{rule}: no step runs exactly this, and nothing else:\n{THE_SSH_CHECK}"
    check = runs.index(THE_SSH_CHECK)
    uses = [i for i, run in enumerate(runs) if "ls-remote" in run or "push" in run]
    assert check < min(
        uses, default=len(runs)
    ), f"{rule}: the check is step {check}, and step {uses[0]} already uses the key"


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


def the_proof_workflow_has_only_the_source_and_proof_jobs(tree: Tree) -> None:
    """A job that does not name the key has no reviewed copy, so it is refused here."""
    assert set(tree.workflows[PROOF_FILE]["jobs"]) == {"source", "proof"}


def the_proof_workflow_names_no_other_secret(tree: Tree) -> None:
    """Holds for the reviewed copies too."""
    text = yaml.safe_dump(tree.workflows[PROOF_FILE])
    assert secret_names(text, PROOF_FILE) == {"release_deploy_key"}


def the_proof_uses_the_checkout_the_release_uses(tree: Tree) -> None:
    """Otherwise a green proof says nothing about the checkout that will do the release."""
    used = {
        file: [
            step["uses"]
            for step in tree.workflows[file]["jobs"].get(name, {}).get("steps", [])
            if str(step.get("uses", "")).startswith("actions/checkout@")
        ]
        for file, name in ((PROOF_FILE, "proof"), ("release.yml", "release"))
    }
    assert used[PROOF_FILE] == used["release.yml"]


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
    the_key_goes_only_to_checkout_and_only_in_the_environment,
    no_step_of_a_key_job_can_be_skipped_or_allowed_to_fail,
    every_step_of_a_key_job_keeps_the_default_shell,
    the_proof_workflow_starts_only_by_hand,
    the_proof_workflow_holds_no_write_permission,
    the_proof_workflow_runs_only_in_this_repository,
    the_proof_checks_that_the_key_is_set_before_its_checkout,
    the_proof_checks_that_the_remote_is_ssh_before_it_uses_the_key,
    the_only_push_named_in_the_proof_workflow_is_the_dry_run,
    the_proof_workflow_has_only_the_source_and_proof_jobs,
    the_proof_workflow_names_no_other_secret,
    the_proof_uses_the_checkout_the_release_uses,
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
PLACEMENT = the_key_goes_only_to_checkout_and_only_in_the_environment
NO_SKIP = no_step_of_a_key_job_can_be_skipped_or_allowed_to_fail
DEFAULT_SHELL = every_step_of_a_key_job_keeps_the_default_shell
PROOF_BY_HAND = the_proof_workflow_starts_only_by_hand
PROOF_READ_ONLY = the_proof_workflow_holds_no_write_permission
PROOF_REPOSITORY = the_proof_workflow_runs_only_in_this_repository
PROOF_KEY_CHECK = the_proof_checks_that_the_key_is_set_before_its_checkout
PROOF_SSH_CHECK = the_proof_checks_that_the_remote_is_ssh_before_it_uses_the_key
PROOF_PUSH = the_only_push_named_in_the_proof_workflow_is_the_dry_run
PROOF_JOBS = the_proof_workflow_has_only_the_source_and_proof_jobs
PROOF_SECRETS = the_proof_workflow_names_no_other_secret
SAME_CHECKOUT = the_proof_uses_the_checkout_the_release_uses

RELEASE = ("release.yml", "release")
SOURCE = (PROOF_FILE, "source")
PROOF = (PROOF_FILE, "proof")
REPIN = ("repin-agent-plugin.yml", "regenerate-agent-plugin")

BASH_ENV = {"BASH_ENV": "$(git push origin HEAD:refs/heads/x >&2)"}
IMAGE = "ghcr.io/someone/image@sha256:" + "b" * 64
SCRIPT_STEP = {"name": "Extra", "run": "python3 scripts/new_code.py"}
CHECKOUT_WITH_KEY = {"uses": "actions/checkout@" + "a" * 40, "with": {"ssh-key": KEY_VALUE}}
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


def _move_key_to_a_later_step(tree: Tree) -> None:
    job = tree.job(*RELEASE)
    del _step(job, "actions/checkout")["with"]["ssh-key"]
    _step(job, "Set up Python")["env"] = {"K": KEY_VALUE}


def _rename_the_release_job(tree: Tree) -> None:
    jobs = tree.workflows["release.yml"]["jobs"]
    jobs["renamed"] = jobs.pop("release")


def _check_the_key_after_the_checkout(tree: Tree) -> None:
    steps = tree.job(*PROOF)["steps"]
    steps.insert(1, steps.pop(steps.index(_step(tree.job(*PROOF), KEY_CHECK_STEP))))


def _remove_the_ssh_check(tree: Tree) -> None:
    job = tree.job(*PROOF)
    job["steps"].remove(_step(job, SSH_CHECK_STEP))


def _check_the_remote_after_the_read(tree: Tree) -> None:
    steps = tree.job(*PROOF)["steps"]
    steps.insert(3, steps.pop(steps.index(_step(tree.job(*PROOF), SSH_CHECK_STEP))))


def _name_the_key_in_a_composite_action(tree: Tree) -> None:
    tree.actions["extra/action.yml"] = "runs:\n  using: composite\n  # RELEASE_DEPLOY_KEY\n"


def _edit_text(file: str, old: str, new: str) -> Mutation:
    """Change the text of a workflow, and read the workflow from it again."""

    def mutate(tree: Tree) -> None:
        assert tree.texts[file].count(old) == 1
        tree.texts[file] = tree.texts[file].replace(old, new)
        tree.workflows[file] = load_workflow(tree.texts[file], file)

    return mutate


def _hide_the_trace_step_behind_a_lone_cr(tree: Tree) -> None:
    """The step is still there for PyYAML, and part of a comment for some other parsers."""
    before = deepcopy(tree.workflows["release.yml"])
    (step,) = re.findall(rf'^ *- "name": "{TRACE_STEP}"\n', tree.texts["release.yml"], re.MULTILINE)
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


# As the reviewed copy has it, so that a new Python version needs no change here.
PYTHON_VERSION = _step(JOB_PINS[RELEASE], "Set up Python")["with"]["python-version"]
PYTHON_INPUT = f'"python-version": "{PYTHON_VERSION}"'
TRACE_STEP = "Refuse a release whose CAO Dojo trace is missing or stale"
KEY_CHECK_STEP = "The environment provides the key"
SSH_CHECK_STEP = "The checkout used SSH"
WRITE_CHECK_STEP = "The key can write (dry run, nothing is pushed)"
GIT_PUSH_STEP = {"name": "Extra", "run": "git push origin HEAD:refs/heads/x"}
KEY_ENV_STEP = {"name": "Extra", "env": {"K": KEY_VALUE}, "run": "echo extra"}

VARIANTS: Dict[str, Tuple[Mutation, Set[Callable[[Tree], None]]]] = {
    # The job around the steps.
    "release-job-env-bash-env": (_set_job(RELEASE, env=BASH_ENV), {JOB}),
    "release-job-env-git-ssh-command": (
        _set_job(RELEASE, env={"GIT_SSH_COMMAND": "scripts/new_code.sh"}),
        {JOB},
    ),
    "release-container": (_set_job(RELEASE, container={"image": IMAGE}), {JOB}),
    # The text a failure prints for a missing key is also a value that YAML can hold.
    "release-container-named-absent": (_set_job(RELEASE, container="<absent>"), {JOB}),
    "release-services": (_set_job(RELEASE, services={"s": {"image": IMAGE}}), {JOB}),
    "release-runs-on": (_set_job(RELEASE, **{"runs-on": ["self-hosted", "x"]}), {JOB}),
    "release-job-defaults": (
        _set_job(RELEASE, defaults={"run": {"shell": "sh"}}),
        {JOB, DEFAULT_SHELL},
    ),
    "release-job-renamed": (_rename_the_release_job, {JOB, KNOWN_READERS, SAME_CHECKOUT}),
    "proof-job-env-bash-env": (_set_job(PROOF, env=BASH_ENV), {JOB}),
    "proof-container": (_set_job(PROOF, container=IMAGE), {JOB}),
    "repin-job-env-bash-env": (_set_job(REPIN, env=BASH_ENV), {JOB}),
    "repin-container": (_set_job(REPIN, container=IMAGE), {JOB}),
    "repin-job-concurrency": (_set_job(REPIN, concurrency="other"), {JOB}),
    "source-in-the-environment": (
        _set_job(SOURCE, environment="release-deploy"),
        {JOB, PLACEMENT},
    ),
    # The steps.
    "release-git-push-step": (_add_step(RELEASE, GIT_PUSH_STEP), {JOB}),
    "release-inserted-step": (_add_step(RELEASE, SCRIPT_STEP, before="Set up uv"), {JOB}),
    "release-run-text": (_set_step(RELEASE, TRACE_STEP, run="make other"), {JOB}),
    "release-step-env": (_set_step(RELEASE, TRACE_STEP, env={"EXTRA": "safe"}), {JOB}),
    "release-working-directory": (
        _set_step(RELEASE, TRACE_STEP, **{"working-directory": "scripts"}),
        {JOB},
    ),
    "release-persist-credentials": (
        _set_input(RELEASE, "actions/checkout", "persist-credentials", "false"),
        {JOB},
    ),
    "release-action-input": (
        _set_input(RELEASE, "Create GitHub Release", "generate_release_notes", "false"),
        {JOB},
    ),
    "release-key-in-a-new-step": (_add_step(RELEASE, KEY_ENV_STEP), {JOB, PLACEMENT}),
    "release-key-moved": (_move_key_to_a_later_step, {JOB, PLACEMENT}),
    "proof-script-step": (_add_step(PROOF, SCRIPT_STEP), {JOB}),
    "repin-script-step": (_add_step(REPIN, SCRIPT_STEP), {JOB}),
    "repin-push-spelled-git-c": (
        _add_step(REPIN, {"name": "Extra", "run": "git -C . push origin HEAD:refs/heads/x"}),
        {JOB},
    ),
    "repin-action-commit": (
        _set_step(REPIN, "astral-sh/setup-uv", uses="astral-sh/setup-uv@" + "a" * 40),
        {JOB},
    ),
    # The workflow around the jobs.
    "release-workflow-env-bash-env": (_add_workflow_env("release.yml", BASH_ENV), {SETTINGS}),
    "proof-workflow-env-bash-env": (_add_workflow_env(PROOF_FILE, BASH_ENV), {SETTINGS}),
    "repin-workflow-env-bash-env": (
        _add_workflow_env("repin-agent-plugin.yml", BASH_ENV),
        {SETTINGS},
    ),
    "release-workflow-defaults": (
        _set_workflow("release.yml", "defaults", {"run": {"shell": "sh"}}),
        {SETTINGS, DEFAULT_SHELL},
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
    "release-python-plain-3.10-copies-updated": (
        _with_copies_updated(_edit_text("release.yml", PYTHON_INPUT, "python-version: 3.10")),
        {PLAIN_VALUES},
    ),
    "release-python-quoted-3.10-copies-updated": (
        _with_copies_updated(_edit_text("release.yml", PYTHON_INPUT, "python-version: '3.10'")),
        set(),
    ),
    "release-python-plain-true-copies-updated": (
        _with_copies_updated(_edit_text("release.yml", PYTHON_INPUT, "python-version: True")),
        {PLAIN_VALUES},
    ),
    "release-python-quoted-true-copies-updated": (
        _with_copies_updated(_edit_text("release.yml", PYTHON_INPUT, "python-version: 'True'")),
        set(),
    ),
    "release-step-behind-a-lone-cr": (_hide_the_trace_step_behind_a_lone_cr, {LONE_CR}),
    "key-behind-a-lone-cr-in-a-new-file": (
        _hide_the_key_behind_a_lone_cr_in_a_new_file,
        {LONE_CR},
    ),
    # A new reader needs a copy of its job and of its workflow, and a line in READERS.
    "new-reader": (
        _add_job("extra.yml", CHECKOUT_WITH_KEY, environment="release-deploy"),
        {JOB, SETTINGS, KNOWN_READERS},
    ),
    "new-reader-copies-updated": (
        _with_copies_updated(
            _add_job("extra.yml", CHECKOUT_WITH_KEY, environment="release-deploy")
        ),
        {KNOWN_READERS},
    ),
    # Rules that updating the reviewed copies does not lift.
    "key-in-a-new-step-copies-updated": (
        _with_copies_updated(_add_step(RELEASE, KEY_ENV_STEP)),
        {PLACEMENT},
    ),
    "key-in-job-env-copies-updated": (
        _with_copies_updated(_set_job(REPIN, env={"K": KEY_VALUE})),
        {PLACEMENT},
    ),
    "key-outside-the-environment-copies-updated": (
        _with_copies_updated(_add_step(SOURCE, CHECKOUT_WITH_KEY)),
        {PLACEMENT},
    ),
    "proof-push-copies-updated": (
        _with_copies_updated(_add_step(PROOF, GIT_PUSH_STEP)),
        {PROOF_PUSH},
    ),
    "proof-push-second-command-copies-updated": (
        _with_copies_updated(
            _set_step(
                PROOF,
                WRITE_CHECK_STEP,
                run=f"{THE_PUSH} && git push origin HEAD:refs/heads/x",
            )
        ),
        {PROOF_PUSH},
    ),
    "proof-other-secret-copies-updated": (
        _with_copies_updated(
            _add_step(PROOF, {"name": "Extra", "run": "echo ${{ secrets.OTHER_TOKEN }}"})
        ),
        {PROOF_SECRETS},
    ),
    "release-checkout-commit-copies-updated": (
        _with_copies_updated(
            _set_step(RELEASE, "actions/checkout", uses="actions/checkout@" + "a" * 40)
        ),
        {SAME_CHECKOUT},
    ),
    **{
        f"{key[1]}-{setting}-on-a-step-copies-updated": (
            _with_copies_updated(_set_step(key, label, **{setting: value})),
            {guard},
        )
        for key, label in (
            (RELEASE, TRACE_STEP),
            (REPIN, "Install the project"),
            (PROOF, WRITE_CHECK_STEP),
            (SOURCE, "Look for the key outside the environment"),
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
        {NO_SKIP},
    ),
    "release-job-strategy-copies-updated": (
        _with_copies_updated(_set_job(RELEASE, strategy={"matrix": {"n": ["1", "2"]}})),
        {NO_SKIP},
    ),
    "repin-job-defaults-copies-updated": (
        _with_copies_updated(_set_job(REPIN, defaults={"run": {"shell": "sh"}})),
        {DEFAULT_SHELL},
    ),
    "release-workflow-defaults-copies-updated": (
        _with_copies_updated(_set_workflow("release.yml", "defaults", {"run": {"shell": "sh"}})),
        {DEFAULT_SHELL},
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
    "proof-key-check-after-checkout-copies-updated": (
        _with_copies_updated(_check_the_key_after_the_checkout),
        {PROOF_KEY_CHECK},
    ),
    "proof-key-check-only-warns-copies-updated": (
        _with_copies_updated(_set_step(PROOF, KEY_CHECK_STEP, run="echo $KEY_PRESENT")),
        {PROOF_KEY_CHECK},
    ),
    # Each still starts with the test of KEY_PRESENT and ends in `exit 1` and `fi`.
    **{
        f"proof-key-check-{name}-copies-updated": (
            _with_copies_updated(
                _set_step(PROOF, KEY_CHECK_STEP, run=THE_KEY_CHECK.replace("  exit 1\n", lines))
            ),
            {PROOF_KEY_CHECK},
        )
        for name, lines in (
            ("exits-0-first", "  exit 0\n  exit 1\n"),
            ("exit-1-never-runs", "fi\nif false; then\n  exit 1\n"),
            ("exit-1-in-the-else", "else\n  exit 1\n"),
        )
    },
    **{
        f"{key[1]}-job-if-{name}-copies-updated": (
            _with_copies_updated(_set_job(key, **{"if": condition})),
            {PROOF_REPOSITORY},
        )
        for key in (PROOF, SOURCE)
        for name, condition in (
            ("false", "false"),
            ("other-repository", "github.repository == 'someone/cli-agent-orchestrator'"),
            ("extra-condition", f"{THIS_REPOSITORY} && github.run_attempt == '2'"),
        )
    },
    "proof-ssh-check-removed-copies-updated": (
        _with_copies_updated(_remove_the_ssh_check),
        {PROOF_SSH_CHECK},
    ),
    "proof-ssh-check-after-the-read-copies-updated": (
        _with_copies_updated(_check_the_remote_after_the_read),
        {PROOF_SSH_CHECK},
    ),
    "proof-ssh-check-only-warns-copies-updated": (
        _with_copies_updated(
            _set_step(PROOF, SSH_CHECK_STEP, run=THE_SSH_CHECK.replace("; exit 1 ;;", " ;;"))
        ),
        {PROOF_SSH_CHECK},
    ),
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


@pytest.mark.parametrize(("ending", "refused"), [("\r\n", False), ("\r", True)])
def test_a_lone_cr_in_a_file_on_disk_reaches_the_guard(ending, refused, tmp_path, monkeypatch):
    for file, text in _reviewed_tree().texts.items():
        (tmp_path / file).write_bytes(text.replace("\n", ending).encode())
    monkeypatch.setitem(globals(), "WORKFLOWS", tmp_path)
    assert _failing_guards(_tree_on_disk()) == ({LONE_CR.__name__} if refused else set())


def test_a_quoted_number_in_a_reviewed_copy_passes_the_guards(monkeypatch):
    env = {"A": "1e3", "B": "0o17", "C": "1E3", "D": "1e+20"}
    pin = {**WORKFLOW_PINS["release.yml"], "env": env}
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
