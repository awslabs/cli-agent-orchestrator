"""``next``: where a run goes after a step, and the YAML format version that admits it.

Format 2 gives every step a required ``next``: a step id lower in the list, nothing (the
run ends), or a list of cases that decide on an earlier answer. This file owns the
validation of that key, the version rules around it, and the 1-to-2 upgrade that gives an
old spec a ``next`` it never wrote:

- every ``next`` grammar rule, through the non-raising ``validate_spec_text`` surface;
- the case-list shape (``when``/``to``, a closing ``else``) and the completeness rule
  that lets a list with no ``else`` always find a path;
- what a step may read: only steps on every path to it, plus, in a case, its own answer;
- the ``version`` rules: no ``version`` is format 1, ``next`` needs format 2, a newer
  format needs a newer CAO, and a version that is not a whole number fails;
- ``upgrade_spec_data`` and the keys it removes, ``spec_from_snapshot`` for a run
  journaled under either format, and ``dump_spec_yaml`` writing an empty ``next:``.

Companion to ``test_workflow.py`` (the rest of the grammar) and
``test/services/test_workflow_when.py`` (what the engine does with a decision).
"""

import json

import pytest
import yaml

from cli_agent_orchestrator.models.workflow import (
    WorkflowSpec,
    dump_spec_yaml,
    spec_from_snapshot,
    upgrade_spec_data,
    validate_spec_text,
)

#: Left out of a spec entirely, as opposed to written empty (``None``).
_OMIT = object()

#: An answer shape with one field of each type a comparison may read.
_CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "fail"]},
        "count": {"type": "integer"},
        "ok": {"type": "boolean"},
    },
    "required": ["verdict", "count", "ok"],
}


def _step(sid, nxt=None, **fields):
    """One step: id/provider/agent/prompt, with ``next`` unless ``nxt`` is ``_OMIT``."""
    step = {"id": sid, "provider": "p", "agent": "a", "prompt": f"do {sid}"}
    if nxt is not _OMIT:
        step["next"] = nxt
    step.update(fields)
    return step


def _spec_doc(steps, **top):
    """A format-2 spec document; a top-level key set to ``_OMIT`` is left out."""
    doc = {"version": 2, "name": "wf", "steps": steps}
    doc.update(top)
    return {key: value for key, value in doc.items() if value is not _OMIT}


def _spec_text(steps, **top):
    return yaml.safe_dump(_spec_doc(steps, **top), sort_keys=False, allow_unicode=True)


def _case(when, to):
    return {"when": when, "to": to}


def _else(to):
    return {"else": to}


def _decide_text(cases, **decide_fields):
    """``check`` answers, ``decide`` routes on that answer, ``last`` ends the run."""
    steps = [
        _step("check", "decide", output_schema=_CHECK_SCHEMA),
        _step("decide", cases, **decide_fields),
        _step("last", None),
    ]
    return _spec_text(steps)


def _errors(text):
    return validate_spec_text(text)[0].errors


class TestNextIsRequired:
    def test_a_step_without_next_fails_naming_the_step(self):
        result, spec = validate_spec_text(_spec_text([_step("s1", _OMIT)]))
        assert spec is None
        assert (result.status, result.errors) == (
            "fail",
            [
                "step 's1': next is required (a step id, a list of cases, or next: with "
                "nothing after it to end the run)"
            ],
        )

    def test_every_step_missing_next_is_named_in_file_order(self):
        result = validate_spec_text(_spec_text([_step("s1", _OMIT), _step("s2", _OMIT)]))[0]
        assert [e.split(":")[0] for e in result.errors] == ["step 's1'", "step 's2'"]

    def test_a_misspelled_step_key_fails_rather_than_being_ignored(self):
        """``whn:`` cannot quietly make a guarded step run every time."""
        result = validate_spec_text(_spec_text([_step("s1", None, whn="x")]))[0]
        assert (result.status, result.errors) == ("fail", ["step 's1': unknown key 'whn'"])

    def test_an_unknown_top_level_key_fails(self):
        result = validate_spec_text(_spec_text([_step("s1")], **{"stpes": 1}))[0]
        assert (result.status, result.errors) == (
            "fail",
            ["unknown key 'stpes' at the top of the workflow"],
        )

    def test_an_unknown_key_inside_a_next_case_fails(self):
        text = _decide_text([{"wen": "steps.check.output.ok == true", "to": "last"}, _else("last")])
        assert _errors(text) == ["step 'decide': next case 1 has unknown key 'wen'"]

    def test_next_with_nothing_after_it_ends_the_run(self):
        result, spec = validate_spec_text(_spec_text([_step("s1", None)]))
        assert (result.status, result.errors) == ("pass", [])
        assert spec.steps[0].next is None


class TestNextTargets:
    def test_a_target_that_does_not_exist_fails(self):
        assert _errors(_spec_text([_step("s1", "ghost")])) == [
            "step 's1': next names step 'ghost', which does not exist"
        ]

    def test_a_target_above_the_step_fails(self):
        text = _spec_text([_step("s1", "s2"), _step("s2", "s1")])
        assert _errors(text) == [
            "step 's2': next names step 's1', which is not below it (next only points down "
            "the list)"
        ]

    def test_a_step_cannot_point_at_itself(self):
        assert _errors(_spec_text([_step("s1", "s1")])) == [
            "step 's1': next names step 's1', which is not below it (next only points down "
            "the list)"
        ]

    def test_a_case_target_above_the_step_fails(self):
        """A case target is held to the same rule as a plain ``next``."""
        text = _decide_text([_case("steps.check.output.ok == true", "check"), _else("last")])
        assert _errors(text) == [
            "step 'decide': next names step 'check', which is not below it (next only points "
            "down the list)"
        ]

    def test_a_case_can_skip_the_step_below(self):
        steps = [
            _step(
                "gate",
                [_case("steps.gate.output.ok == true", "work"), _else("report")],
                output_schema=_CHECK_SCHEMA,
            ),
            _step("work", "report"),
            _step("report", None),
        ]
        result, spec = validate_spec_text(_spec_text(steps))
        assert (result.status, result.errors) == ("pass", [])
        assert [case.target for case in spec.steps[0].next] == ["work", "report"]

    def test_a_step_no_next_leads_to_cannot_be_reached(self):
        steps = [_step("s1", "s3"), _step("s2", "s3"), _step("s3", None)]
        assert _errors(_spec_text(steps)) == ["step 's2' cannot be reached: no next leads to it"]

    def test_a_step_every_path_ends_before_cannot_be_reached(self):
        steps = [_step("s1", None), _step("s2", None)]
        assert _errors(_spec_text(steps)) == ["step 's2' cannot be reached: no next leads to it"]


class TestCaseListShape:
    def test_a_case_needs_when_and_to_or_else(self):
        text = _decide_text([{"to": "last"}, _else("last")])
        assert _errors(text) == ["step 'decide': next case 1 needs when and to, or else"]

    def test_a_when_case_must_write_to(self):
        """Written empty and left out differ: a missing target is never an accidental end."""
        text = _decide_text([{"when": "steps.check.output.ok == true"}, _else("last")])
        assert _errors(text) == [
            "step 'decide': next case 1 needs to: a step id, or to: with nothing after it "
            "to end the run"
        ]

    def test_to_written_empty_ends_the_run(self):
        text = _decide_text([_case("steps.check.output.ok == true", None), _else("last")])
        result, spec = validate_spec_text(text)
        assert (result.status, result.errors) == ("pass", [])
        assert [case.target for case in spec.steps[1].next] == [None, "last"]

    def test_else_written_empty_ends_the_run(self):
        text = _decide_text([_case("steps.check.output.ok == true", "last"), _else(None)])
        result, spec = validate_spec_text(text)
        assert (result.status, result.errors) == ("pass", [])
        assert spec.steps[1].next[-1].is_else is True
        assert spec.steps[1].next[-1].target is None

    def test_else_must_be_the_last_case(self):
        text = _decide_text([_else("last"), _case("steps.check.output.ok == true", "last")])
        assert _errors(text) == ["step 'decide': else must be the last case of next"]

    def test_an_else_case_cannot_also_have_to(self):
        text = _decide_text(
            [_case("steps.check.output.ok == true", "last"), {"else": "last", "to": "last"}]
        )
        assert _errors(text) == ["step 'decide': next case 2 is else, so it cannot also have to"]

    def test_a_case_cannot_have_both_when_and_else(self):
        text = _decide_text([{"when": "steps.check.output.ok == true", "else": "last"}])
        assert _errors(text) == [
            "step 'decide': next case 1 has both when and else",
            "step 'decide': next case 1 needs to: a step id, or to: with nothing after it "
            "to end the run",
        ]

    def test_an_empty_case_list_fails(self):
        # One reason, naming the step: the message holds no "; ", which
        # validate_spec_text splits on.
        text = _decide_text([])
        result = validate_spec_text(text)[0]
        assert (result.status, result.errors) == (
            "fail",
            [
                "step 'decide': next is an empty list, so write next: with nothing after it "
                "to end the run"
            ],
        )

    def test_a_deciding_step_cannot_also_have_when(self):
        text = _decide_text(
            [_case("steps.check.output.ok == true", "last"), _else("last")],
            when="steps.check.output.verdict == 'pass'",
        )
        assert _errors(text) == [
            "step 'decide': a step whose next is a list of cases cannot also have when"
        ]

    def test_a_deciding_step_cannot_use_on_failure_continue(self):
        text = _decide_text(
            [_case("steps.check.output.ok == true", "last"), _else("last")],
            on_failure="continue",
        )
        assert _errors(text) == [
            "step 'decide': a step whose next is a list of cases cannot use on_failure: continue"
        ]

    def test_a_deciding_step_may_use_on_failure_halt(self):
        text = _decide_text(
            [_case("steps.check.output.ok == true", "last"), _else("last")], on_failure="halt"
        )
        assert validate_spec_text(text)[0].status == "pass"

    def test_a_case_comparison_must_be_one_comparison(self):
        text = _decide_text([_case("always", "last"), _else("last")])
        assert _errors(text) == [
            "step 'decide': next case 1 must be one comparison, steps.<id>.output.<field>, "
            "then ==, !=, >, >=, <, <=, contains or !contains, then a value: a quoted string, "
            "a whole number, true or false (got 'always')"
        ]

    def test_a_case_that_names_an_unknown_step_fails(self):
        text = _decide_text([_case("steps.ghost.output.ok == true", "last"), _else("last")])
        assert _errors(text) == [
            "step 'decide': next case 1 names step 'ghost', which is not this step or an "
            "earlier step"
        ]


class TestCaseListCompleteness:
    """A list with no ``else`` must cover every value of ONE field, so a decision always
    finds a path."""

    def test_cases_covering_every_enum_value_need_no_else(self):
        text = _decide_text(
            [
                _case("steps.check.output.verdict == 'pass'", "last"),
                _case("steps.check.output.verdict == 'fail'", None),
            ]
        )
        assert validate_spec_text(text)[0].status == "pass"

    def test_cases_covering_both_booleans_need_no_else(self):
        text = _decide_text(
            [
                _case("steps.check.output.ok == true", "last"),
                _case("steps.check.output.ok == false", "last"),
            ]
        )
        assert validate_spec_text(text)[0].status == "pass"

    def test_a_missing_enum_value_without_else_fails(self):
        text = _decide_text([_case("steps.check.output.verdict == 'pass'", "last")])
        assert _errors(text) == [
            "step 'decide': next does not cover every value of steps.check.output.verdict "
            '(missing "fail"), so add an else case'
        ]

    def test_a_missing_boolean_without_else_fails(self):
        text = _decide_text([_case("steps.check.output.ok == true", "last")])
        assert _errors(text) == [
            "step 'decide': next does not cover every value of steps.check.output.ok "
            "(missing false), so add an else case"
        ]

    def test_cases_on_more_than_one_field_without_else_fails(self):
        text = _decide_text(
            [
                _case("steps.check.output.verdict == 'pass'", "last"),
                _case("steps.check.output.ok == true", "last"),
            ]
        )
        assert _errors(text) == [
            "step 'decide': next has cases on more than one field, which may all be false, "
            "so add an else case"
        ]

    def test_a_case_other_than_equals_without_else_fails(self):
        text = _decide_text(
            [
                _case("steps.check.output.count > 3", "last"),
                _case("steps.check.output.count <= 3", "last"),
            ]
        )
        assert _errors(text) == [
            "step 'decide': next has cases other than ==, which may all be false, so add an "
            "else case"
        ]

    def test_a_field_with_no_enum_without_else_fails(self):
        text = _decide_text([_case("steps.check.output.count == 3", "last")])
        assert _errors(text) == [
            "step 'decide': next does not cover every value of steps.check.output.count, "
            "which has no enum, so add an else case"
        ]

    def test_an_else_case_covers_whatever_the_cases_miss(self):
        text = _decide_text([_case("steps.check.output.count == 3", "last"), _else("last")])
        assert validate_spec_text(text)[0].status == "pass"


class TestWhatAStepMayRead:
    """A step reads only the answers of steps on EVERY path to it, plus, in a case, its own."""

    def test_a_case_may_read_the_deciding_step_s_own_answer(self):
        steps = [
            _step(
                "decide",
                [
                    _case("steps.decide.output.verdict == 'pass'", "last"),
                    _else(None),
                ],
                output_schema=_CHECK_SCHEMA,
            ),
            _step("last", None),
        ]
        result, spec = validate_spec_text(_spec_text(steps))
        assert (result.status, result.errors) == ("pass", [])
        assert spec.steps[0].next[0].when == "steps.decide.output.verdict == 'pass'"

    def test_a_case_cannot_read_a_step_that_is_not_on_every_path(self):
        steps = [
            _step(
                "gate",
                [_case("steps.gate.output.ok == true", "side"), _else("join")],
                output_schema=_CHECK_SCHEMA,
            ),
            _step("side", "join", output_schema=_CHECK_SCHEMA),
            _step("join", [_case("steps.side.output.ok == true", None), _else(None)]),
        ]
        assert _errors(_spec_text(steps)) == [
            "step 'join' reads the answer of step 'side', which is not on every path to it"
        ]

    def test_a_when_cannot_read_a_step_that_is_not_on_every_path(self):
        steps = [
            _step(
                "gate",
                [_case("steps.gate.output.ok == true", "side"), _else("join")],
                output_schema=_CHECK_SCHEMA,
            ),
            _step("side", "join", output_schema=_CHECK_SCHEMA),
            _step("join", None, when="steps.side.output.ok == true"),
        ]
        assert _errors(_spec_text(steps)) == [
            "step 'join' reads the answer of step 'side', which is not on every path to it"
        ]

    def test_a_prompt_cannot_read_a_step_that_is_not_on_every_path(self):
        steps = [
            _step(
                "gate",
                [_case("steps.gate.output.ok == true", "side"), _else("join")],
                output_schema=_CHECK_SCHEMA,
            ),
            _step("side", "join"),
            _step("join", None, prompt="use {{steps.side.output.ok}}"),
        ]
        assert _errors(_spec_text(steps)) == [
            "step 'join' reads the answer of step 'side', which is not on every path to it"
        ]

    def test_a_step_on_every_path_can_be_read_after_the_paths_join(self):
        steps = [
            _step(
                "gate",
                [_case("steps.gate.output.ok == true", "left"), _else("right")],
                output_schema=_CHECK_SCHEMA,
            ),
            _step("left", "join"),
            _step("right", "join"),
            _step("join", None, prompt="use {{steps.gate.output.verdict}}"),
        ]
        result = validate_spec_text(_spec_text(steps))[0]
        assert (result.status, result.errors) == ("pass", [])


class TestNumericOperatorsInACase:
    @pytest.mark.parametrize("op", [">", ">=", "<", "<="])
    def test_a_whole_number_comparison_on_an_integer_field_passes(self, op):
        text = _decide_text([_case(f"steps.check.output.count {op} 3", "last"), _else("last")])
        result, spec = validate_spec_text(text)
        assert (result.status, result.errors) == ("pass", [])
        assert spec.steps[1].next[0].when == f"steps.check.output.count {op} 3"

    @pytest.mark.parametrize("op", [">", ">=", "<", "<="])
    def test_a_whole_number_comparison_on_a_string_field_fails(self, op):
        text = _decide_text([_case(f"steps.check.output.verdict {op} 3", "last"), _else("last")])
        assert _errors(text) == [
            f"step 'decide': next case 1 uses {op} on steps.check.output.verdict, which is a "
            "string, not a whole number"
        ]

    def test_a_whole_number_comparison_on_a_boolean_field_fails(self):
        text = _decide_text([_case("steps.check.output.ok > 0", "last"), _else("last")])
        assert _errors(text) == [
            "step 'decide': next case 1 uses > on steps.check.output.ok, which is a boolean, "
            "not a whole number"
        ]

    def test_a_whole_number_comparison_needs_a_whole_number(self):
        text = _decide_text([_case("steps.check.output.count > 'x'", "last"), _else("last")])
        assert _errors(text) == ["step 'decide': > needs a whole number, not 'x'"]


class TestVersion:
    def test_format_2_is_the_current_format(self):
        result = validate_spec_text(_spec_text([_step("s1", None)]))[0]
        assert (result.status, result.format_version, result.removed_keys) == ("pass", 2, [])

    def test_no_version_is_format_1_and_asks_for_an_upgrade(self):
        text = yaml.safe_dump(
            {"name": "wf", "steps": [_step("s1", _OMIT), _step("s2", _OMIT)]}, sort_keys=False
        )
        result, spec = validate_spec_text(text)
        assert (result.status, result.format_version) == ("upgrade_required", 1)
        assert result.errors == [
            "this workflow uses YAML format 1; upgrade it to format 2 before running it"
        ]
        # The spec returned with the result is the UPGRADED form, so the listing and the
        # run page can show it without the file being rewritten.
        assert spec.version == 2
        assert [step.next for step in spec.steps] == ["s2", None]

    def test_version_1_with_next_fails(self):
        text = _spec_text([_step("s1", None)], version=1)
        result, spec = validate_spec_text(text)
        assert (result.status, result.errors) == (
            "fail",
            ["next needs version: 2 at the top of the workflow"],
        )
        assert spec is None

    def test_version_1_without_next_is_format_1(self):
        text = _spec_text([_step("s1", _OMIT)], version=1)
        result = validate_spec_text(text)[0]
        assert (result.status, result.format_version) == ("upgrade_required", 1)

    def test_a_newer_format_needs_a_newer_cao(self):
        text = _spec_text([_step("s1", None)], version=3)
        assert _errors(text) == [
            "this workflow uses YAML format 3, which needs a newer CAO (this CAO reads format 2)"
        ]

    @pytest.mark.parametrize("version", ["2", 2.5, True, 0, -1, None, [2]])
    def test_a_version_that_is_not_a_whole_number_from_1_fails(self, version):
        text = yaml.safe_dump(
            {"version": version, "name": "wf", "steps": [_step("s1", None)]}, sort_keys=False
        )
        result, spec = validate_spec_text(text)
        assert (result.status, result.errors) == (
            "fail",
            ["version must be a whole number from 1 to 2"],
        )
        assert spec is None


class TestUpgradeSpecData:
    def test_a_format_1_spec_gets_next_in_declaration_order(self):
        upgrade = upgrade_spec_data(
            {"name": "wf", "steps": [_step("s1", _OMIT), _step("s2", _OMIT), _step("s3", _OMIT)]}
        )
        assert (upgrade.from_version, upgrade.removed_keys) == (1, [])
        assert upgrade.data["version"] == 2
        assert [step["next"] for step in upgrade.data["steps"]] == ["s2", "s3", None]

    def test_version_2_comes_first_in_the_upgraded_data(self):
        """``dump_spec_yaml`` keeps key order, so the written file opens with the version."""
        upgrade = upgrade_spec_data({"name": "wf", "steps": [_step("s1", _OMIT)]})
        assert list(upgrade.data) == ["version", "name", "steps"]

    def test_a_format_2_spec_comes_back_unchanged(self):
        data = _spec_doc([_step("s1", None)])
        upgrade = upgrade_spec_data(data)
        assert (upgrade.from_version, upgrade.removed_keys) == (2, [])
        assert upgrade.data == data

    def test_an_unknown_top_level_key_is_removed_and_listed(self):
        upgrade = upgrade_spec_data({"name": "wf", "retry": True, "steps": [_step("s1", _OMIT)]})
        assert upgrade.removed_keys == ["retry"]
        assert "retry" not in upgrade.data

    def test_an_unknown_step_key_is_removed_and_listed_with_its_step(self):
        upgrade = upgrade_spec_data(
            {"name": "wf", "steps": [_step("s1", _OMIT, whn="x", timeout=5)]}
        )
        assert upgrade.removed_keys == ["step 's1': whn", "step 's1': timeout"]
        assert set(upgrade.data["steps"][0]) == {"id", "provider", "agent", "prompt", "next"}

    def test_a_step_with_no_id_is_listed_by_its_position(self):
        upgrade = upgrade_spec_data(
            {"name": "wf", "steps": [{"provider": "p", "agent": "a", "prompt": "x", "whn": "y"}]}
        )
        assert upgrade.removed_keys == ["step '1': whn"]

    @pytest.mark.parametrize("key", [123, True, 4.5])
    def test_a_non_string_key_is_listed_as_text_and_never_raises(self, key):
        """``removed_keys`` is a ``List[str]``; YAML admits ``123: foo`` as a key."""
        upgrade = upgrade_spec_data(
            {key: "foo", "name": "wf", "steps": [_step("s1", _OMIT, **{str(key): "bar"})]}
        )
        assert upgrade.removed_keys == [str(key), f"step 's1': {key}"]
        assert all(isinstance(k, str) for k in upgrade.removed_keys)

    def test_a_removed_key_surfaces_on_the_validation_result(self):
        text = yaml.safe_dump(
            {"name": "wf", "retry": True, "steps": [_step("s1", _OMIT, whn="x")]},
            sort_keys=False,
        )
        result = validate_spec_text(text)[0]
        assert (result.status, result.format_version) == ("upgrade_required", 1)
        assert result.removed_keys == ["retry", "step 's1': whn"]

    def test_a_format_1_spec_with_a_non_string_key_fails_without_raising(self):
        result, spec = validate_spec_text("123: foo\nname: wf\nsteps: []\n")
        assert result.status == "fail"
        assert spec is None


class TestSpecFromSnapshot:
    #: What a run journaled before ``next`` existed carries: no ``version``, no ``next``.
    _FORMAT_1_SNAPSHOT = json.dumps(
        {
            "name": "wf",
            "description": "",
            "mode": "sequential",
            "inputs": {},
            "steps": [
                {"id": "s1", "provider": "p", "agent": "a", "prompt": "do s1", "retries": None},
                {"id": "s2", "provider": "p", "agent": "a", "prompt": "do s2", "retries": None},
            ],
        }
    )

    def test_a_format_1_snapshot_is_upgraded_in_memory(self):
        spec = spec_from_snapshot(self._FORMAT_1_SNAPSHOT)
        assert spec.version == 2
        # Declaration order is exactly the sequential run it was journaled as.
        assert [step.next for step in spec.steps] == ["s2", None]

    def test_a_format_2_snapshot_round_trips_with_its_cases(self):
        original = WorkflowSpec(
            **_spec_doc(
                [
                    _step(
                        "decide",
                        [_case("steps.decide.output.ok == true", "last"), _else(None)],
                        output_schema=_CHECK_SCHEMA,
                    ),
                    _step("last", None),
                ]
            )
        )
        rebuilt = spec_from_snapshot(original.model_dump_json())
        assert rebuilt.model_dump_json() == original.model_dump_json()
        assert [case.target for case in rebuilt.steps[0].next] == ["last", None]

    def test_a_snapshot_that_is_not_an_object_raises(self):
        with pytest.raises(ValueError, match="not an object"):
            spec_from_snapshot("[1, 2]")


class TestDumpSpecYaml:
    def test_an_ending_step_writes_next_with_nothing_after_it(self):
        text = dump_spec_yaml(upgrade_spec_data({"name": "wf", "steps": [_step("s1", _OMIT)]}).data)
        assert text.endswith("  next:\n")
        assert "null" not in text

    def test_a_chained_step_writes_the_id_below_it(self):
        text = dump_spec_yaml(
            upgrade_spec_data(
                {"name": "wf", "steps": [_step("s1", _OMIT), _step("s2", _OMIT)]}
            ).data
        )
        assert "  next: s2\n" in text
        assert text.endswith("  next:\n")

    def test_an_upgraded_spec_round_trips_as_a_passing_format_2_spec(self):
        upgraded = upgrade_spec_data(
            {"name": "wf", "steps": [_step("s1", _OMIT), _step("s2", _OMIT)]}
        ).data
        text = dump_spec_yaml(upgraded)
        assert text.startswith("version: 2\n")
        result, spec = validate_spec_text(text)
        assert (result.status, result.errors) == ("pass", [])
        assert [step.next for step in spec.steps] == ["s2", None]

    def test_a_case_list_round_trips_through_validation(self):
        data = _spec_doc(
            [
                _step(
                    "decide",
                    [_case("steps.decide.output.verdict == 'pass'", "last"), _else(None)],
                    output_schema=_CHECK_SCHEMA,
                ),
                _step("last", None),
            ]
        )
        result, spec = validate_spec_text(dump_spec_yaml(data))
        assert (result.status, result.errors) == ("pass", [])
        assert [case.target for case in spec.steps[0].next] == ["last", None]

    def test_a_multi_line_prompt_is_written_as_a_block(self):
        data = _spec_doc([_step("s1", None, prompt="line one\nline two\n")])
        text = dump_spec_yaml(data)
        assert "prompt: |\n" in text
        assert validate_spec_text(text)[0].status == "pass"


class TestNoElseNeedsAnAnswer:
    """A case list with no ``else`` covers every value, but only of an answer that exists.

    A step that can be skipped has no answer, and every case that reads it is false. So a
    list with no ``else`` is refused when a case reads such a step, or when the deciding
    step can itself be skipped. With an ``else`` the same workflows pass.
    """

    _SENT = {
        "type": "object",
        "properties": {"sent": {"type": "boolean"}},
        "required": ["sent"],
    }
    _GO = {"type": "object", "properties": {"go": {"type": "boolean"}}, "required": ["go"]}
    _DATA = {"type": "object", "properties": {"data": {"type": "string"}}, "required": ["data"]}
    _JUDGED = {
        "type": "object",
        "properties": {"verdict": {"type": "string", "enum": ["pass", "fail"]}},
        "required": ["verdict"],
    }

    def _report_then_decide(self, closing):
        """check -> report (when) -> decide on report's answer (the bot review's shape)."""
        cases = [
            _case("steps.report.output.sent == true", "notify"),
            _case("steps.report.output.sent == false", "archive"),
        ]
        return _spec_text(
            [
                _step("check", "report", output_schema=_CHECK_SCHEMA),
                _step(
                    "report",
                    "decide",
                    when="steps.check.output.verdict == 'pass'",
                    output_schema=self._SENT,
                ),
                _step("decide", cases + closing),
                _step("notify", None),
                _step("archive", None),
            ]
        )

    def _gate_fetch_judge(self, closing):
        """gate -> fetch (when) -> judge, whose prompt reads fetch and whose cases read its
        own answer (fanhongy's shape): judge is skipped as upstream_skipped."""
        cases = [
            _case("steps.judge.output.verdict == 'pass'", "ship"),
            _case("steps.judge.output.verdict == 'fail'", "fix"),
        ]
        return _spec_text(
            [
                _step("gate", "fetch", output_schema=self._GO),
                _step(
                    "fetch",
                    "judge",
                    when="steps.gate.output.go == true",
                    output_schema=self._DATA,
                ),
                _step(
                    "judge",
                    cases + closing,
                    prompt="judge {{steps.fetch.output.data}}",
                    output_schema=self._JUDGED,
                ),
                _step("ship", None),
                _step("fix", None),
            ]
        )

    def test_a_case_reading_a_step_with_when_needs_an_else(self):
        result = validate_spec_text(self._report_then_decide([]))[0]
        assert result.status == "fail"
        assert result.errors == [
            "step 'decide': its next needs an else, because step 'report' can be skipped"
        ]

    def test_a_deciding_step_whose_prompt_reads_a_skippable_step_needs_an_else(self):
        result = validate_spec_text(self._gate_fetch_judge([]))[0]
        assert result.status == "fail"
        assert result.errors == [
            "step 'judge': its next needs an else, because step 'fetch' can be skipped"
        ]

    @pytest.mark.parametrize("closing", [[_else("archive")], [_else(None)]])
    def test_the_same_decision_with_an_else_passes(self, closing):
        assert validate_spec_text(self._report_then_decide(closing))[0].status == "pass"

    @pytest.mark.parametrize("closing", [[_else("fix")], [_else(None)]])
    def test_the_same_skipped_decider_with_an_else_passes(self, closing):
        assert validate_spec_text(self._gate_fetch_judge(closing))[0].status == "pass"

    def test_a_skip_passes_on_through_prompts_that_read_a_skipped_step(self):
        """middle has no when, but its prompt reads report, so it can be skipped too."""
        text = _spec_text(
            [
                _step("check", "report", output_schema=_CHECK_SCHEMA),
                _step(
                    "report",
                    "middle",
                    when="steps.check.output.verdict == 'pass'",
                    output_schema=self._SENT,
                ),
                _step(
                    "middle",
                    "decide",
                    prompt="use {{steps.report.output.sent}}",
                    output_schema=self._SENT,
                ),
                _step(
                    "decide",
                    [
                        _case("steps.middle.output.sent == true", "last"),
                        _case("steps.middle.output.sent == false", "last"),
                    ],
                ),
                _step("last", None),
            ]
        )
        assert _errors(text) == [
            "step 'decide': its next needs an else, because step 'middle' can be skipped"
        ]

    def test_a_decision_on_steps_that_always_run_needs_no_else(self):
        """The plain complete case list from the existing grammar still passes."""
        cases = [
            _case("steps.check.output.verdict == 'pass'", "last"),
            _case("steps.check.output.verdict == 'fail'", "last"),
        ]
        assert validate_spec_text(_decide_text(cases))[0].status == "pass"


class TestNextShape:
    """A ``next`` of the wrong type is named by step, not left to Pydantic's message."""

    @pytest.mark.parametrize("value", [3, {"to": "b"}, ["b"], [{"when": "x", "to": "b"}, "b"]])
    def test_a_wrong_shaped_next_names_the_step(self, value):
        text = _spec_text([_step("a", value), _step("b", None)])
        assert _errors(text) == ["step 'a': next must be a step id, a list of cases, or empty"]


class TestUpgradeDropsAFormat1When:
    """Format 1 knew ``when`` but never ran it. The upgrade removes and lists it, so the
    upgraded workflow runs the same steps, from a file and from a run snapshot alike."""

    _FREE_TEXT = "{{steps.check.output.ok}} is false"
    _VALID = "steps.check.output.ok == false"

    def _format_1(self, when):
        return {
            "name": "wf",
            "steps": [
                {
                    "id": "check",
                    "provider": "p",
                    "agent": "a",
                    "prompt": "do check",
                    "output_schema": _CHECK_SCHEMA,
                },
                {
                    "id": "notify",
                    "provider": "p",
                    "agent": "a",
                    "prompt": "do notify",
                    "when": when,
                },
            ],
        }

    @pytest.mark.parametrize("when", [_FREE_TEXT, _VALID])
    def test_a_format_1_file_with_when_upgrades_and_lists_it(self, when):
        result, spec = validate_spec_text(yaml.safe_dump(self._format_1(when), sort_keys=False))
        assert result.status == "upgrade_required"
        assert result.removed_keys == ["step 'notify': when"]
        assert spec is not None
        assert [step.when for step in spec.steps] == [None, None]
        assert [step.next for step in spec.steps] == ["notify", None]

    @pytest.mark.parametrize("when", [_FREE_TEXT, _VALID])
    def test_the_upgraded_text_has_no_when_and_validates(self, when):
        upgraded = upgrade_spec_data(self._format_1(when))
        assert "when" not in upgraded.data["steps"][1]
        assert upgraded.removed_keys == ["step 'notify': when"]
        assert validate_spec_text(dump_spec_yaml(upgraded.data))[0].status == "pass"

    @pytest.mark.parametrize("when", [_FREE_TEXT, _VALID])
    def test_a_v2_5_5_snapshot_with_when_rebuilds_without_it(self, when):
        """The shape v2.5.5 journaled: ``model_dump_json`` of every step field, with
        ``when`` written null on the steps that had none."""
        snapshot = {"name": "wf", "description": "", "mode": "sequential", "inputs": {}}
        fields = {
            "engine": None,
            "output_schema": None,
            "when": None,
            "until": None,
            "max_iterations": None,
            "on_stall": None,
            "on_no_progress": None,
            "on_failure": None,
            "retries": None,
            "call": None,
            "params": None,
        }
        steps = []
        for raw in self._format_1(when)["steps"]:
            steps.append({**fields, **raw})
        snapshot["steps"] = steps
        spec = spec_from_snapshot(json.dumps(snapshot))
        assert [step.when for step in spec.steps] == [None, None]
        assert [step.next for step in spec.steps] == ["notify", None]

    def test_an_empty_when_is_removed_without_a_listing(self):
        """A snapshot writes ``when: null`` on every step. It said nothing, so it is not
        reported as a removed key."""
        data = self._format_1(None)
        upgraded = upgrade_spec_data(data)
        assert "when" not in upgraded.data["steps"][1]
        assert upgraded.removed_keys == []
