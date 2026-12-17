"""Contract checks for the feature map in docs/feature-map/."""

import re
from pathlib import Path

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

LINK_TARGET = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def _entries():
    return sorted(path for path in FEATURE_MAP.glob("*.md") if path.name != "README.md")


def _section_headings(text):
    """Level-2 headings outside fenced code blocks."""
    headings = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence and line.startswith("## "):
            headings.append(line[3:].strip())
    return headings


def _has_section(headings, name):
    # A heading may qualify its name, as providers.md's "What usually lies (all providers)".
    return any(heading == name or heading.startswith(name + " ") for heading in headings)


def _local_link_targets(text):
    targets = []
    for target in LINK_TARGET.findall(text):
        if "://" in target or target.startswith(("#", "mailto:")):
            continue
        targets.append(target.split("#", 1)[0])
    return targets


def test_feature_map_has_entries():
    assert _entries(), "docs/feature-map/ has no entry files besides README.md"


def test_every_feature_map_entry_has_the_four_sections():
    missing = {}
    for entry in _entries():
        headings = _section_headings(entry.read_text(encoding="utf-8"))
        absent = [name for name in REQUIRED_SECTIONS if not _has_section(headings, name)]
        if absent:
            missing[entry.name] = absent
    assert not missing, f"feature-map entries missing a '## ' section: {missing}"


def test_feature_map_readme_links_every_entry():
    targets = set(_local_link_targets(README.read_text(encoding="utf-8")))
    unlinked = [entry.name for entry in _entries() if entry.name not in targets]
    assert not unlinked, f"docs/feature-map/README.md does not link: {unlinked}"


def test_feature_map_readme_links_point_at_existing_files():
    broken = sorted(
        {
            target
            for target in _local_link_targets(README.read_text(encoding="utf-8"))
            if not (FEATURE_MAP / target).is_file()
        }
    )
    assert not broken, f"docs/feature-map/README.md links to missing files: {broken}"
