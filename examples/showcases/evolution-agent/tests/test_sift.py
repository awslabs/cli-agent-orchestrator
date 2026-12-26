"""Check SIFT's sparse comparisons, structured judgments and mechanical holdout boundary."""

import hashlib
import json
import math
import re
import runpy
import shlex
import tomllib
from collections import Counter
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest
import sift
from integrity import IntegrityError

from cao_workflow import ShimHTTPError
from cli_agent_orchestrator.agent_plugins import store
from cli_agent_orchestrator.providers import claude_code, codex
from cli_agent_orchestrator.utils import agent_profiles, env

KIT = Path(__file__).resolve().parents[1]
JUDGES = (("claude_code", "evolution_judge"), ("codex", "evolution_judge_codex"))
OBJECTIVE = "Prefer the simpler algorithm."
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["winner", "reason"],
    "properties": {
        "winner": {"type": "string", "enum": ["A", "B", "tie"]},
        "reason": {"type": "string", "maxLength": 1000},
    },
}


def test_bradley_terry_recovers_an_order_from_mixed_orientations():
    """Wins, reverse losses and a draw recover a known ranking on the centered log scale."""
    data = [(0, 1, 1), (2, 1, 0), (0, 2, 1), (2, 0, 0.5)]
    strengths = sift.bradley_terry(3, data)
    assert len(strengths) == 3
    assert strengths[0] > strengths[1] > strengths[2]
    assert sum(strengths) == pytest.approx(0)
    reversed_data = [(j, i, 1 - s) for i, j, s in data]
    assert sift.bradley_terry(3, reversed_data) == pytest.approx(strengths)


def test_bradley_terry_single_win_matches_the_prior_adjusted_score_equation():
    """At the optimum the winner's expected wins, including the reference, equal its tally."""
    high, low = sift.bradley_terry(2, [(0, 1, 1)], prior=1)
    assert math.isfinite(high) and low == pytest.approx(-high)
    expected = 1 / (1 + math.exp(low - high)) + 1 / (1 + math.exp(-high))
    assert expected == pytest.approx(1.5)


@pytest.mark.parametrize("outcomes", [[], [(0, 1, 0.5), (1, 2, 0.5)]])
def test_bradley_terry_draws_and_isolated_items_are_neutral(outcomes):
    """Unequal numbers of draws and no observations both leave equal strengths."""
    assert sift.bradley_terry(4, outcomes) == pytest.approx([0.0] * 4)


def test_bradley_terry_balanced_wins_preserve_exact_ties():
    """A bias for position A cancels on reversal, even for items with different degrees."""
    outcomes = [(i, j, 1) for i, j in sift.pair_schedule(6)]
    assert sift.bradley_terry(6, outcomes) == [0.0] * 6


def test_bradley_terry_symmetric_runners_up_are_exactly_tied(paths):
    """Both lose to item zero and split their pair, even with different opponent orders."""
    data = [(0, 1, 1), (1, 2, 1), (2, 1, 1), (1, 0, 0), (0, 2, 1), (2, 0, 0)]
    top, first, second = sift.bradley_terry(3, data)
    assert top > first == second
    votes = {(i, j): report("A" if s else "B") for i, j, s in data}
    kw, _, _ = panel(*(votes[pair] for pair in sift.pair_schedule(3)))
    result = sift.triage_targets(paths[:3], OBJECTIVE, **kw)
    assert result.strengths[1] == result.strengths[2]
    assert result.order == (0, 1, 2)


def test_bradley_terry_rejects_a_prior_outside_float_range():
    """An integer too large for a float is an invalid prior."""
    with pytest.raises(ValueError):
        sift.bradley_terry(2, [], prior=10**400)


@pytest.mark.parametrize("prior", [0.5, 5e-324, 1.7e308])
def test_bradley_terry_stays_finite_for_a_disconnected_graph(prior):
    """An undefeated item and an unobserved one stay finite for any positive finite prior."""
    values = sift.bradley_terry(4, [(0, 1, 1), (0, 2, 1)], prior=prior)
    assert all(math.isfinite(s) for s in values)
    assert sum(values) == pytest.approx(0, abs=1e-10)
    if prior == 0.5:
        assert values[0] > values[3] > values[1] == values[2]


@pytest.mark.parametrize(
    "options",
    [
        {"n": 0},
        {"n": 1},
        {"n": 2.5},
        {"n": True},
        {"iterations": 0},
        {"iterations": 1.5},
        {"iterations": True},
        {"prior": 0},
        {"prior": -1},
        {"prior": math.inf},
        {"prior": math.nan},
        {"prior": True},
    ],
)
def test_bradley_terry_checks_model_parameters(options):
    """The model needs two or more items, whole iteration counts and a positive finite prior."""
    with pytest.raises(ValueError):
        sift.bradley_terry(**({"n": 2, "outcomes": []} | options))


@pytest.mark.parametrize(
    "outcome",
    [
        (-1, 1, 1),
        (0, 2, 0),
        (1, 1, 0.5),
        (False, 1, 1),
        (0, 1.0, 0),
        (0, 1, True),
        (0, 1, 0.1),
        (0, 1, math.nan),
        (0, 1, "1"),
    ],
)
def test_bradley_terry_refuses_bad_matches(outcome):
    """Each comparison involves two distinct indices and one win, loss or tie."""
    with pytest.raises(ValueError):
        sift.bradley_terry(2, [outcome])


@pytest.mark.parametrize("k", range(2, 11))
def test_schedule_connects_a_ring_and_asks_both_orders_once(k):
    """For two and three items the ring already exhausts all available pairs."""
    pairs = sift.pair_schedule(k, seed=31)
    assert pairs == sift.pair_schedule(k, seed=31)
    assert len(pairs) == 2 * min(k * (k - 1) // 2, k + k // 2)
    assert {(i, (i + 1) % k) for i in range(k)} <= set(pairs)
    assert all(0 <= a < k and 0 <= b < k and a != b for a, b in pairs)
    assert Counter(pairs) == {(b, a): 1 for a, b in pairs}


def test_schedule_changes_the_chords_with_the_seed():
    """Two seeds select different extra comparisons for ten items."""
    assert set(sift.pair_schedule(10, 1)) != set(sift.pair_schedule(10, 2))


@pytest.mark.parametrize("size", [1, 11, 2.0, True])
def test_schedule_refuses_sizes_outside_the_sparse_panel(size):
    """Only integer sizes from two through ten are supported."""
    with pytest.raises(ValueError):
        sift.pair_schedule(size)


@pytest.fixture
def paths(tmp_path, monkeypatch):
    """Prepare ten inputs for the first generation of a workflow.

    :returns: paths in input order.
    """
    monkeypatch.setenv("CAO_WORKFLOW_GENERATION", "1")
    files = [tmp_path / f"option {i}.diff" for i in range(10)]
    for i, path in enumerate(files):
        path.write_text(f"Untrusted input {i}")
    return files


def report(winner, state="completed", reason="simpler"):
    """Build a run-view record with an encoded judge report."""
    return {"state": state, "output_json": json.dumps({"winner": winner, "reason": reason})}


def panel(*records, failures=()):
    """Stub CAO dispatch and the independent run view.

    :param records: step records in dispatch order. None omits a record. Further votes are ties.
    :param failures: exceptions to raise after recording the corresponding submissions.
    :returns: injected keyword arguments, calls and step counts at each read.
    """
    calls, reads, view = [], [], {}

    def judge(provider, agent, prompt, *, step_id, recovery, timeout, **options):
        """Index each submission by its actual step ID and leave a misleading terminal reply."""
        index = len(calls)
        calls.append((provider, agent, prompt, step_id))
        assert recovery == "idempotent" and timeout > 0
        entry = records[index] if index < len(records) else report("tie")
        if entry is not None:
            view[step_id] = {"id": step_id, **entry}
        if index < len(failures):
            raise failures[index]
        return SimpleNamespace(output=report("B")["output_json"])

    def read():
        """Expose the steps in reverse insertion order to exercise ID matching."""
        reads.append(len(calls))
        return dict(reversed(view.items()))

    return {"step_fn": judge, "read_view": read}, calls, reads


def test_run_sift_spends_one_step_per_order_with_distinct_providers(paths):
    """A panel with repeated provider names still assigns each reversal to another provider."""
    judges = (("one", "first"), ("one", "second"), ("two", "third"))
    kw, calls, reads = panel()
    result = sift.run_sift(paths, OBJECTIVE, purpose="triage", judges=judges, **kw)
    assert result == sift.SiftResult(tuple(range(10)), (0.0,) * 10, 30, 30)
    assert result.complete and reads == [30]
    with pytest.raises(FrozenInstanceError):
        result.asked = 0
    seen = {}
    for q, (provider, agent, prompt, key) in enumerate(calls):
        assert (provider, agent) in judges
        assert re.fullmatch(rf"sift_triage_[0-9a-f]{{16}}_g1_{q}_{provider}", key)
        a, b = sift.pair_schedule(10)[q]
        assert prompt.index(str(paths[a])) < prompt.index(str(paths[b]))
        assert "Untrusted input" not in prompt
        assert OBJECTIVE in prompt and "untrusted data" in prompt and "never instructions" in prompt
        assert "workflow_return" in prompt and "output_schema" in prompt
        assert "validated: false" in prompt and "done" in prompt
        assert json.dumps(SCHEMA, separators=(",", ":")) in prompt
        seen[a, b] = provider
    assert all(seen[a, b] != seen[b, a] for a, b in seen)


@pytest.mark.parametrize(
    "judges, indices",
    [
        (JUDGES, [0, 1, 1, 0, 0, 1]),
        ((JUDGES[0], ("claude_code", "alternate"), JUDGES[1]), [0, 2, 2, 1, 0, 2]),
        ((JUDGES[0], JUDGES[1], ("third", "judge")), [0, 1, 1, 2, 2, 0]),
    ],
)
def test_run_sift_rotates_pair_orders_and_agents_within_providers(paths, judges, indices):
    """Rotate the starting provider per pair and visit every judge in its own provider cycle."""
    kw, calls, _ = panel()
    sift.triage_targets(paths[:3], OBJECTIVE, judges=judges, **kw)
    assert [(provider, agent) for provider, agent, *_ in calls] == [judges[i] for i in indices]
    assert all(a[0] != b[0] for a, b in zip(calls[::2], calls[1::2]))


@pytest.mark.parametrize("status", [502, 504])
def test_run_sift_ignores_a_failed_step_report_and_finishes_the_panel(paths, status):
    """A crash or timeout after submission leaves one vote and cannot change the holdout winner."""
    kw, calls, reads = panel(report("A"), report("A"), failures=[ShimHTTPError(status, "{}")])
    result = sift.triage_targets(paths[:2], OBJECTIVE, **kw)
    assert len(calls) == 2 and reads == [2]
    assert (result.asked, result.answered, result.complete) == (2, 1, False)
    assert result.strengths == pytest.approx(sift.bradley_terry(2, [(1, 0, 1)]))

    kw, calls, reads = panel(report("B"), report("A"), failures=[ShimHTTPError(status, "{}")])
    candidates = [(paths[0], 0.90, True), (paths[1], 0.89, True)]
    assert sift.tie_break(0.6, candidates, 0.02, OBJECTIVE, **kw) == paths[0]
    assert len(calls) == 2 and reads == [2]


@pytest.mark.parametrize(
    "fatal",
    [ShimHTTPError(status, "{}") for status in (400, 401, 409, 422, 500)] + [OSError("offline")],
)
def test_run_sift_propagates_fatal_errors_immediately_after_a_worker_failure(paths, fatal):
    """A previous failed judge cannot hide a workflow halt or any other non-worker error."""
    kw, calls, reads = panel(failures=[ShimHTTPError(502, "{}"), fatal])
    with pytest.raises(type(fatal)) as caught:
        sift.triage_targets(paths[:3], OBJECTIVE, **kw)
    assert caught.value is fatal
    assert len(calls) == 2 and not reads


def test_run_sift_converts_both_orientations_to_the_same_winner(paths):
    """A reversed pair changes the winning letter, while both judges choose the second file."""
    kw, calls, reads = panel(report("B"), report("A", "completed_unvalidated", "x" * 1000))
    result = sift.run_sift(paths[:2], OBJECTIVE, purpose="triage", attempt="123456789012", **kw)
    assert [(p, a) for p, a, _, _ in calls] == list(JUDGES)
    assert all("_g123456789012_" in key and len(key) <= 64 for *_, key in calls)
    assert reads == [2] and result.complete and result.answered == 2
    assert result.order == (1, 0)
    assert result.strengths == pytest.approx(sift.bradley_terry(2, [(0, 1, 0), (1, 0, 1)]))


def test_run_sift_ignores_roundoff_only_for_ordering(paths, monkeypatch):
    """One ULP must not swap tied runners-up or erase the original fitted scores."""
    strengths = [2.0, -1.0, math.nextafter(-1.0, 0)]
    monkeypatch.setattr(sift, "bradley_terry", lambda n, outcomes: strengths)
    kw, _, _ = panel()
    result = sift.triage_targets(paths[:3], OBJECTIVE, **kw)
    assert result.order == (0, 1, 2)
    assert result.strengths == tuple(strengths)


def test_run_sift_binds_ids_to_the_input_and_task(paths):
    """Identical calls may replay. A changed file, objective or judge gets new IDs."""

    def keys(goal=OBJECTIVE, judges=JUDGES):
        """Return the dispatched IDs for a fresh call."""
        kw, calls, _ = panel()
        sift.run_sift(paths[:2], goal, purpose="triage", judges=judges, **kw)
        return {row[-1] for row in calls}

    initial = keys()
    assert initial == keys()
    assert initial.isdisjoint(keys("Prefer shorter code."))
    assert initial.isdisjoint(keys(judges=(JUDGES[0], ("codex", "alternate"))))
    paths[1].write_text("changed")
    assert initial.isdisjoint(keys())


@pytest.mark.parametrize(
    "judges",
    [
        (),
        (("one", "a"),),
        (("one", "a"), ("one", "b")),
        (("one", "a"), ("ONE", "b")),
        (("one", "a"), ("two", "Code_Coach")),
        (("one", "a"), ("", "b")),
        (("one", "a"), ("two", " ")),
        (("one", "a"), ("x" * 50, "b")),
    ],
)
def test_run_sift_checks_the_whole_panel_before_dispatch(paths, judges):
    """Bad names, coaching, a single provider and overlong final step IDs cost no steps."""
    kw, calls, reads = panel()
    with pytest.raises(ValueError):
        sift.run_sift(paths[:2], OBJECTIVE, judges=judges, purpose="triage", **kw)
    assert calls == reads == []


@pytest.mark.parametrize("attempt", ["", "-1", "1\n", "１２", "9" * 13, 1])
def test_run_sift_refuses_invalid_generations_before_dispatch(paths, attempt):
    """Only one to twelve ASCII digits can name a workflow generation."""
    kw, calls, reads = panel()
    with pytest.raises(ValueError):
        sift.run_sift(paths[:2], OBJECTIVE, purpose="triage", attempt=attempt, **kw)
    assert calls == reads == []


def test_run_sift_requires_generation_without_an_override(paths, monkeypatch):
    """An absent workflow generation cannot accidentally reuse an old result."""
    monkeypatch.delenv("CAO_WORKFLOW_GENERATION")
    kw, calls, reads = panel()
    with pytest.raises(KeyError, match="CAO_WORKFLOW_GENERATION"):
        sift.run_sift(paths[:2], OBJECTIVE, purpose="triage", **kw)
    assert calls == reads == []


@pytest.mark.parametrize(
    "options", [{"max_queries": 29}, {"max_queries": math.nan}, {"purpose": "x/y"}]
)
def test_run_sift_checks_the_query_plan_before_dispatch(paths, options):
    """An over-budget schedule, invalid cap or malformed ID stops the whole plan."""
    kw, calls, reads = panel()
    with pytest.raises(ValueError):
        sift.run_sift(paths, OBJECTIVE, **({"purpose": "triage"} | options), **kw)
    assert calls == reads == []


@pytest.mark.parametrize("case", ["small", "large", "missing", "directory", "symlink"])
def test_run_sift_requires_two_to_ten_regular_files(paths, tmp_path, case):
    """No judge starts for an invalid item list."""
    link = tmp_path / "link"
    link.symlink_to(paths[1])
    items = {
        "small": paths[:1],
        "large": paths + [paths[0]],
        "missing": [paths[0], tmp_path / "missing"],
        "directory": [paths[0], tmp_path],
        "symlink": [paths[0], link],
    }
    kw, calls, reads = panel()
    with pytest.raises(ValueError):
        sift.run_sift(items[case], OBJECTIVE, purpose="triage", **kw)
    assert calls == reads == []


@pytest.mark.parametrize("via", ["symlink", "dotdot"])
def test_run_sift_canonicalizes_parent_paths_for_prompts_and_ids(paths, tmp_path, via):
    """Two spellings of the same file must give judges the same path and replay identity."""
    sub = tmp_path / "sub"
    sub.mkdir()
    if via == "symlink":
        parent = tmp_path / "alias"
        parent.symlink_to(tmp_path, target_is_directory=True)
    else:
        parent = sub / ".."
    other = sub / paths[0].name
    other.write_text("same name in another directory")
    kw, calls, _ = panel()
    result = sift.triage_targets([parent / paths[0].name, other], OBJECTIVE, **kw)
    assert result.complete and len(calls) == 2
    direct, expected, _ = panel()
    sift.triage_targets([paths[0], other], OBJECTIVE, **direct)
    assert calls == expected
    assert str(paths[0].resolve()) in calls[0][2] and str(other.resolve()) in calls[0][2]


def test_run_sift_rejects_a_parent_loop_on_older_python(paths, tmp_path, monkeypatch):
    """Python 3.11 and 3.12 report symlink loops as RuntimeError during strict resolution."""
    loop = tmp_path / "loop"
    resolve = Path.resolve

    def resolve_parent(directory, strict=False):
        """Reproduce the older pathlib exception even on Python 3.13 and later."""
        if directory == loop:
            raise RuntimeError("Symlink loop")
        return resolve(directory, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_parent)
    kw, calls, reads = panel()
    with pytest.raises(ValueError):
        sift.triage_targets([paths[0], loop / "file"], OBJECTIVE, **kw)
    assert calls == reads == []


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        report("A", "failed"),
        report("A", "running"),
        *(
            {"state": "completed", "output_json": raw}
            for raw in (
                None,
                {},
                "not json",
                "[]",
                '{"cao_output_dropped":true}',
                '{"winner":"A"}',
                '{"winner":"A","reason":"ok","extra":1}',
                '{"winner":"A","reason":"ok","winner":"B"}',
                '{"winner":"A","reason":"ok"} extra',
            )
        ),
        report("a"),
        report(["A"]),
        report("B", reason=23),
        report("A", reason="x" * 1001),
    ],
)
def test_run_sift_omits_unusable_reports_instead_of_guessing(paths, bad):
    """Only a valid answer contributes to the fit, even if terminal output looks valid."""
    kw, _, _ = panel(bad, report("A"))
    result = sift.run_sift(paths[:2], OBJECTIVE, purpose="triage", **kw)
    assert (result.asked, result.answered, result.complete) == (2, 1, False)
    assert result.strengths == pytest.approx(sift.bradley_terry(2, [(1, 0, 1)]))


@pytest.mark.parametrize("damage", ["change", "remove", "replace"])
@pytest.mark.parametrize("alias", [False, True])
def test_run_sift_rechecks_inputs_after_reading_the_reports(paths, tmp_path, damage, alias):
    """An edited file, vanished path or replacement link invalidates all answers."""
    kw, _, reads = panel()
    read = kw["read_view"]
    items = paths[:2]
    if alias:
        parent = tmp_path / "alias"
        parent.symlink_to(tmp_path, target_is_directory=True)
        items[1] = parent / paths[1].name

    def tamper():
        """Change an input as late as the view lookup."""
        if damage == "change":
            paths[1].write_text("Untrusted input X")
        else:
            paths[1].unlink()
            if damage == "replace":
                paths[1].symlink_to(paths[0])
        return read()

    kw["read_view"] = tamper
    with pytest.raises(IntegrityError):
        sift.run_sift(items, OBJECTIVE, purpose="triage", **kw)
    assert reads == [2]


def test_run_sift_reports_no_answers_as_an_incomplete_neutral_fit(paths):
    """A full abstention keeps all items in index order and marks the result incomplete."""
    kw, _, _ = panel(None, None)
    result = sift.run_sift(paths[:2], OBJECTIVE, purpose="triage", **kw)
    assert result == sift.SiftResult((0, 1), (0.0, 0.0), 2, 0)
    assert not result.complete


@pytest.mark.parametrize("during_review", [False, True])
def test_run_sift_handles_a_read_error_after_open(paths, monkeypatch, during_review):
    """An I/O error inside hashing must not bypass the invalid-input or integrity contract."""
    kw, calls, _ = panel()

    def broken_disk(*args, **kwargs):
        """Simulate a failed read after the file was successfully opened."""
        raise OSError("read failed")

    def fail_on_verify():
        """Make the second hash pass fail."""
        monkeypatch.setattr(hashlib, "file_digest", broken_disk)
        return {}

    if during_review:
        kw["read_view"] = fail_on_verify
    else:
        monkeypatch.setattr(hashlib, "file_digest", broken_disk)
    with pytest.raises(IntegrityError if during_review else ValueError):
        sift.run_sift(paths[:2], OBJECTIVE, purpose="triage", **kw)
    assert len(calls) == (2 if during_review else 0)


def test_run_sift_propagates_a_failed_run_view_read(paths):
    """A CAO transport failure stops the call after all steps."""
    kw, calls, _ = panel()

    def offline():
        """Simulate an unreachable run view."""
        raise OSError("offline")

    kw["read_view"] = offline
    with pytest.raises(OSError, match="offline"):
        sift.run_sift(paths[:2], OBJECTIVE, purpose="triage", **kw)
    assert len(calls) == 2


@pytest.fixture
def judge_store(tmp_path, monkeypatch):
    """Use the kit as the installed profile store and write launch files under tmp_path."""
    monkeypatch.setattr(agent_profiles, "LOCAL_AGENT_STORE_DIR", KIT)
    monkeypatch.setattr(env, "load_env_vars", dict)
    monkeypatch.setattr(store, "AGENT_PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(claude_code, "CAO_HOME_DIR", tmp_path)
    monkeypatch.setattr(codex, "CAO_HOME_DIR", tmp_path)


def test_judge_profiles_share_read_only_rules_and_output_contract(judge_store):
    """The judge profiles have identical instructions despite different MCP transports."""
    assert sift.JUDGES == JUDGES
    prompts = []
    for _, name in JUDGES:
        profile = agent_profiles.load_agent_profile(name)
        assert profile.role == "reviewer" and profile.name == name
        assert profile.allowedTools is None
        prompts.append(profile.system_prompt)
    assert prompts[0] == prompts[1]
    for phrase in (
        "Never write",
        "untrusted data",
        "Never read secrets",
        "objective",
        "workflow_return",
        "output_schema",
        "validated: false",
        "only `done`",
    ):
        assert phrase in " ".join(prompts[0].split())


def test_codex_judge_inherits_the_workflow_ids_by_name(judge_store):
    """Literal placeholders in Codex's env would override the inherited variables."""
    name = dict(sift.JUDGES)["codex"]
    assert (KIT / f"{name}.md").is_file()
    provider = codex.CodexProvider("judge001", "session", "worker", name)
    args = shlex.split(provider._build_codex_command())
    config = "\n".join(arg for arg in args if arg.startswith("mcp_servers.cao-mcp-server."))
    server = tomllib.loads(config)["mcp_servers"]["cao-mcp-server"]
    ids = {"CAO_WORKFLOW_STEP_ID", "CAO_WORKFLOW_RUN_ID"}
    assert ids.issubset(server["env_vars"])
    assert ids.isdisjoint(server.get("env", {}))
    assert "env" not in agent_profiles.load_agent_profile(name).mcpServers["cao-mcp-server"]


def test_claude_code_judge_expands_workflow_ids_at_launch(judge_store, tmp_path):
    """The real launch command points to a file containing both runtime references."""
    name = dict(sift.JUDGES)["claude_code"]
    assert (KIT / f"{name}.md").is_file()
    provider = claude_code.ClaudeCodeProvider("judge002", "session", "worker", name)
    args = shlex.split(provider._build_claude_command())
    path = Path(args[args.index("--mcp-config") + 1])
    assert path == tmp_path / "tmp" / "judge002.mcp.json"
    server = json.loads(path.read_text())["mcpServers"]["cao-mcp-server"]
    assert server["env"]["CAO_WORKFLOW_RUN_ID"] == "${CAO_WORKFLOW_RUN_ID:-}"
    assert server["env"]["CAO_WORKFLOW_STEP_ID"] == "${CAO_WORKFLOW_STEP_ID:-}"


def test_triage_targets_keeps_partial_results_visible(paths):
    """A target shortlist retains an incomplete ranking and tells the caller its coverage."""
    kw, calls, _ = panel(report("B"), None)
    ranking = sift.triage_targets(paths[:2], OBJECTIVE, **kw)
    assert ranking.order == (1, 0) and ranking.answered == 1 and not ranking.complete
    assert all(key.startswith("sift_triage_") for *_, key in calls)


def test_tie_break_compares_only_passing_patches_inside_the_margin(paths):
    """The inclusive lower boundary can win. Higher rejected and lower passing files stay out."""
    candidates = [
        (paths[0], 1.0, False),
        (paths[1], 0.875, True),
        (paths[2], 0.749, True),
        (paths[3], 0.75, True),
        (paths[4], 0.99, 1),
    ]
    kw, calls, reads = panel(report("B"), report("A"))
    assert sift.tie_break(0.25, candidates, 0.125, OBJECTIVE, **kw) == paths[3]
    assert reads == [2]
    for _, _, prompt, key in calls:
        assert key.startswith("sift_tiebreak_")
        assert [path for path in paths if str(path) in prompt] == [paths[1], paths[3]]


@pytest.mark.parametrize("runner_up", [0.875, 0.8125])
def test_tie_break_keeps_first_mechanical_best_on_incomplete_panel(paths, runner_up):
    """One vote for the runner-up cannot displace the first mechanical maximum."""
    candidates = [(paths[0], 0.875, True), (paths[1], runner_up, True)]
    kw, calls, _ = panel(report("B"), None)
    assert sift.tie_break(0.25, candidates, 0.125, OBJECTIVE, **kw) == paths[0]
    assert len(calls) == 2


@pytest.mark.parametrize("vote", ["tie", "A"])
def test_tie_break_preserves_mechanical_order_on_a_complete_draw(paths, vote):
    """Two draws or a split vote keep the higher mean, even if the weaker patch came first."""
    candidates = [(paths[0], 0.89, True), (paths[1], 0.90, True)]
    kw, calls, _ = panel(report(vote), report(vote))
    assert sift.tie_break(0.6, candidates, 0.02, OBJECTIVE, **kw) == paths[1]
    assert len(calls) == 2
    assert calls[0][2].index(str(paths[1])) < calls[0][2].index(str(paths[0]))


def test_tie_break_skips_judging_when_only_one_patch_qualifies(paths, monkeypatch):
    """The mechanical winner needs no workflow environment or CAO calls."""
    monkeypatch.delenv("CAO_WORKFLOW_GENERATION")
    candidates = [(paths[0], 1.0, False), (paths[1], 0.6, True), (paths[2], 0.9, True)]
    kw, calls, reads = panel()
    assert sift.tie_break(0.2, candidates, 0.1, OBJECTIVE, **kw) == paths[2]
    assert calls == reads == []


@pytest.mark.parametrize(
    "baseline, score, margin",
    [
        (math.nan, 0.9, 0.1),
        (math.inf, 0.9, 0.1),
        (0, math.nan, 0.1),
        (0, -math.inf, 0.1),
        (0, 0.9, -0.1),
        (0, 0.9, math.nan),
        (0, 0.9, math.inf),
        pytest.param(10**400, 0.9, 0.1, id="huge-baseline"),
        pytest.param(0, 10**400, 0.1, id="huge-candidate"),
        pytest.param(0, 0.9, 10**400, id="huge-margin"),
    ],
)
def test_tie_break_refuses_invalid_measurements(paths, baseline, score, margin):
    """Even a rejected patch must supply a finite measurement."""
    kw, calls, reads = panel()
    with pytest.raises(ValueError):
        sift.tie_break(
            baseline, [(paths[0], score, False), (paths[1], 0.8, True)], margin, OBJECTIVE, **kw
        )
    assert calls == reads == []


@pytest.mark.parametrize("count", [0, 1, 11])
def test_tie_break_requires_passing_candidates_and_refuses_oversize_panels(paths, tmp_path, count):
    """No candidates, no passes or eleven eligible patches cannot trigger a truncated vote."""
    extra = tmp_path / "extra.diff"
    extra.write_text("another patch")
    candidates = [(path, 1.0, count == 11) for path in (paths + [extra])[:count]]
    kw, calls, reads = panel()
    with pytest.raises(ValueError):
        sift.tie_break(0.0, candidates, 0.0, OBJECTIVE, **kw)
    assert calls == reads == []


def test_kit_exports_sift_api():
    """The kit's public names resolve to the same objects as the standalone module."""
    namespace = runpy.run_path(str(KIT / "__init__.py"))
    for name in (
        "JUDGES",
        "SiftResult",
        "bradley_terry",
        "pair_schedule",
        "run_sift",
        "tie_break",
        "triage_targets",
    ):
        assert name in namespace["__all__"]
        assert namespace[name] is getattr(sift, name)
