"""Which publish jobs run on which trigger, decided by EVALUATING the workflows' ``if:``s.

Review on PR #652, N1: a GitHub Release created by ``release.yml`` under ``GITHUB_TOKEN``
never emits ``on: release``, so a release it cut never reached PyPI. The fix is a
``release`` mode for ``publish-to-pypi.yml``'s dispatch, which a MAINTAINER starts from the
tag. It must run the release-event chain with every gate in it: the version check,
TestPyPI, the smoke test, and the ``pypi`` environment's required reviewers.

Nothing in ``release.yml`` may start it (independent review, P2-2, and the user's ruling
"Keep two people"): a dispatch by ``GITHUB_TOKEN`` has the bot as its actor, so
``prevent_self_review`` would exclude nobody and ONE maintainer could ship. With a person
dispatching, a second maintainer must approve.

Substring checks over ``if:`` expressions cannot show that, so this file parses the GitHub
expression subset these workflows use and simulates the job graph, including GitHub's
implicit ``success() &&`` on any ``if:`` without a status function. An identifier the
evaluator does not know fails the test rather than reading as empty.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _load(name: str) -> Dict[Any, Any]:
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert True in document, "PyYAML folds `on:` to True; read the triggers from it"
    return document


# --------------------------------------------------------------------------------------
# A GitHub Actions expression evaluator for the subset these workflows use
# --------------------------------------------------------------------------------------

TOKEN = re.compile(
    r"\s*(?:(?P<op>==|!=|&&|\|\||!|\(|\))|'(?P<str>(?:[^']|'')*)'|(?P<id>[A-Za-z_][\w.\-]*))"
)
STATUS_FUNCTIONS = ("always", "success", "failure", "cancelled")


def _tokens(expression: str) -> List[Tuple[str, str]]:
    text = expression.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    out: List[Tuple[str, str]] = []
    pos = 0
    while pos < len(text):
        if text[pos:].strip() == "":
            break
        match = TOKEN.match(text, pos)
        assert match, f"cannot parse {text[pos:]!r} in {expression!r}"
        pos = match.end()
        if match.group("op"):
            out.append(("op", match.group("op")))
        elif match.group("str") is not None:
            out.append(("str", match.group("str").replace("''", "'")))
        else:
            out.append(("id", match.group("id")))
    return out


class Evaluator:
    def __init__(self, context: Mapping[str, Optional[str]], status: Mapping[str, bool]):
        self.context, self.status = context, status

    def __call__(self, expression: str) -> bool:
        self.tokens, self.i = _tokens(expression), 0
        value = self._or()
        assert self.i == len(self.tokens), f"trailing tokens in {expression!r}"
        return bool(value)

    def _peek(self) -> Optional[Tuple[str, str]]:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def _take(self) -> Tuple[str, str]:
        token = self.tokens[self.i]
        self.i += 1
        return token

    def _or(self) -> Any:
        value = self._and()
        while self._peek() == ("op", "||"):
            self._take()
            right = self._and()
            value = value or right
        return value

    def _and(self) -> Any:
        value = self._unary()
        while self._peek() == ("op", "&&"):
            self._take()
            right = self._unary()
            value = value and right
        return value

    def _unary(self) -> Any:
        if self._peek() == ("op", "!"):
            self._take()
            return not self._unary()
        return self._compare()

    def _compare(self) -> Any:
        left = self._primary()
        if self._peek() in (("op", "=="), ("op", "!=")):
            op = self._take()[1]
            right = self._primary()
            same = _norm(left) == _norm(right)
            return same if op == "==" else not same
        return left

    def _primary(self) -> Any:
        kind, value = self._take()
        if (kind, value) == ("op", "("):
            inner = self._or()
            assert self._take() == ("op", ")")
            return inner
        if kind == "str":
            return value
        assert kind == "id", f"unexpected {value!r}"
        if self._peek() == ("op", "("):
            self._take()
            assert self._take() == ("op", ")")
            assert value in self.status, f"unknown function {value}()"
            return self.status[value]
        assert value in self.context, f"the evaluator does not know {value!r}"
        return self.context[value]


def _norm(value: Any) -> Any:
    # GitHub compares strings case-insensitively, and null equals only null.
    return value.lower() if isinstance(value, str) else value


def _needs(job: Mapping[str, Any]) -> List[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def simulate(
    workflow: Mapping[str, Any],
    context: Mapping[str, Optional[str]],
    outcome: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Each job's result: 'skipped', or its `outcome` (default 'success') when it runs."""
    jobs = workflow["jobs"]
    results: Dict[str, str] = {}
    pending = list(jobs)
    while pending:
        for name in pending:
            if all(n in results for n in _needs(jobs[name])):
                break
        else:  # pragma: no cover - a cycle
            raise AssertionError(f"needs cycle among {pending}")
        pending.remove(name)
        job = jobs[name]
        needs = _needs(job)
        needs_ok = all(results[n] == "success" for n in needs)
        condition = str(job.get("if", "success()"))
        if not any(f"{fn}(" in condition for fn in STATUS_FUNCTIONS):
            condition = f"success() && ({condition})"
        ctx = dict(context)
        for n in needs:
            ctx[f"needs.{n}.result"] = results[n]
        evaluate = Evaluator(
            ctx,
            # Nothing is cancelled in this simulation: it models a run that completes.
            {"always": True, "success": needs_ok, "failure": False, "cancelled": False},
        )
        if evaluate(condition):
            results[name] = (outcome or {}).get(name, "success")
        else:
            results[name] = "skipped"
    return results


def _ran(results: Mapping[str, str]) -> set:
    return {name for name, result in results.items() if result != "skipped"}


# --------------------------------------------------------------------------------------
# publish-to-pypi.yml
# --------------------------------------------------------------------------------------

PUBLISH = _load("publish-to-pypi.yml")
FULL_CHAIN = {
    "verify-release-version",
    "build-wheels",
    "build-sdist",
    "publish-testpypi",
    "smoke-test",
    "publish-pypi",
}


def publish_context(event: str, environment: Optional[str]) -> Dict[str, Optional[str]]:
    return {
        "github.event_name": event,
        "github.event.inputs.environment": environment,
        "inputs.environment": environment,
    }


SCENARIOS = {
    "release event": (("release", None), FULL_CHAIN),
    "dispatch release": (("workflow_dispatch", "release"), FULL_CHAIN),
    "dispatch testpypi": (
        ("workflow_dispatch", "testpypi"),
        {"verify-release-version", "build-wheels", "build-sdist", "publish-testpypi"},
    ),
    "dispatch pypi": (
        ("workflow_dispatch", "pypi"),
        {
            "verify-release-version",
            "build-wheels",
            "build-sdist",
            "publish-pypi",
        },
    ),
}


class TestWhichJobsRun:
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=list(SCENARIOS))
    def test_each_trigger_runs_exactly_its_chain(self, scenario):
        (event, environment), expected = SCENARIOS[scenario]
        assert _ran(simulate(PUBLISH, publish_context(event, environment))) == expected

    def test_the_release_dispatch_runs_the_same_chain_as_a_release_event(self):
        event = simulate(PUBLISH, publish_context("release", None))
        dispatch = simulate(PUBLISH, publish_context("workflow_dispatch", "release"))
        assert event == dispatch

    @pytest.mark.parametrize("trigger", [("release", None), ("workflow_dispatch", "release")])
    @pytest.mark.parametrize(
        "failing", ["verify-release-version", "build-wheels", "publish-testpypi", "smoke-test"]
    )
    def test_pypi_is_never_reached_past_a_failed_gate(self, trigger, failing):
        results = simulate(PUBLISH, publish_context(*trigger), {failing: "failure"})
        assert results["publish-pypi"] == "skipped", f"{failing} failed and PyPI still ran"

    def test_the_release_chain_cannot_skip_the_smoke_test_into_pypi(self):
        """The `pypi` escape hatch accepts a SKIPPED smoke test; the release chain must not."""
        results = simulate(
            PUBLISH, publish_context("workflow_dispatch", "release"), {"smoke-test": "skipped"}
        )
        assert results["publish-pypi"] == "skipped"

    def test_an_unknown_mode_publishes_nothing(self):
        ran = _ran(simulate(PUBLISH, publish_context("workflow_dispatch", "prod")))
        assert not ran & {"publish-testpypi", "smoke-test", "publish-pypi"}


class TestTheGatesAreUnchanged:
    """Every gate the release event had is on the new path, configured as before."""

    def test_the_dispatch_offers_the_release_mode(self):
        options = PUBLISH[True]["workflow_dispatch"]["inputs"]["environment"]["options"]
        assert options == ["testpypi", "pypi", "release"]
        assert PUBLISH[True]["release"] == {"types": ["published"]}

    def test_the_environments_and_oidc_are_where_they_were(self):
        jobs = PUBLISH["jobs"]
        assert jobs["publish-testpypi"]["environment"]["name"] == "testpypi"
        assert jobs["publish-pypi"]["environment"]["name"] == "pypi"
        for name, job in jobs.items():
            has_oidc = (job.get("permissions") or {}).get("id-token") == "write"
            assert has_oidc == (name in ("publish-testpypi", "publish-pypi")), name

    def test_pypi_waits_on_the_smoke_test_which_waits_on_testpypi(self):
        jobs = PUBLISH["jobs"]
        assert "smoke-test" in _needs(jobs["publish-pypi"])
        assert _needs(jobs["smoke-test"]) == ["publish-testpypi"]
        assert set(_needs(jobs["publish-testpypi"])) == {"build-wheels", "build-sdist"}

    def _guard_steps(self) -> List[Dict[str, Any]]:
        steps = PUBLISH["jobs"]["verify-release-version"]["steps"]
        return [s for s in steps if "assert_release_version.py" in s.get("run", "")]

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=list(SCENARIOS))
    def test_exactly_one_version_check_runs_on_every_trigger(self, scenario):
        (event, environment), _ = SCENARIOS[scenario]
        evaluate = Evaluator(publish_context(event, environment), {"success": True})
        running = [s for s in self._guard_steps() if evaluate(s["if"])]
        assert len(running) == 1
        both = "--index https://test.pypi.org --index https://pypi.org" in running[0]["run"]
        assert both == (environment in (None, "release")), "the release chain asks both"

    def test_the_release_mode_must_be_dispatched_from_a_tag(self):
        evaluate = Evaluator(publish_context("workflow_dispatch", "release"), {"success": True})
        (step,) = [s for s in self._guard_steps() if evaluate(s["if"])]
        assert '[ "$GITHUB_REF_TYPE" != "tag" ]' in step["run"]
        assert step["run"].index("GITHUB_REF_TYPE") < step["run"].index("assert_release_version")
        assert "${{" not in step["run"]


# --------------------------------------------------------------------------------------
# The CAO Dojo trace gate (#1116): only the release chain runs it, and release.yml runs
# the same command before it tags, so a stale trace never becomes a tag and a Release
# --------------------------------------------------------------------------------------

TRACE_GATE = "make check-agui-trace-release AGUI_PY=python"


def _trace_steps(steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [s for s in steps if "check-agui-trace-release" in s.get("run", "")]


class TestTheTraceGate:
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=list(SCENARIOS))
    def test_only_the_release_chain_runs_the_trace_gate(self, scenario):
        """The testpypi and pypi dispatches stay usable without a Claude Code re-record."""
        (event, environment), _ = SCENARIOS[scenario]
        evaluate = Evaluator(publish_context(event, environment), {"success": True})
        (step,) = _trace_steps(PUBLISH["jobs"]["verify-release-version"]["steps"])
        assert step["run"].strip() == TRACE_GATE
        runs = evaluate(step["if"]) if "if" in step else True
        assert runs == (environment in (None, "release")), scenario

    def test_release_yml_runs_the_same_trace_gate_before_it_tags(self):
        steps = RELEASE["jobs"]["release"]["steps"]
        (step,) = _trace_steps(steps)
        assert step["run"].strip() == TRACE_GATE
        assert "if" not in step, "the pre-tag gate must run on every release run"
        names = [s.get("name", "") for s in steps]
        tag = next(i for i, n in enumerate(names) if n.startswith("Commit, tag and push"))
        assert steps.index(step) < tag


# --------------------------------------------------------------------------------------
# release.yml stops at the GitHub Release; nothing in it can start a workflow
# --------------------------------------------------------------------------------------

RELEASE = _load("release.yml")
RELEASE_TEXT = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")

#: Every action release.yml may use. A new one (a "workflow-dispatch" action, say) has to be
#: added here on purpose, in review.
RELEASE_ACTIONS = {
    "actions/checkout",
    "actions/setup-python",
    "astral-sh/setup-uv",
    "softprops/action-gh-release",
}

#: Ways a workflow can start another run: the CLI, the REST dispatch endpoints, or a
#: repository_dispatch event.
DISPATCH_PATTERNS = (
    r"\bgh\s+workflow\s+run\b",
    r"\bgh\s+api\b",
    r"/dispatches\b",
    r"repository_dispatch",
    r"api\.github\.com",
    r"publish-to-pypi\.yml",
)


def release_context(event: str, should_release: str = "true") -> Dict[str, Optional[str]]:
    return {
        "github.repository": "awslabs/cli-agent-orchestrator",
        "github.event_name": event,
        "needs.preflight.outputs.should_release": should_release,
    }


def _effective_permissions(job: Mapping[str, Any]) -> Any:
    return job.get("permissions", RELEASE.get("permissions"))


class TestNoJobCanDispatchAWorkflow:
    """The structural guard for "Keep two people". Starting a workflow needs a token with
    `actions: write` and a call to a dispatch API; release.yml has neither, anywhere."""

    @pytest.mark.parametrize("job", sorted(RELEASE["jobs"]))
    def test_no_job_can_hold_actions_write(self, job):
        permissions = _effective_permissions(RELEASE["jobs"][job])
        assert isinstance(permissions, dict), f"{job}: permissions must be an explicit map"
        assert permissions.get("actions") in (None, "read", "none"), job

    def test_the_workflow_default_grants_no_write_but_contents_read(self):
        assert RELEASE["permissions"] == {"contents": "read"}

    @pytest.mark.parametrize("pattern", DISPATCH_PATTERNS)
    def test_no_step_calls_a_dispatch_api(self, pattern):
        for name, job in RELEASE["jobs"].items():
            for step in job.get("steps") or []:
                run = str(step.get("run", ""))
                assert not re.search(pattern, run), f"{name}: {pattern!r} in a run: block"

    def test_only_the_known_actions_are_used(self):
        used = {
            step["uses"].split("@", 1)[0]
            for job in RELEASE["jobs"].values()
            for step in job.get("steps") or []
            if "uses" in step
        }
        assert used == RELEASE_ACTIONS

    def test_the_jobs_are_exactly_preflight_and_release(self):
        assert set(RELEASE["jobs"]) == {"preflight", "release"}

    def test_no_new_secret_is_introduced(self):
        assert set(re.findall(r"secrets\.(\w+)", RELEASE_TEXT)) == {"RELEASE_DEPLOY_KEY"}


# --------------------------------------------------------------------------------------
# RELEASE_DEPLOY_KEY: only jobs that run from `main` may read it (review on #1460, F1)
# --------------------------------------------------------------------------------------

#: Every workflow file, so a reader added anywhere is seen (re-look on #1460).
ALL_WORKFLOWS = sorted(p.name for p in WORKFLOWS.glob("*.y*ml"))


def _environment_name(job: Mapping[str, Any]) -> Optional[str]:
    environment = job.get("environment")
    if isinstance(environment, Mapping):
        environment = environment.get("name")
    return environment


def _key_readers(workflow: str) -> set:
    """Jobs whose text names the key at all: `secrets.X`, `secrets['X']`, an env alias.

    The bare name, not one spelling of the expression (review on #1460, P3-2)."""
    return {
        name
        for name, job in _load(workflow)["jobs"].items()
        if "RELEASE_DEPLOY_KEY" in yaml.safe_dump(job)
    }


@pytest.mark.parametrize("workflow", ALL_WORKFLOWS)
def test_every_release_deploy_key_reader_uses_the_release_deploy_environment(workflow):
    for name in _key_readers(workflow):
        job = _load(workflow)["jobs"][name]
        assert _environment_name(job) == "release-deploy", f"{workflow}: {name}"


@pytest.mark.parametrize(
    ("workflow", "expected_job"),
    [("release.yml", "release"), ("repin-agent-plugin.yml", "regenerate-agent-plugin")],
)
def test_the_two_release_jobs_are_the_readers_in_their_files(workflow, expected_job):
    assert _key_readers(workflow) == {expected_job}, workflow


def test_the_tag_dispatched_publish_never_names_the_key_or_its_environment():
    """`publish-to-pypi.yml` runs from a `v*` tag, so its jobs come from the commit the tag
    names. If it read the key, `release-deploy` would have to admit `v*` tags, and a tag on
    an unreviewed commit could run any workflow file with the key."""
    text = (WORKFLOWS / "publish-to-pypi.yml").read_text(encoding="utf-8")
    body = text.split("\njobs:", 1)[1]
    assert "secrets.RELEASE_DEPLOY_KEY" not in body
    assert "secrets[" not in body
    for name, job in PUBLISH["jobs"].items():
        assert _environment_name(job) != "release-deploy", name
        assert "RELEASE_DEPLOY_KEY" not in yaml.safe_dump(job), name


# --------------------------------------------------------------------------------------
# repin-agent-plugin.yml: the repin runs from `main`, after a run that published to PyPI
# --------------------------------------------------------------------------------------

REPIN = _load("repin-agent-plugin.yml")
REPIN_ACTIONS = {"actions/checkout", "astral-sh/setup-uv"}


def _gate_script() -> str:
    (step,) = REPIN["jobs"]["published"]["steps"]
    return str(step["run"])


class TestTheRepinRunsFromMain:
    def test_it_starts_only_after_a_publish_run_or_by_hand(self):
        """No `push`, `release` or tag trigger: those would run the file from a tag's
        commit. `workflow_run` and `workflow_dispatch` are all it answers."""
        assert REPIN[True] == {
            "workflow_run": {"workflows": [PUBLISH["name"]], "types": ["completed"]},
            "workflow_dispatch": None,
        }

    def test_the_jobs_are_the_gate_and_the_repin(self):
        assert set(REPIN["jobs"]) == {"published", "regenerate-agent-plugin"}

    def test_the_gate_holds_no_secret_and_no_write(self):
        gate = REPIN["jobs"]["published"]
        assert gate["permissions"] == {"actions": "read"}
        assert "environment" not in gate
        assert "secrets" not in yaml.safe_dump(gate)
        assert REPIN["permissions"] == {"contents": "read"}

    def test_the_gate_refuses_any_ref_but_main_before_it_decides(self):
        script = _gate_script()
        assert '[ "$GITHUB_REF" != "refs/heads/main" ]' in script
        first_output = script.index("GITHUB_OUTPUT")
        assert script.index("refs/heads/main") < first_output
        assert "exit 1" in script[:first_output]

    def test_the_gate_asks_for_the_pypi_job_by_its_real_name(self):
        """The old gate was `needs.publish-pypi.result == 'success'`. The job is now found by
        its `name:` in the finished run, so a rename there must fail here."""
        name = PUBLISH["jobs"]["publish-pypi"]["name"]
        script = _gate_script()
        assert f'select(.name == "{name}")' in script
        assert '[ "$conclusion" = "success" ]' in script

    def test_nothing_from_the_triggering_run_reaches_a_run_block_unquoted(self):
        """The run's id and repository go through `env:`, never `${{ }}` inside `run:`."""
        for job in REPIN["jobs"].values():
            for step in job.get("steps") or []:
                assert "${{" not in str(step.get("run", "")), step.get("name")
        gate_env = REPIN["jobs"]["published"]["steps"][0]["env"]
        assert gate_env["RUN_ID"] == "${{ github.event.workflow_run.id }}"
        assert set(gate_env) == {"GH_TOKEN", "RUN_ID", "RUN_REPOSITORY"}

    def test_the_key_job_reads_nothing_of_the_triggering_run(self):
        job = REPIN["jobs"]["regenerate-agent-plugin"]
        dumped = yaml.safe_dump(job)
        assert "workflow_run" not in dumped
        assert "github.event" not in dumped

    def test_the_key_job_runs_only_when_the_gate_says_published(self):
        job = REPIN["jobs"]["regenerate-agent-plugin"]
        assert job["needs"] == "published"
        assert job["if"] == "needs.published.outputs.published == 'true'"
        for published, expected in (("true", "success"), ("false", "skipped")):
            context = {
                "github.repository": "awslabs/cli-agent-orchestrator",
                "needs.published.outputs.published": published,
            }
            assert simulate(REPIN, context)["regenerate-agent-plugin"] == expected

    def test_the_key_job_checks_out_main_and_pushes_only_to_main(self):
        steps = REPIN["jobs"]["regenerate-agent-plugin"]["steps"]
        (checkout,) = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout")]
        assert checkout["with"]["ref"] == "main"
        assert checkout["with"]["ssh-key"] == "${{ secrets.RELEASE_DEPLOY_KEY }}"
        pushes = [
            line.strip()
            for step in steps
            for line in str(step.get("run", "")).splitlines()
            if "git push" in line
        ]
        assert pushes == ["git push origin HEAD:main"]

    def test_only_the_known_actions_are_used(self):
        used = {
            step["uses"].split("@", 1)[0]
            for job in REPIN["jobs"].values()
            for step in job.get("steps") or []
            if "uses" in step
        }
        assert used == REPIN_ACTIONS

    def test_the_only_secret_is_the_deploy_key(self):
        text = (WORKFLOWS / "repin-agent-plugin.yml").read_text(encoding="utf-8")
        assert set(re.findall(r"secrets\.(\w+)", text)) == {"RELEASE_DEPLOY_KEY"}

    def test_two_repins_never_run_at_once(self):
        assert REPIN["concurrency"] == {
            "group": "repin-agent-plugin",
            "cancel-in-progress": False,
        }


class TestReleaseCheckoutPinsTheEventSha:
    """Review on #652, Note 1: the `release` job's checkout has no `ref:`, so it checks out
    the same commit (`github.sha`) `preflight` already validated CI for. `release` is a
    SEPARATE job that can start minutes after `preflight`, and an explicit `ref: main` would
    re-resolve main's CURRENT tip at that later checkout time, releasing a commit `preflight`
    never checked. Passes all other tests silently; only this one pins it."""

    def test_the_release_checkout_has_no_ref_override(self):
        steps = RELEASE["jobs"]["release"]["steps"]
        (checkout,) = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout")]
        assert "ref" not in (
            checkout.get("with") or {}
        ), "an explicit ref re-resolves at checkout time, after preflight already ran"

    def test_the_preflight_checkout_also_has_no_ref_override(self):
        steps = RELEASE["jobs"]["preflight"]["steps"]
        (checkout,) = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout")]
        assert "ref" not in (checkout.get("with") or {})


class TestBothEventsStopAtTheGitHubRelease:
    @pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
    def test_a_release_runs_preflight_and_release_only(self, event):
        assert _ran(simulate(RELEASE, release_context(event))) == {"preflight", "release"}

    def test_nothing_runs_past_a_declined_preflight(self):
        results = simulate(RELEASE, release_context("schedule", should_release="false"))
        assert results["release"] == "skipped"

    def test_a_fork_does_nothing(self):
        context = release_context("schedule")
        context["github.repository"] = "someone/fork"
        assert _ran(simulate(RELEASE, context)) == set()

    def test_the_summary_tells_both_events_how_to_publish(self):
        steps = RELEASE["jobs"]["release"]["steps"]
        (step,) = [s for s in steps if s.get("name") == "Say how this release reaches PyPI"]
        assert "if" not in step, "the scheduled run needs the same instructions"
        run = step["run"]
        for phrase in ("Publish to PyPI", "tag \\`v$VERSION\\`", "environment \\`release\\`"):
            assert phrase in run, phrase
        assert "Another maintainer approves the PyPI step." in run
        assert "${{" not in run
        assert step["env"]["VERSION"] == "${{ steps.bump.outputs.version }}"
        assert steps.index(step) == len(steps) - 1, "it is the release job's last step"


def _iter_ifs(workflow: Mapping[str, Any]) -> Iterable[str]:
    for job in workflow["jobs"].values():
        if "if" in job:
            yield str(job["if"])
        for step in job.get("steps") or []:
            if "if" in step:
                yield str(step["if"])


@pytest.mark.parametrize("name", ["publish-to-pypi.yml", "release.yml", "repin-agent-plugin.yml"])
def test_the_evaluator_parses_every_condition_in_the_release_workflows(name):
    """A guard against the evaluator silently not covering a condition."""
    for condition in _iter_ifs(_load(name)):
        assert _tokens(condition), condition


#: The files that describe the release path's ref policy and push rights.
RELEASE_PATH_TEXTS = (
    ".github/workflows/publish-to-pypi.yml",
    ".github/workflows/release.yml",
    ".github/workflows/repin-agent-plugin.yml",
    "docs/RELEASING.md",
    "scripts/assert_release_version.py",
    "scripts/bump_version.py",
    "scripts/release_commit.py",
)


@pytest.mark.parametrize("rel", RELEASE_PATH_TEXTS)
def test_the_release_path_states_one_verified_fact(rel):
    """Review of #652, P3-1: comments said both "pypi admits only `v*`" and "it also admits
    `main`", and both "release.yml cannot push to main" and "the deploy key bypasses the
    rulesets". Read 2026-11-02: the policy admits `main` and `v*` tags, and both main
    rulesets list deploy keys as an `always` bypass actor."""
    text = (REPO_ROOT / rel).read_text(encoding="utf-8")
    for stale in (
        "is restricted to `v*` tags",
        "only accepts `v*` tags",
        "has not been able to push",
        "cannot push to `main`",
    ):
        assert stale not in text.replace("``", "`"), f"{rel}: {stale!r}"
    if "deployment policy" in text or "live policy" in text:
        assert "`main`" in text and "`v*`" in text, rel
