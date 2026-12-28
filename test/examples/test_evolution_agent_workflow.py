"""CI checks of the evolution-agent workflow script and its weekly flow.

CAO's own linter and input loader must accept the script, its default providers must be ones
that CAO knows, a scratch copy of it must find the kit through ``kit_dir``, and a run with
stubbed agent steps must stop with a reason and report every summary key. The real provider
commands must forward both workflow IDs to the reviewer's MCP server. The gate must reject a
request for changes, a blocking finding, a malformed or missing report, and changed evidence.
The weekly guard must allow a fresh run and explain skips for checkpoints, open holds and
leftover files. The more detailed tests live in examples/showcases/evolution-agent/tests/,
which CI does not collect.
"""

import importlib
import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import tomllib
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent_orchestrator.agent_plugins import store
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.providers import claude_code, codex
from cli_agent_orchestrator.services.flow_service import (
    _parse_flow_file,
    next_fire_times,
    validate_flow_definition,
)
from cli_agent_orchestrator.services.script_lint import lint_script
from cli_agent_orchestrator.services.workflow_spec_service import _extract_inputs
from cli_agent_orchestrator.utils import agent_profiles, env

KIT = Path(__file__).resolve().parents[2] / "examples" / "showcases" / "evolution-agent"
SCRIPT = KIT / "evolution_workflow.py"
FLOW = KIT / "evolution-weekly.md"
SOURCE = SCRIPT.read_text(encoding="utf-8")
REQUIRED = {
    "kit_dir",
    "repo_dir",
    "work_base",
    "state_path",
    "target_file",
    "public_eval_cmd",
    "holdout_eval_cmd",
}
DEFAULTS = {
    "max_generations": 20,
    "max_eval_calls": 40,
    "max_usd": "10.00",
    "attempt_hold_usd": "0.50",
    "wall_clock_s": 3600,
    "plateau_generations": 8,
    "num_islands": 2,
    "migrate_every": 4,
    "seed": 0,
    "preflight_provider": "claude_code",
    "preflight_agent": "reviewer",
    "mutator_providers": "claude_code,codex",
    "mutator_agents": "developer",
    "mutator_timeout_s": 1800,
}
SUMMARY_KEYS = {
    "stop_reason",
    "generations",
    "accepted_count",
    "skipped_dups",
    "failed_count",
    "best_score",
    "eval_calls",
    "spent_usd",
    "archive_size",
    "providers_used",
    "failure_causes",
}


def test_cao_lint_passes_the_script_with_no_error():
    """CAO's linter passes the script; its one warning is the clock import."""
    result = lint_script(SOURCE, str(SCRIPT))
    assert result.status == "pass" and result.errors == []
    # The only warning is the clock import: the wall-clock stopper reads the time on purpose.
    assert [(f.rule_id, f.severity) for f in result.findings] == [("nondeterminism", "warning")]


@pytest.mark.parametrize("policy", ['recovery="idempotent",', 'recovery="manual",'])
def test_cao_lint_checks_both_agent_steps(policy):
    """Each agent step states its recovery policy; without one, the linter reports an error."""
    assert SOURCE.count(policy) == 1
    result = lint_script(SOURCE.replace(policy, ""), str(SCRIPT))
    assert [f.rule_id for f in result.findings if f.severity == "error"] == [
        "missing-recovery-policy"
    ]


def test_inputs_load_under_cao_rules_with_neutral_defaults():
    """CAO's input loader reads every input: the required ones with no default, the rest these."""
    inputs = _extract_inputs(SOURCE)
    assert inputs.keys() == REQUIRED | DEFAULTS.keys()
    assert all(inputs[name].required and inputs[name].default is None for name in REQUIRED)
    assert {name: inputs[name].default for name in DEFAULTS} == DEFAULTS


def test_every_default_provider_is_one_that_cao_knows():
    """The default preflight and mutator providers are ProviderType values, which CAO can start."""
    inputs = _extract_inputs(SOURCE)
    mutators = inputs["mutator_providers"].default.split(",")
    known = {provider.value for provider in ProviderType}
    assert {inputs["preflight_provider"].default, *mutators} <= known


def test_a_scratch_copy_imports_the_kit_from_kit_dir(tmp_path):
    """cao workflow run executes a copy of the script elsewhere; kit_dir finds its modules."""
    shutil.copy(SCRIPT, tmp_path)
    paths = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    env = os.environ | {
        "PYTHONPATH": os.pathsep.join(p for p in paths if p and Path(p).resolve() != KIT),
        "CAO_WORKFLOW_INPUTS": json.dumps({"kit_dir": str(KIT)}),
    }
    code = "import runpy; print(runpy.run_path('evolution_workflow.py')['strict_json'].__file__)"
    run = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert (run.returncode, run.stdout.strip()) == (0, str(KIT / "strict_json.py")), run.stderr


@pytest.fixture
def target_repo(tmp_path, monkeypatch):
    """Create a pinned fixture and make the standalone kit importable.

    :returns: the source repo and the separate directory of fixture judges.
    """
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "evo-ci")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "evo-ci@example.invalid")
    fixture, repo = KIT / "tests" / "fixture_target", tmp_path / "src"
    shutil.copytree(fixture, repo, ignore=shutil.ignore_patterns("eval_holdout.py", "__pycache__"))
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "baseline"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    monkeypatch.syspath_prepend(str(KIT))
    return repo, fixture


def test_a_stubbed_run_stops_and_reports_every_summary_key(tmp_path, target_repo):
    """A run on the fixture with stubbed agent steps stops at its cap and reports every key."""
    repo, fixture = target_repo
    workflow = importlib.import_module("evolution_workflow")
    calls = []

    def agent_step(provider, agent, prompt, *, recovery, step_id, **options):
        """Record the step and change nothing, as an agent that found nothing to improve."""
        calls.append((provider, step_id, recovery))
        return SimpleNamespace(output="changed nothing", replayed=False)

    inputs = {
        "repo_dir": str(repo),
        "work_base": str(tmp_path / "wt"),
        "state_path": str(tmp_path / "state.json"),
        "target_file": "target.py",
        "public_eval_cmd": shlex.join([sys.executable, "-I", "eval_public.py"]),
        "holdout_eval_cmd": shlex.join([sys.executable, "-I", str(fixture / "eval_holdout.py")]),
        "max_generations": 1,
    }
    summary = workflow.run_evolution(inputs, step_fn=agent_step)
    assert summary.keys() == SUMMARY_KEYS
    assert (summary["stop_reason"], summary["skipped_dups"], summary["eval_calls"]) == (
        "max_generations",
        1,
        0,
    )
    assert calls == [
        ("claude_code", "preflight", "idempotent"),
        ("claude_code", "mutate_g0_i0", "manual"),
    ]


def test_distill_and_review_a_fixture_patch(tmp_path, target_repo):
    """Distil a winning patch and read the two reports on its actual review checkout."""
    from distiller import distill_patch
    from evaluator import BoundedEvaluator, HoldoutGate
    from integrity import EvaluatorManifest, IntegrityError
    from review_gate import build_local_review_evidence, run_review_gate
    from worktree import WorktreeManager

    repo, fixture = target_repo
    work, patch = tmp_path / "wt", tmp_path / "target.diff"
    fix = "def is_prime(n):\n    return n > 1 and all(n % d for d in range(2, n))\n"
    view = {}
    profiles = {"claude_code": "evolution_reviewer", "codex": "evolution_reviewer_codex"}
    summary = "x" * 218 + "a test passed"

    def agent_step(provider, agent, prompt, *, recovery, step_id, timeout, working_directory):
        """Trim the winner or file a structured report on the trimmed source."""
        target = Path(working_directory) / "target.py"
        if agent == "developer":
            assert target.read_text() == fix + "# unused\n"
            target.write_text(fix)
            return SimpleNamespace(replayed=False)
        assert agent == profiles[provider]
        assert target.read_text() == fix
        assert "_g1_" in step_id
        report = {"verdict": "approve", "blocking_findings": 0, "summary": f"{provider} {summary}"}
        view[step_id] = {"id": step_id, "state": "completed", "output_json": json.dumps(report)}
        return SimpleNamespace(output="done")

    with WorktreeManager(repo, work) as manager:
        head = manager.head()
        with manager.candidate("winner", head) as winner:
            (winner / "target.py").write_text(fix + "# unused\n")
            patch.write_text(manager.diff(winner, "target.py"))
        result = distill_patch(
            repo,
            work,
            head,
            "target.py",
            patch,
            BoundedEvaluator([sys.executable, "-I", "eval_public.py"], 30),
            HoldoutGate(
                BoundedEvaluator([sys.executable, "-I", str(fixture / "eval_holdout.py")], 30)
            ),
            EvaluatorManifest(repo, ["eval_public.py"]),
            step_fn=agent_step,
        )
        assert result.within_cap and result.passed_holdout, result.notes
        patch.write_text(result.distilled_diff)
        evidence = build_local_review_evidence(repo, head, patch, "target.py", tmp_path / "review")
        reviewed = json.loads((evidence / "pr.json").read_bytes())["head_sha"]
        with manager.candidate("review", reviewed) as checkout:
            gate = run_review_gate(
                evidence, checkout, step_fn=agent_step, read_view=lambda: view, attempt="1"
            )
            assert gate.approved and [v.summary for v in gate.verdicts] == [
                f"claude_code {summary}",
                f"codex {summary}",
            ]

            approval = {"verdict": "approve", "blocking_findings": 0, "summary": "ok"}

            def check_rejected(report):
                """One bad report must block the patch even when the other reviewer approves."""
                view = {}

                def review_step(provider, agent, prompt, *, step_id, **options):
                    """Store the supplied report only for the second reviewer."""
                    output = json.dumps(approval) if provider == "claude_code" else report
                    view[step_id] = {"id": step_id, "state": "completed", "output_json": output}
                    return SimpleNamespace(output="done")

                result = run_review_gate(
                    evidence, checkout, step_fn=review_step, read_view=lambda: view, attempt="1"
                )
                assert result.approved is False
                assert [v.approved for v in result.verdicts] == [True, False]

            check_rejected(json.dumps(approval | {"verdict": "changes_requested"}))
            check_rejected(json.dumps(approval | {"blocking_findings": 1}))
            check_rejected("not JSON")
            check_rejected(None)

            def change_diff(provider, agent, prompt, **options):
                """Replace the diff during the first review, with both reviewers approving."""
                if provider == "claude_code":
                    (evidence / "diff.patch").write_text("diff --git a/x b/x\n")
                return agent_step(provider, agent, prompt, **options)

            with pytest.raises(IntegrityError, match="changed during the review"):
                run_review_gate(
                    evidence, checkout, step_fn=change_diff, read_view=lambda: view, attempt="1"
                )


def test_sift_triage_and_holdout_tie_break(tmp_path, monkeypatch):
    """Rank targets and close passing patches with structured votes under separate step IDs."""
    monkeypatch.syspath_prepend(str(KIT))
    from sift import tie_break, triage_targets

    first, second, rejected = (tmp_path / name for name in ("first", "second", "rejected"))
    for path in (first, second, rejected):
        path.write_text(path.name)
    view = {}

    def judge(provider, agent, prompt, *, step_id, **options):
        """Always prefer the second file regardless of its position."""
        assert str(rejected) not in prompt
        winner = "A" if prompt.index(str(second)) < prompt.index(str(first)) else "B"
        report = {"winner": winner, "reason": "simpler"}
        view[step_id] = {"id": step_id, "state": "completed", "output_json": json.dumps(report)}
        return SimpleNamespace(output="done")

    options = {"step_fn": judge, "read_view": lambda: view, "attempt": "2"}
    ranking = triage_targets([first, second], "Prefer simplicity.", **options)
    assert ranking.complete and ranking.order == (1, 0)
    patches = [(first, 0.9, True), (rejected, 1.0, False), (second, 0.85, True)]
    assert tie_break(0.2, patches, 0.1, "Prefer simplicity.", **options) == second
    assert len(view) == 4 and all("_g2_" in key for key in view)


@pytest.fixture
def reviewer_profiles(tmp_path, monkeypatch):
    """Let the provider launchers load the kit as their local profile store in isolation.

    :returns: the gate's default profile name for each provider.
    """
    monkeypatch.syspath_prepend(str(KIT))
    from review_gate import REVIEWERS

    monkeypatch.setattr(agent_profiles, "LOCAL_AGENT_STORE_DIR", KIT)
    monkeypatch.setattr(env, "load_env_vars", dict)
    monkeypatch.setattr(store, "AGENT_PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(codex, "CAO_HOME_DIR", tmp_path)
    monkeypatch.setattr(claude_code, "CAO_HOME_DIR", tmp_path)
    return dict(REVIEWERS)


def test_codex_reviewer_forwards_workflow_ids_by_name(reviewer_profiles):
    """Codex must inherit both IDs without a literal env entry overriding either one."""
    provider = codex.CodexProvider("review01", "session", "worker", reviewer_profiles["codex"])
    args = shlex.split(provider._build_codex_command())
    overrides = "\n".join(arg for arg in args if arg.startswith("mcp_servers.cao-mcp-server."))
    server = tomllib.loads(overrides)["mcp_servers"]["cao-mcp-server"]
    ids = {"CAO_WORKFLOW_RUN_ID", "CAO_WORKFLOW_STEP_ID"}
    assert ids.issubset(server["env_vars"])
    assert ids.isdisjoint(server.get("env", {}))


def test_claude_code_reviewer_forwards_workflow_ids_by_reference(reviewer_profiles, tmp_path):
    """Claude Code must expand both IDs in the worker when it launches the MCP server."""
    provider = claude_code.ClaudeCodeProvider(
        "review02", "session", "worker", reviewer_profiles["claude_code"]
    )
    args = shlex.split(provider._build_claude_command())
    path = Path(args[args.index("--mcp-config") + 1])
    assert path == tmp_path / "tmp" / "review02.mcp.json"
    server = json.loads(path.read_text())["mcpServers"]["cao-mcp-server"]
    assert server["env"]["CAO_WORKFLOW_RUN_ID"] == "${CAO_WORKFLOW_RUN_ID:-}"
    assert server["env"]["CAO_WORKFLOW_STEP_ID"] == "${CAO_WORKFLOW_STEP_ID:-}"


def test_the_weekly_flow_passes_cao_flow_checks_with_a_provider_that_cao_knows():
    """CAO's flow parser reads evolution-weekly.md, its fields pass CAO's checks, its provider is a
    ProviderType value, and its guard script is executable, as CAO runs that file itself. The
    guard finds each fire date due: CAO's weekday 0 is Monday, and the anchor is a Sunday.
    """
    metadata, _ = _parse_flow_file(FLOW)
    assert validate_flow_definition(metadata, must_be_new=False) == []
    assert metadata["provider"] in {provider.value for provider in ProviderType}
    assert os.access(KIT / metadata["script"], os.X_OK)
    is_due = runpy.run_path(str(KIT / metadata["script"]))["is_due"]
    assert all(is_due(fire.date()) for fire in next_fire_times(metadata["schedule"], 10))


@pytest.mark.parametrize(
    "filename, contents, reason",
    [
        ("state.json", '{"state": {"ledger": {"reserved": {}}}}', "a run's checkpoint"),
        ("state.json", '{"state": {"ledger": {"reserved": {"attempt": "0.50"}}}}', "open hold"),
        ("state.json", "not JSON", "unreadable checkpoint"),
        ("state.json.staged", "", "leftover files"),
        ("state.json.patches/winner.diff", "", "leftover files"),
    ],
)
def test_weekly_guard_explains_what_blocks_a_due_run(tmp_path, capsys, filename, contents, reason):
    """A due run can start until a checkpoint, staged diff or leftover patch blocks it."""
    decide = runpy.run_path(str(KIT / "evolution_schedule_guard.py"))["decide"]
    sunday, state = date(2026, 1, 4), tmp_path / "state.json"
    assert decide(sunday, state)["execute"] is True
    path = tmp_path / filename
    path.parent.mkdir(exist_ok=True)
    path.write_text(contents)
    assert decide(sunday, state)["execute"] is False
    assert reason in capsys.readouterr().err
