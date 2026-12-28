"""Contract checks for the feature map in docs/feature-map/."""

from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

from cli_agent_orchestrator.utils.markdown_links import validate_markdown_links

REPO_ROOT = Path(__file__).resolve().parents[1]
FEATURE_MAP = REPO_ROOT / "docs" / "feature-map"
README = FEATURE_MAP / "README.md"

# The four questions docs/feature-map/README.md asks every entry to answer.
REQUIRED_SECTIONS = (
    "What exists",
    "How a user reaches it",
    "How to drive it",
    "What usually lies",
)

# The table that "Adding an entry" tells authors to add each file to.
SWEEP_ORDER_HEADING = "Sweep order"

_PARSER = MarkdownIt("commonmark").enable("table")


def _entries():
    return sorted(path for path in FEATURE_MAP.glob("*.md") if path.name != "README.md")


def _tokens(path):
    return _PARSER.parse(path.read_text(encoding="utf-8"))


def _h2_headings(tokens):
    """Text of each level-2 heading. Code blocks of any fence style are not headings."""
    return [
        tokens[index + 1].content.strip()
        for index, token in enumerate(tokens)
        if token.type == "heading_open" and token.tag == "h2"
    ]


def _has_section(headings, name):
    # A heading may qualify its name, as providers.md's "What usually lies (all providers)".
    return any(heading == name or heading.startswith(name + " ") for heading in headings)


def _sweep_order_link_targets(tokens):
    """Files linked from the first table after the Sweep order heading, resolved."""
    targets = set()
    in_section = in_table = False
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h2":
            in_section = tokens[index + 1].content.strip() == SWEEP_ORDER_HEADING
        elif in_section and token.type == "table_open":
            in_table = True
        elif in_table and token.type == "table_close":
            break
        elif in_table and token.type == "inline":
            for child in token.children or ():
                href = child.attrGet("href") if child.type == "link_open" else None
                if not isinstance(href, str):
                    continue
                parts = urlsplit(href)
                if parts.scheme or parts.netloc or not parts.path:
                    continue
                targets.add((FEATURE_MAP / unquote(parts.path)).resolve())
    return targets


def test_feature_map_has_entries():
    assert _entries(), "docs/feature-map/ has no entry files besides README.md"


def test_every_feature_map_entry_has_the_four_sections():
    missing = {}
    for entry in _entries():
        headings = _h2_headings(_tokens(entry))
        absent = [name for name in REQUIRED_SECTIONS if not _has_section(headings, name)]
        if absent:
            missing[entry.name] = absent
    assert not missing, f"feature-map entries missing a '## ' section: {missing}"


def test_feature_map_sweep_order_table_links_every_entry():
    targets = _sweep_order_link_targets(_tokens(README))
    assert targets, f"no links found in the '## {SWEEP_ORDER_HEADING}' table of README.md"
    unlinked = [entry.name for entry in _entries() if entry.resolve() not in targets]
    assert (
        not unlinked
    ), f"docs/feature-map/README.md's '{SWEEP_ORDER_HEADING}' table does not link: {unlinked}"


def test_feature_map_readme_links_resolve():
    # The same validator CI's "Validate Markdown links" step runs, on this one file.
    errors = validate_markdown_links(REPO_ROOT, [README])
    assert not errors, "\n".join(str(error) for error in errors)
