"""The rules file of a workplace and its confirmation. Every test has its own CAO home."""

import json
import os
import re
import threading
from pathlib import Path

import pytest

from cli_agent_orchestrator.services.actions import rules as action_rules
from cli_agent_orchestrator.services.actions.rules import (
    Rule,
    RulesError,
    confirm_rules,
    load_rules,
    render_rules,
)

SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"
RULE = {"allow": "open_pr", "repo": "acme/shop", "max_lines": 150}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(action_rules, "CAO_HOME_DIR", tmp_path / "cao")
    return tmp_path / "cao"


def write(home: Path, content: object, workplace: str = "shop") -> Path:
    path = home / "act" / workplace / "rules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(content, (str, bytes)):
        content = json.dumps(content)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return path


def document(*rules: object) -> dict:
    return {"version": 1, "rules": list(rules)}


def yes(shown) -> bool:
    return True


# --- What the file may say -------------------------------------------------------------------


def test_the_example_is_valid(home):
    write(home, action_rules.EXAMPLE)
    rules = load_rules("shop")
    assert rules.status == "unconfirmed"
    assert rules.written == (Rule("open_pr", "OWNER/NAME", 150),)


@pytest.mark.parametrize(
    "content, words",
    [
        ("", "not JSON: line 1"),
        ('{"version": 1,\n "rules": [}', "not JSON: line 2"),
        (b"\xff\xfe", "not UTF-8"),
        ("[]", "not a JSON object"),
        ("[" * 60_000, "it is n"),  # Not JSON, or nested too deeply: depends on the Python.
        ('{"version": 1, "version": 1, "rules": []}', "given twice"),
        (
            '{"version": 1, "rules": [{"allow": "open_pr", "repo": "a/b", "repo": "a/c"}]}',
            "given twice",
        ),
        ({"rules": []}, '"version" must be 1'),
        ({"version": 2, "rules": []}, '"version" must be 1'),
        ({"version": True, "rules": []}, '"version" must be 1'),
        ({"version": 1}, '"rules" must be a list'),
        ({"version": 1, "rules": {}}, '"rules" must be a list'),
        ({"version": 1, "rules": [], "x\x1b[2J": 1}, "the file has an unknown key: x\\x1b[2J"),
        (document("open_pr"), "rule 1 is not an object"),
        (document(RULE, {**RULE, "max_line": 1}), "rule 2 has an unknown key: max_line"),
        (document({"repo": "acme/shop"}), 'rule 1: "allow" must be open_pr or push_branch'),
        (document({**RULE, "allow": "comment"}), '"allow" must be'),
        (document({**RULE, "allow": ["open_pr"]}), '"allow" must be'),
        (document({"allow": "open_pr"}), '"repo" must be OWNER/NAME'),
        (document({**RULE, "repo": "ac.me/shop"}), '"repo" must be OWNER/NAME'),
        (document({**RULE, "repo": "ann_/shop"}), '"repo" must be OWNER/NAME'),
        (document({**RULE, "repo": "acme/*"}), '"repo" must be OWNER/NAME'),
        (document({**RULE, "repo": "acme"}), '"repo" must be OWNER/NAME'),
        (document({**RULE, "repo": "acme/shop\n"}), '"repo" must be OWNER/NAME'),
        (document({**RULE, "repo": "ac\u212ae/shop"}), '"repo" must be OWNER/NAME'),
        (document(RULE, {**RULE, "repo": f"acme/{SECRET}"}), 'rule 2: "repo" looks like a secret'),
        *(
            (document({**RULE, "max_lines": value}), "whole number from 1")
            for value in (0, -1, True, 1.5, "150", None)
        ),
        (document(RULE, {**RULE, "repo": "ACME/shop", "max_lines": 9}), "rule 2 is for the same"),
    ],
)
def test_a_file_with_a_mistake_allows_nothing_and_says_where(home, content, words):
    write(home, content)
    rules = load_rules("shop")
    assert rules.status == "invalid" and words in rules.detail
    assert rules.active == rules.written == ()
    assert SECRET not in rules.detail
    with pytest.raises(RulesError, match="not valid"):
        confirm_rules("shop", lambda shown: pytest.fail("asked about a broken file"))


def test_a_parser_that_gives_up_allows_nothing(home, monkeypatch):
    def give_up(*args, **kwargs):
        raise RecursionError

    write(home, document(RULE))
    monkeypatch.setattr(action_rules.json, "loads", give_up)
    assert load_rules("shop").status == "invalid"
    assert "nested too deeply" in load_rules("shop").detail


def test_one_repository_can_have_a_rule_for_each_action(home):
    write(home, document(RULE, {"allow": "push_branch", "repo": "acme/shop"}))
    rules = load_rules("shop")
    assert rules.written == (Rule("open_pr", "acme/shop", 150), Rule("push_branch", "acme/shop"))
    assert render_rules(rules) == [
        "Allow opening a pull request in acme/shop, up to 150 added plus deleted lines, "
        "as CAO estimates them",
        "Allow a push to a branch in acme/shop, of any size",
        "  (still refused for now: CAO can't tell yet whose branch it is)",
    ]
    write(home, document())
    assert render_rules(load_rules("shop")) == ["No rule"]


def test_a_missing_file_and_one_that_cannot_be_read(home):
    assert load_rules("shop").status == "missing"
    path = write(home, " " * (action_rules.MAX_BYTES + 1))
    assert (load_rules("shop").status, load_rules("shop").active) == ("unreadable", ())
    path.unlink()
    path.mkdir()
    assert load_rules("shop").status == "unreadable"
    path.rmdir()
    os.mkfifo(path)  # Would wait for a writer for ever.
    assert "not a regular file" in load_rules("shop").detail
    with pytest.raises(RulesError, match="can't be read"):
        confirm_rules("shop", yes)


@pytest.mark.parametrize("name", ["", "..", "../shop", "Shop", "a/b", "a\n", "-a", "a" * 65])
def test_a_workplace_name_never_leaves_its_folder(name):
    with pytest.raises(ValueError):
        load_rules(name)


# --- The confirmation ------------------------------------------------------------------------


def test_only_confirmed_bytes_are_active(home):
    path = write(home, document(RULE))
    assert (load_rules("shop").status, load_rules("shop").active) == ("unconfirmed", ())
    assert confirm_rules("shop", yes) is True
    rules = load_rules("shop")
    assert rules.status == "confirmed" and rules.active == (Rule("open_pr", "acme/shop", 150),)
    receipt = path.with_name("confirmed.json")
    assert receipt.stat().st_mode & 0o777 == 0o600
    assert json.loads(receipt.read_text())["trust"] == "advisory"

    original = path.read_bytes()
    path.write_bytes(original + b"\n")  # The same rules, but not the bytes that were read.
    assert (load_rules("shop").status, load_rules("shop").active) == ("changed", ())
    path.write_bytes(original)
    assert load_rules("shop").status == "confirmed"
    path.write_bytes(b"{")
    assert (load_rules("shop").status, load_rules("shop").active) == ("invalid", ())


def test_a_no_records_nothing_and_keeps_an_earlier_yes(home):
    path = write(home, document(RULE))
    assert confirm_rules("shop", lambda shown: False) is False
    assert [entry.name for entry in path.parent.iterdir()] == ["rules.json"]
    confirm_rules("shop", yes)
    confirm_rules("shop", lambda shown: False)
    assert load_rules("shop").status == "confirmed"


@pytest.mark.parametrize("change", ["edit", "delete", "break"])
def test_a_file_that_changes_during_the_question_is_not_confirmed(home, change):
    path = write(home, document(RULE))

    def ask(shown) -> bool:
        if change == "edit":
            write(home, document({**RULE, "max_lines": 9000}))
        elif change == "delete":
            path.unlink()
        else:
            path.write_text("{")
        return True

    with pytest.raises(RulesError, match="changed while you were reading"):
        confirm_rules("shop", ask)
    assert load_rules("shop").active == ()
    assert not path.with_name("confirmed.json").exists()


def test_an_old_question_does_not_undo_a_newer_confirmation(home):
    write(home, document(RULE))
    newer = document({**RULE, "max_lines": 9})

    def ask(shown) -> bool:
        write(home, newer)
        assert confirm_rules("shop", yes)
        return True

    with pytest.raises(RulesError):
        confirm_rules("shop", ask)
    assert load_rules("shop").active == (Rule("open_pr", "acme/shop", 9),)


def test_two_confirmations_at_the_same_time_leave_one_good_receipt(home):
    write(home, document(RULE))
    meet, results = threading.Barrier(4), []

    def ask(shown) -> bool:
        meet.wait(10)
        return True

    threads = [
        threading.Thread(target=lambda: results.append(confirm_rules("shop", ask)))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert results == [True] * 4 and load_rules("shop").status == "confirmed"
    names = sorted(entry.name for entry in (home / "act" / "shop").iterdir())
    assert names == ["confirmed.json", "rules.json"]


def test_a_write_that_fails_keeps_the_state_before(home, monkeypatch):
    write(home, document(RULE))

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(action_rules, "unlocked_atomic_write", full)
        with pytest.raises(RulesError, match="No space left"):
            confirm_rules("shop", yes)
    assert load_rules("shop").status == "unconfirmed"


def test_a_confirmation_needs_the_one_lock_of_its_workplace(home, monkeypatch):
    path = write(home, document(RULE))
    real, held = action_rules.strict_identity_lock, []

    class Lock:
        def __init__(self, identity, target):
            assert identity == f"act-rules:{path}"
            self.lock = real(identity, target)

        def __enter__(self):
            self.lock.__enter__()
            held.append(True)

        def __exit__(self, *error):
            held.append(False)
            return self.lock.__exit__(*error)

    def write_receipt(*args, **kwargs):
        assert held == [True]
        return publish(*args, **kwargs)

    publish = action_rules.unlocked_atomic_write
    monkeypatch.setattr(action_rules, "strict_identity_lock", Lock)
    monkeypatch.setattr(action_rules, "unlocked_atomic_write", write_receipt)
    assert confirm_rules("shop", yes) and held == [True, False]


def test_a_confirmation_is_for_one_workplace(home):
    first = write(home, document(RULE))
    confirm_rules("shop", yes)
    other = write(home, first.read_bytes(), workplace="blog")
    other.with_name("confirmed.json").write_bytes(first.with_name("confirmed.json").read_bytes())
    assert (load_rules("blog").status, load_rules("blog").active) == ("unconfirmed", ())
    assert load_rules("shop").status == "confirmed"


@pytest.mark.parametrize(
    "change",
    [
        lambda receipt: "",
        lambda receipt: receipt[:-10],
        lambda receipt: "[]",
        lambda receipt: receipt.replace('"version": 1', '"version": 2'),
        lambda receipt: receipt.replace('"trust": "advisory"', '"trust": "full"'),
        lambda receipt: receipt.replace("{", '{"more": 1, ', 1),
        lambda receipt: json.dumps({"sha256": json.loads(receipt)["sha256"]}),
        lambda receipt: json.dumps(
            {k: v for k, v in json.loads(receipt).items() if k != "confirmed_at"}
        ),
    ],
)
def test_a_receipt_that_is_not_complete_confirms_nothing(home, change):
    path = write(home, document(RULE))
    confirm_rules("shop", yes)
    receipt = path.with_name("confirmed.json")
    receipt.write_text(change(receipt.read_text()))
    assert (load_rules("shop").status, load_rules("shop").active) == ("unconfirmed", ())


GOOD_TIME = "2026-12-26T10:00:00Z"


@pytest.mark.parametrize(
    "change, status",
    [
        ({}, "confirmed"),
        ({"confirmed_at": GOOD_TIME}, "confirmed"),
        ({"sha256": "0" * 64}, "changed"),
        ({"version": True}, "unconfirmed"),
        ({"version": 1.0}, "unconfirmed"),
        ({"version": 2}, "unconfirmed"),
        ({"workplace": "blog"}, "unconfirmed"),
        ({"trust": "full"}, "unconfirmed"),
        *(({"sha256": value}, "unconfirmed") for value in (None, "0" * 63, "x" * 64, 1)),
        *(
            ({"confirmed_at": value}, "unconfirmed")
            for value in (
                *(None, 1, "", "soon", "2026-12-26", "2026-13-26T10:00:00Z"),
                *("2026-12-26T10:00:00", "2026-12-26T10:00:00+01:00", "2026-12-26T1:00:00Z"),
            )
        ),
    ],
)
def test_each_field_of_a_receipt_is_checked(home, change, status):
    path = write(home, document(RULE))
    confirm_rules("shop", yes)
    receipt = path.with_name("confirmed.json")
    receipt.write_text(json.dumps({**json.loads(receipt.read_text()), **change}))
    assert load_rules("shop").status == status


def test_the_receipt_has_the_time_in_utc(home):
    path = write(home, document(RULE))
    confirm_rules("shop", yes)
    time = json.loads(path.with_name("confirmed.json").read_text())["confirmed_at"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", time)


@pytest.mark.parametrize("linked", ["rules.json", "shop", "act"])
def test_a_link_below_the_home_is_not_followed(home, tmp_path, linked):
    path = write(home, document(RULE))
    confirm_rules("shop", yes)
    place = {"rules.json": path, "shop": path.parent, "act": path.parent.parent}[linked]
    place.rename(tmp_path / "moved")
    place.symlink_to(tmp_path / "moved")
    rules = load_rules("shop")
    assert (rules.status, rules.active) == ("unreadable", ()) and "link" in rules.detail
    with pytest.raises(RulesError, match="link"):
        confirm_rules("shop", yes)


def test_the_home_itself_can_be_a_link(home, tmp_path):
    write(home, document(RULE))
    home.rename(tmp_path / "moved")
    home.symlink_to(tmp_path / "moved")
    assert confirm_rules("shop", yes) and load_rules("shop").status == "confirmed"


def test_a_linked_receipt_confirms_nothing_and_is_replaced_not_followed(home, tmp_path):
    path = write(home, document(RULE))
    confirm_rules("shop", yes)
    receipt, other = path.with_name("confirmed.json"), tmp_path / "other.json"
    receipt.rename(other)
    receipt.symlink_to(other)
    before = other.read_bytes()
    assert load_rules("shop").status == "unconfirmed"
    assert confirm_rules("shop", yes) and load_rules("shop").status == "confirmed"
    assert not receipt.is_symlink() and other.read_bytes() == before


def test_a_folder_that_becomes_a_link_during_the_question_is_not_written(home, tmp_path):
    path = write(home, document(RULE))

    def ask(shown) -> bool:
        path.parent.rename(tmp_path / "moved")
        path.parent.symlink_to(tmp_path / "moved")
        return True

    with pytest.raises(RulesError, match="changed while"):
        confirm_rules("shop", ask)
    assert [entry.name for entry in (tmp_path / "moved").iterdir()] == ["rules.json"]


def test_a_receipt_that_cannot_be_read_confirms_nothing(home):
    path = write(home, document(RULE))
    path.with_name("confirmed.json").mkdir()
    assert load_rules("shop").status == "unconfirmed"
