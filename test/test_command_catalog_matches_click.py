"""The Rust TUI's command catalog must match the live Click tree (issue #321).

PLACEMENT IS DELIBERATE. This is a top-level test with NO ``@pytest.mark.e2e`` marker,
because every pytest invocation across all 8 CI workflows applies both
``--ignore=test/e2e`` and ``-m "not e2e"``. A guard that never runs is worse than no
guard, since it reads as coverage.

# Why this test exists

``tui/src/catalog.rs`` holds one row per leaf command, and its docs claim the closed
``CommandId`` enum eliminated the "a new command lands as silence" failure mode. It does
not, and the gap is precise: the exhaustive ``match`` makes an **unclassified variant** a
compile error, so a command cannot be added to the enum and forgotten. Nothing made a
**missing** variant anything at all — a command added to the Python CLI simply did not
exist as far as the TUI was concerned, and every Rust test stayed green because they all
compare the table against itself.

That was not hypothetical. Review on PR #547 predicted it; walking the tree found it
already true. ``cao memory relationships`` {list, inspect, promote, reject} were added by
PR #524 (issue #511, commit ``8e8695a``, 2026-08-03), landed on ``main``, merged into the
TUI branch, and never reached the catalog. The Rust side read 22/16/23 = 61 commands,
internally consistent and fully green, while the CLI had 65 leaves.

So the check has to cross the language boundary, and it has to walk the tree rather than
scrape ``--help`` — help-scraping is design defect #1 of the superseded TUI (``project.md``
mandated rule; issue #321 FR-1.3).

# What is asserted, and in both directions

- Every Click leaf has a catalog row. A missing one is the silence above.
- Every catalog row has a Click leaf. A stale one is a TUI offering a command that no
  longer exists, which fails at run time with a confusing error.

Both matter, and a one-directional test would pass through half of the drift.
"""

from __future__ import annotations

import re
from pathlib import Path

import click
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG = REPO_ROOT / "tui" / "src" / "catalog.rs"

ATTEMPT_LEAVES = {
    "backlog attempts",
    "backlog close-attempt",
    "conductor backlog clear",
    "conductor backlog set",
}
WAKE_LEAVES = {"backlog answer", "backlog needs-you", "backlog wakes"}

# The `flow` group is `hidden=True` (a deprecated alias for `schedule`, issue #378) and its six
# leaves ARE in the catalog, classified HIDE. So hidden-ness is not a reason to exclude a command
# from the table — the catalog's rule is that a hidden command is present and classified HIDE,
# never absent. This test therefore walks hidden commands too, which is what keeps the `flow`
# rows accounted for rather than silently tolerated either way.
pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(autouse=True)
def enabled_task_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("CAO_HOME_DIR", str(tmp_path))
    (tmp_path / "settings.json").write_text(
        '{"tasks":{"enabled":true},"backlog":{"enabled":true,"attempts":{"enabled":true},'
        '"wake":{"mode":"dry_run"}}}'
    )


def _click_leaves() -> set[str]:
    """Every leaf command's full path, e.g. ``memory relationships list``.

    Walks the command tree programmatically — never ``--help`` output. Help-scraping cannot
    see a parameter's type (``--agents`` is declared Click ``TEXT``, not ``Choice``), which is
    why the superseded TUI could not offer a picker, and it is a mandated prohibition.

    The root group is lazy, so its ``commands`` dict is empty; the walk goes through
    ``list_commands``/``get_command``, which works for lazy and eager groups alike.
    """
    from cli_agent_orchestrator.cli.main import cli

    def walk(command: click.Command, path: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
        if isinstance(command, click.Group):
            found: list[tuple[str, ...]] = []
            for name in command.list_commands(None):
                sub = command.get_command(None, name)
                if sub is not None:
                    found.extend(walk(sub, path + (name,)))
            return found
        return [path]

    return {" ".join(path) for path in walk(cli)}


def _catalog_rows() -> dict[str, str]:
    """Each catalog row's full command path mapped to its ``CommandId`` variant.

    Parsed from the Rust source with a regex rather than by building the crate: the parse is
    what makes this test runnable in the Python CI job, which has no Rust toolchain. The
    parse is asserted non-empty below, so a regex that stops matching fails loudly instead of
    reporting an empty catalog as a perfect match — that is the vacuous-guard shape this
    repo's history is full of.
    """
    source = CATALOG.read_text(encoding="utf-8")
    rows: dict[str, str] = {}

    for variant, body in re.findall(
        r"CommandId::(\w+) => Command \{(.*?)\n        \},", source, re.S
    ):
        parent_match = re.search(r'parent:\s*(?:Some\("([^"]+)"\)|None)', body)
        leaf_match = re.search(r'leaf_name:\s*"([^"]+)"', body)
        assert parent_match is not None, f"{variant} has no `parent:` field"
        assert leaf_match is not None, f"{variant} has no `leaf_name:` field"

        parent = parent_match.group(1)
        leaf = leaf_match.group(1)
        path = f"{parent} {leaf}" if parent else leaf
        assert path not in rows, f"duplicate catalog command path {path!r}"
        rows[path] = variant

    return rows


def _assert_click_matches_catalog(*, attempts: bool, wakes: bool) -> set[str]:
    expected = set(_catalog_rows())
    assert ATTEMPT_LEAVES | WAKE_LEAVES <= expected
    if not attempts:
        expected -= ATTEMPT_LEAVES
    if not wakes:
        expected -= WAKE_LEAVES
    actual = _click_leaves()
    assert actual == expected
    return actual


def test_the_catalog_parse_is_not_vacuous():
    """The regex must actually find rows, or every comparison below is trivially satisfied.

    An empty parse would make "every catalog row has a Click leaf" pass perfectly while
    checking nothing, and would make the missing-command direction report the entire CLI as
    absent — noisy, but only after someone edits the Rust formatting. Pinning a floor and a
    couple of known rows keeps the parse honest.
    """
    rows = _catalog_rows()

    assert len(rows) >= 60, (
        f"parsed only {len(rows)} catalog rows, which means the regex has stopped matching the "
        "Rust source's shape — every assertion in this file would then be vacuous"
    )
    assert rows.get("launch") == "Launch", (
        "the top-level `cao launch` row must parse with no parent; got " f"{rows.get('launch')!r}"
    )
    assert (
        rows.get("memory list") == "MemoryList"
    ), f"a grouped row must parse as `<parent> <leaf>`; got {rows.get('memory list')!r}"


def test_every_click_command_has_a_catalog_row():
    """A command added to the CLI must not be invisible to the TUI.

    This is the direction that was actually broken: four `cao memory relationships *` leaves
    existed in the CLI and in no catalog row.

    The remedy is deliberately stated in the failure message, because "add it to the table" is
    not the whole answer — `project.md`'s mandated rule is that a new or unclassified command
    defaults to **HIDE** until it is deliberately classified IN-APP or HANDOFF. Someone hitting
    this failure should not have to go looking for that rule.
    """
    click_leaves = _click_leaves()
    catalog = _catalog_rows()

    missing = sorted(click_leaves - set(catalog))
    assert not missing, (
        f"{len(missing)} CAO command(s) exist in the Click tree but have no row in "
        f"tui/src/catalog.rs, so the TUI does not know they exist: {missing}\n"
        "Add a row for each, and classify it HIDE unless it has been deliberately reviewed as "
        "IN-APP or HANDOFF — an unclassified command defaults to HIDE so an unvetted command "
        "cannot surface half-working (project.md, mandated). Add it to DISPLAY_ORDER and the "
        "`route()` match in tui/src/server.rs."
    )


def test_every_catalog_row_has_a_click_command():
    """A catalog row for a command that no longer exists is offered and then fails.

    The converse direction. A renamed or removed CLI command leaves a row that the TUI still
    lists — the operator selects it and gets an error from a command that is simply gone.
    """
    click_leaves = _click_leaves()
    catalog = _catalog_rows()

    stale = sorted(set(catalog) - click_leaves)
    assert not stale, (
        f"{len(stale)} catalog row(s) name a command that is not in the Click tree, so the TUI "
        f"would offer something that cannot run: {stale}\n"
        "Remove the row (and its CommandId variant, DISPLAY_ORDER entry, and `route()` arm), or "
        "correct its parent/leaf_name if the command was renamed."
    )


def test_the_display_order_has_each_click_leaf_once():
    """Every Click command must have one row and one display slot, including hidden ones."""
    source = CATALOG.read_text(encoding="utf-8")
    display = re.search(r"^pub\(crate\) const DISPLAY_ORDER:[^\n]* = \[([^\]]*)\n\];", source, re.M)
    assert display is not None, "could not find DISPLAY_ORDER in catalog.rs"
    listed = re.findall(r"CommandId::(\w+),", display.group(1))
    rows = _catalog_rows()
    click_leaves = _click_leaves()
    assert click_leaves, "the Click tree returned no commands"
    assert len(rows) == len(set(rows.values())), "the catalog contains a duplicate command ID"
    assert len(listed) == len(set(listed)), "DISPLAY_ORDER contains a duplicate command ID"
    assert set(listed) == set(rows.values()), (
        f"Missing from DISPLAY_ORDER: {sorted(set(rows.values()) - set(listed))}. "
        f"Missing from catalog rows: {sorted(set(listed) - set(rows.values()))}."
    )
    assert len(listed) == len(click_leaves)
