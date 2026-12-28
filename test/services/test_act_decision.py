"""The decision about a measured action: the order of the steps, for every pair of conditions."""

from dataclasses import replace
from itertools import combinations
from pathlib import Path

import pytest

from cli_agent_orchestrator.services.actions.decision import Context, decide
from cli_agent_orchestrator.services.actions.models import (
    ActionIntent,
    DiffFacts,
    Finding,
    HistoryFacts,
    Measurement,
    Reason,
    RemoteFacts,
    RemoteRef,
)
from cli_agent_orchestrator.services.actions.rules import Rule, Rules
from cli_agent_orchestrator.services.secret_gate import pattern_names

HEAD, BASE, TIP = "1" * 40, "2" * 40, "3" * 40
GAPS = {"lines_unknown", "content_opaque", "lfs_pointer"}
KINDS = ("open_pr", "push_branch", "comment", "edit_pr_text", "merge")
STRENGTH = ("allow", "ask", "hold", "refuse")


ALWAYS = {"possible_secret", "protected_path", "third_party"}


def case(**changes) -> dict:
    """An action that a confirmed rule allows: 73 changed lines, 150 allowed."""
    values = {
        "kind": "open_pr",
        "repo": "acme/shop",
        "reasons": (),
        "findings": (),
        "protected": (),
        "lines": (61, 12),
        "scan_complete": True,
        "base_source": "github",
        "destination": None,
        "pull_request": "none",
        "fast_forward": True,
        "before": 0,
        "stopped": False,
        "branch_owned": True,
        "third_party": False,
        "status": "confirmed",
        "max_lines": 150,
        "rule_repo": "acme/shop",
        "head_oid": HEAD,
        "base_oid": BASE,
        "base_ref": RemoteRef("present", BASE),
        "commits": 1,
        "history": True,
        "unread": (),
        "measured_for": {},
        "rules_workplace": "shop",
    }
    assert changes.keys() <= values.keys()
    return values | changes


def answer(**changes):
    v = case(**changes)
    push = v["kind"] == "push_branch"
    destination = v["destination"] or (RemoteRef("present", TIP) if push else RemoteRef("absent"))
    repo = v["repo"]
    intent = ActionIntent("shop", v["kind"], "github.com", repo, "main", repo, "fix", "HEAD")
    diff = v["lines"] and DiffFacts(4, *v["lines"], (), (), False)
    unread = tuple(r for r in v["reasons"] if r.code in GAPS - {"lines_unknown"})
    unread += v["unread"]
    history = HistoryFacts(v["commits"], (), v["findings"], v["before"], unread)
    facts = Measurement(
        v["reasons"],
        RemoteFacts(v["base_ref"], destination, v["pull_request"]),
        v["head_oid"],
        v["base_oid"],
        v["base_source"],
        None,
        v["fast_forward"],
        diff,
        history if v["history"] else None,
        v["findings"],
        v["protected"],
        v["scan_complete"],
        replace(intent, **v["measured_for"]),
    )
    # A rule for every kind, so that no rule is missing by accident.
    written = tuple(Rule(kind, v["rule_repo"], v["max_lines"]) for kind in KINDS)
    rules = Rules(v["rules_workplace"], Path("rules.json"), v["status"], "", b"", written)
    return decide(intent, facts, rules, Context(v["stopped"], v["branch_owned"], v["third_party"]))


def reason(code: str, effect: str) -> dict:
    return {"reasons": (Reason(code, effect, ""),)}


# One condition each: its name, what it changes, the answer and the code it leads to.
CONDITIONS = [
    ("locked kind", {"kind": "merge"}, "refuse", "kind_locked"),
    ("secret", {"findings": (Finding("aws_access_key", "file"),)}, "refuse", "secret_found"),
    ("blocker", reason("destination_exists", "blocker"), "refuse", "destination_exists"),
    ("unknown fact", reason("offline", "incomplete"), "refuse", "offline"),
    (
        "unknown branch owner",
        {"kind": "push_branch", "branch_owned": None},
        "refuse",
        "branch_owner_unknown",
    ),
    # Only an action with commits has a scan, so this one sets the kind too.
    (
        "scan with a gap",
        {"kind": "open_pr", "scan_complete": False},
        "refuse",
        "not_measured",
    ),
    ("facts of another action", {"measured_for": {"head": "x"}}, "refuse", "facts_mismatch"),
    ("rules of another workplace", {"rules_workplace": "blog"}, "refuse", "rules_mismatch"),
    ("no plain name", {"repo": "ac\u212ae/shop"}, "refuse", "target_invalid"),
    ("stopped", {"stopped": True}, "hold", "stopped"),
    (
        "unreadable file",
        {**reason("content_opaque", "incomplete"), "scan_complete": False},
        "ask",
        "content_opaque",
    ),
    (
        "LFS pointer",
        {**reason("lfs_pointer", "incomplete"), "scan_complete": False},
        "ask",
        "lfs_pointer",
    ),
    (
        "uncounted file",
        {**reason("lines_unknown", "incomplete"), "lines": (None, None)},
        "ask",
        "lines_unknown",
    ),
    ("possible secret", {"findings": (Finding("bearer_token", "file"),)}, "ask", "possible_secret"),
    ("protected path", {"protected": (".github/ci.yml",)}, "ask", "protected_path"),
    ("third party", {"kind": "comment", "third_party": True}, "ask", "third_party"),
    ("no rules file", {"status": "missing"}, "ask", "rules_missing"),
    ("changed rules", {"status": "changed"}, "ask", "rules_changed"),
    ("other repository", {"rule_repo": "acme/other"}, "ask", "no_rule"),
    ("over the limit", {"max_lines": 72}, "ask", "over_limit"),
]


def test_a_matching_rule_allows():
    decision = answer()
    assert (decision.answer, decision.reasons) == ("allow", ("rule_matched",))
    assert decision.rule == Rule("open_pr", "acme/shop", 150)


@pytest.mark.parametrize(
    "name, changes, expected, code", CONDITIONS, ids=[c[0] for c in CONDITIONS]
)
def test_one_condition(name, changes, expected, code):
    decision = answer(**changes)
    assert (decision.answer, decision.reasons) == (expected, (code,))


def pairs():
    for one, two in combinations(CONDITIONS, 2):
        shared = one[1].keys() & two[1].keys()
        if shared <= {"reasons"}:
            changes = one[1] | two[1]
            if shared:
                changes = changes | {"reasons": one[1]["reasons"] + two[1]["reasons"]}
            yield pytest.param(one, two, changes, id=f"{one[0]} + {two[0]}")


@pytest.mark.parametrize("one, two, changes", list(pairs()))
def test_of_two_conditions_the_stronger_answer_wins(one, two, changes):
    decision = answer(**changes)
    strongest = max(one[2], two[2], key=STRENGTH.index)
    assert decision.answer == strongest
    expected = [code for _, _, result, code in (one, two) if result == strongest]
    if strongest == "refuse":
        # A refusal names every missing fact, also one that alone would only ask.
        expected = [code for *_, code in (one, two) if code in expected or code in GAPS]
        if len(expected) == 2 and "not_measured" in expected and not GAPS & set(expected):
            expected.remove("not_measured")  # Only if nothing else says what is missing.
    elif strongest == "ask":
        # Of the questions, what always asks comes before what is wrong with the rules.
        always = [code for code in expected if code in GAPS | ALWAYS]
        expected = always or expected[:1]
    assert sorted(decision.reasons) == sorted(expected)


@pytest.mark.parametrize("lines, expected", [((100, 50), "allow"), ((100, 51), "ask")])
def test_the_limit_itself_is_allowed_and_one_line_more_asks(lines, expected):
    decision = answer(lines=lines)
    assert decision.answer == expected
    assert decision.rule is not None  # Both show the rule and its limit.


def test_a_rule_without_a_limit_allows_any_size():
    assert answer(max_lines=None, lines=(90_000, 1)).answer == "allow"


@pytest.mark.parametrize("status", ["missing", "unreadable", "invalid", "unconfirmed", "changed"])
def test_rules_that_are_not_confirmed_allow_nothing(status):
    decision = answer(status=status)
    assert (decision.answer, decision.reasons) == ("ask", (f"rules_{status}",))
    assert decision.rule is None


@pytest.mark.parametrize("name", pattern_names())
def test_only_the_two_broad_patterns_ask_and_every_other_one_refuses(name):
    # A pattern that is added later refuses, too, until somebody calls it broad.
    broad = name in ("bearer_token", "secret_assignment")
    found = Finding(name, "file")
    decision = answer(findings=(found,), max_lines=None)
    expected = ("ask", ("possible_secret",)) if broad else ("refuse", ("secret_found",))
    assert (decision.answer, decision.reasons) == expected
    assert decision.rule is None


@pytest.mark.parametrize("order", [1, -1])
def test_a_key_next_to_a_lookalike_refuses(order):
    both = (Finding("bearer_token", "file"), Finding("github_pat", "file"))[::order]
    decision = answer(findings=both)
    assert (decision.answer, decision.reasons) == ("refuse", ("secret_found",))


def test_a_lookalike_excuses_nothing_else():
    found = {"findings": (Finding("secret_assignment", "file"),)}
    assert answer(**found, **reason("offline", "incomplete")).reasons == ("offline",)
    assert answer(**found, base_oid=None).reasons == ("not_measured",)
    assert answer(**found, stopped=True).answer == "hold"
    decision = answer(**found, **GAP, protected=(".github/ci.yml",))
    assert decision.answer == "ask"
    assert decision.reasons == ("possible_secret", "protected_path", "content_opaque")


def test_matches_that_were_there_before_do_not_refuse():
    assert answer(before=86).answer == "allow"


@pytest.mark.parametrize(
    "changes",
    [
        {"lines": None},
        {"lines": (None, None)},
        {"base_source": "local"},
        {"base_source": None},
        {"destination": RemoteRef()},
        {"destination": RemoteRef("present", TIP)},
        {"destination": RemoteRef("absent", TIP)},
        {"destination": RemoteRef("unknown", TIP)},
        {"pull_request": "unknown"},
        {"pull_request": "open"},
        {"kind": "push_branch", "fast_forward": None},
        {"kind": "push_branch", "fast_forward": False},
        {"kind": "push_branch", "scan_complete": False},
        {"kind": "push_branch", "destination": RemoteRef("present")},
        {"kind": "push_branch", "destination": RemoteRef("present", "main")},
        {"kind": "push_branch", "destination": RemoteRef("absent", TIP)},
        {"kind": "push_branch", "destination": RemoteRef("unknown", TIP)},
        {"head_oid": None},
        {"head_oid": "HEAD"},
        {"base_oid": None},
        {"base_ref": RemoteRef("absent")},
        {"base_ref": RemoteRef()},
        {"base_ref": RemoteRef("present", TIP)},
        {"base_ref": RemoteRef("absent", BASE)},
        {"base_ref": RemoteRef("unknown", BASE)},
        {"base_ref": RemoteRef(), "base_oid": None},
        {"history": False},
        {"commits": None},
    ],
)
def test_a_missing_fact_refuses_even_if_no_reason_names_it(changes):
    decision = answer(max_lines=None, **changes)
    assert (decision.answer, decision.reasons) == ("refuse", ("not_measured",))


def test_an_empty_measurement_is_never_allowed():
    intent = ActionIntent("shop", "open_pr", "github.com", "a/b", "main", "a/b", "fix", "HEAD")
    rules = Rules("shop", Path("r"), "confirmed", "", b"", (Rule("open_pr", "a/b"),))
    decision = decide(intent, Measurement(()), rules, Context())
    assert (decision.answer, decision.reasons) == ("refuse", ("facts_mismatch",))
    decision = decide(intent, Measurement((), intent=intent), rules, Context())
    assert (decision.answer, decision.reasons) == ("refuse", ("not_measured",))


@pytest.mark.parametrize(
    "change",
    [
        {"workplace": "blog"},
        {"base_ref": "dev"},
        {"destination_ref": "x"},
        {"title": "t"},
        {"body": "b"},
    ],
)
def test_facts_count_only_for_exactly_the_same_action(change):
    assert answer(measured_for=change).reasons == ("facts_mismatch",)


GAP = {**reason("content_opaque", "incomplete"), "scan_complete": False}


def test_a_file_that_cannot_be_read_asks_and_no_rule_allows_it():
    both = (Reason("lines_unknown", "incomplete", ""), Reason("content_opaque", "incomplete", ""))
    decision = answer(reasons=both, lines=(None, None), scan_complete=False, max_lines=None)
    assert (decision.answer, decision.reasons) == ("ask", ("lines_unknown", "content_opaque"))
    assert decision.rule is None


@pytest.mark.parametrize(
    "changes",
    [
        {"lines": (None, None)},
        {"lines": None},
        {"base_source": "local"},
        {"destination": RemoteRef()},
        {"base_ref": RemoteRef("unknown", BASE)},
        {"pull_request": "unknown"},
        {"head_oid": None},
        {"base_oid": None},
        {"history": False},
        {"commits": None},
        {"kind": "push_branch", "fast_forward": None},
    ],
)
def test_a_file_that_cannot_be_read_excuses_no_other_missing_fact(changes):
    decision = answer(**GAP, **changes)
    assert (decision.answer, decision.reasons) == ("refuse", ("content_opaque", "not_measured"))


@pytest.mark.parametrize("effects", [["blocker"], ["blocker", "incomplete"]])
@pytest.mark.parametrize("code", sorted(GAPS))
def test_a_file_code_that_blocks_refuses(code, effects):
    reasons = tuple(Reason(code, effect, "") for effect in effects)
    for scan_complete in (True, False):
        decision = answer(reasons=reasons, scan_complete=scan_complete)
        assert (decision.answer, set(decision.reasons)) == ("refuse", {code})


def test_a_file_code_that_blocks_only_in_the_scan_refuses():
    decision = answer(**GAP, unread=(Reason("content_opaque", "blocker", ""),))
    assert (decision.answer, decision.reasons) == ("refuse", ("content_opaque", "not_measured"))


def test_a_gap_that_only_the_scan_itself_names_refuses():
    decision = answer(**GAP, unread=(Reason("scan_limit", "incomplete", ""),))
    assert (decision.answer, decision.reasons) == ("refuse", ("content_opaque", "not_measured"))


def test_an_uncounted_file_does_not_excuse_a_gap_in_the_scan():
    gap = reason("lines_unknown", "incomplete")
    decision = answer(**gap, lines=(None, None), scan_complete=False)
    assert (decision.answer, decision.reasons) == ("refuse", ("lines_unknown", "not_measured"))


@pytest.mark.parametrize("code", ["commit_opaque", "objects_missing", "scan_limit", "rename_limit"])
def test_any_other_gap_refuses(code):
    decision = answer(**reason(code, "incomplete"), scan_complete=False)
    assert (decision.answer, decision.reasons) == ("refuse", (code,))


@pytest.mark.parametrize("kind", ["comment", "edit_pr_text"])
def test_an_action_without_its_own_measurement_is_never_allowed(kind):
    decision = answer(kind=kind)
    assert (decision.answer, decision.reasons) == ("ask", ("no_rule",))


def test_a_push_needs_a_branch_of_the_workplace():
    assert answer(kind="push_branch").answer == "allow"
    assert answer(kind="push_branch", branch_owned=False).reasons == ("branch_not_owned",)
    assert answer(kind="open_pr", branch_owned=None).answer == "allow"


@pytest.mark.parametrize("kind", ["comment", "edit_pr_text"])
@pytest.mark.parametrize("third_party", [True, None])
def test_something_of_another_person_or_of_unknown_owner_always_asks(kind, third_party):
    decision = answer(kind=kind, third_party=third_party)
    assert (decision.answer, decision.reasons) == ("ask", ("third_party",))


def test_a_notice_alone_changes_nothing_and_every_refusal_is_named():
    assert answer(**reason("protected_path", "notice")).answer == "allow"
    both = (Reason("offline", "incomplete", ""), Reason("secret_found", "blocker", ""))
    decision = answer(reasons=both, findings=(Finding("aws_access_key", "title"),))
    assert decision.reasons == ("offline", "secret_found")


def test_a_rule_is_for_exactly_one_repository_and_kind():
    rule = Rule("open_pr", "Acme/Shop")
    intent = ActionIntent(
        *("shop", "open_pr", "github.com", "acme/shop", "main", "acme/shop", "fix", "HEAD")
    )
    assert rule.covers(intent)  # GitHub ignores case in names.
    for change in (
        {"kind": "push_branch"},
        {"host": "example.com"},
        {"base_repo": "acme/shop2"},
        {"push_repo": "me/shop"},
        {"base_repo": "me/shop", "push_repo": "me/shop"},
    ):
        assert not rule.covers(replace(intent, **change))
