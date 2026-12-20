"""CI checks of the evolution-agent workflow script and its weekly flow.

CAO's own linter and input loader must accept the script, its default providers must be ones
that CAO knows, a scratch copy of it must find the kit through ``kit_dir``, and a run with
stubbed agent steps must stop with a reason and report every summary key. The behaviour in
depth is tested next to the script, in examples/showcases/evolution-agent/tests/, which CI does
not collect.
"""

import importlib
import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.services.flow_service import (
    _parse_flow_file,
    next_fire_times,
    validate_flow_definition,
)
from cli_agent_orchestrator.services.script_lint import lint_script
from cli_agent_orchestrator.services.workflow_spec_service import _extract_inputs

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


def test_a_stubbed_run_stops_and_reports_every_summary_key(tmp_path, monkeypatch):
    """A run on the fixture with stubbed agent steps stops at its cap and reports every key."""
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
