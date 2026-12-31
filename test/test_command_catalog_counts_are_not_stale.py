"""Keep live command totals and stale test references out of the TUI catalog docs."""

import re
from test.test_command_catalog_matches_click import CATALOG

import pytest

# These are the forms that previously duplicated the live count. Historical issue numbers and
# individual command names can still be documented in the catalog.
_LIVE_COUNT = re.compile(
    r"\*\*\d+ of them\*\*|\*\*\d+ as of this (?:merged )?branch\*\*|all \d+\*\*"
    r"|re-listing \d+ commands|totalling \d+|account for all \d+ leaf commands"
    r"|must list \d+ DISTINCT|summing to \d+|distinct\.len\(\) == \d+"
    r"|\b\d+/\d+/\d+\s*=\s*\d+\b|the_policy_distribution_is_\w+"
)


def test_the_command_count_is_derived():
    source = CATALOG.read_text(encoding="utf-8")
    assert "const COMMAND_COUNT: usize = CommandId::COUNT;" in source


def test_no_live_command_counts_in_prose_or_test_names():
    source = CATALOG.read_text(encoding="utf-8")
    assert "One row per leaf command" in source
    assert _LIVE_COUNT.search("The three policies are **24/18/119 = 161**.")
    assert not (
        counts := _LIVE_COUNT.findall(source)
    ), f"remove the repeated command counts: {counts}"


@pytest.mark.parametrize(
    "path", [CATALOG, CATALOG.with_name("guided_flow.rs")], ids=lambda p: p.name
)
def test_no_intra_doc_link_names_a_missing_test(path):
    source = path.read_text(encoding="utf-8")
    docs = " ".join(re.findall(r"^[ \t]*//[/!] ?(.*)$", source, re.M))
    # Local function links include test functions, which a normal rustdoc build omits.
    links = set(re.findall(r"\[`(?:tests::)?([a-z]\w*)`\](?![\[(])", docs))
    functions = set(
        re.findall(r"^[ \t]*(?:pub(?:\([^)]*\))? )?(?:async )?fn (\w+)\b", source, re.M)
    )
    missing = sorted(links - functions)
    assert not missing, f"{path.name} links to missing local functions: {missing}"
    assert (
        "`catalog.rs`'s distribution test" not in docs
    ), f"{path.name} refers to the removed catalog distribution test"
