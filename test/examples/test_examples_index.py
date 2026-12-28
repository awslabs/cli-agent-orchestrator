"""The examples tree stays grouped, and every example is documented and indexed.

``examples/`` holds only ``README.md`` and the five group folders. Each example
is ``examples/<group>/<name>/`` with its own ``README.md``, a row in the group's
``README.md``, and a line in ``examples/README.md``. Folders that hold several
examples (``CONTAINERS``) list each of theirs in their own ``README.md``.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
GROUPS = ("basics", "integrations", "ui", "deploy", "showcases")
CONTAINERS = (
    "integrations/agent-plugins",
    "integrations/plugins",
    "showcases/robotics",
    "ui/ag-ui",
    "ui/apps",
    "ui/apps/cao-shelf",
)
_LINK = re.compile(r"\]\(([^)\s#]+)")


def _links(readme: Path) -> set[str]:
    """Return every relative link target in ``readme``, normalised to a repo path."""
    out = set()
    for target in _LINK.findall(readme.read_text(encoding="utf-8")):
        if re.match(r"^[a-z]+:", target):
            continue
        resolved = (readme.parent / target).resolve()
        if resolved.name == "README.md":
            resolved = resolved.parent
        out.add(str(resolved))
    return out


def _children(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if p.is_dir())


def _examples() -> list[Path]:
    return [child for group in GROUPS for child in _children(EXAMPLES / group)]


def test_examples_root_holds_only_groups() -> None:
    entries = {p.name for p in EXAMPLES.iterdir()}
    assert entries == {
        "README.md",
        *GROUPS,
    }, f"put new examples under examples/<group>/; unexpected: {sorted(entries - {'README.md', *GROUPS})}"


@pytest.mark.parametrize("group", GROUPS)
def test_group_has_readme(group: str) -> None:
    assert (EXAMPLES / group / "README.md").is_file()


@pytest.mark.parametrize("example", _examples(), ids=lambda p: f"{p.parent.name}/{p.name}")
def test_example_has_readme_and_is_indexed(example: Path) -> None:
    rel = example.relative_to(EXAMPLES)
    assert (example / "README.md").is_file(), f"examples/{rel} has no README.md"
    assert str(example) in _links(
        example.parent / "README.md"
    ), f"examples/{rel} is not linked from examples/{rel.parent}/README.md"
    assert str(example) in _links(
        EXAMPLES / "README.md"
    ), f"examples/{rel} is not linked from examples/README.md"


@pytest.mark.parametrize("container", CONTAINERS)
def test_container_lists_each_example(container: str) -> None:
    folder = EXAMPLES / container
    listed = _links(folder / "README.md")
    for child in _children(folder):
        assert (
            child / "README.md"
        ).is_file(), f"examples/{container}/{child.name} has no README.md"
        assert (
            str(child) in listed
        ), f"examples/{container}/{child.name} is not linked from examples/{container}/README.md"


_SITE = EXAMPLES.parent / "docusaurus"
_GITHUB_EXAMPLE = re.compile(
    r"\[`?([^\]`]*)`?\]\(https://github\.com/awslabs/cli-agent-orchestrator/"
    r"(?:tree|blob)/([^/]+)/(examples/[^)\s#]*)"
)


def _site_pages() -> list[Path]:
    return sorted(p for p in _SITE.rglob("*.md*") if "node_modules" not in p.parts)


def test_site_links_to_main_examples_resolve() -> None:
    """Blog and doc pages on the site link only to example paths that exist on main."""
    missing = [
        f"{page.relative_to(_SITE)}: {path}"
        for page in _site_pages()
        for _, ref, path in _GITHUB_EXAMPLE.findall(page.read_text(encoding="utf-8"))
        if ref == "main" and not (EXAMPLES.parent / path.rstrip("/")).exists()
    ]
    assert not missing, f"site links to examples that do not exist: {missing}"


def test_site_example_link_text_names_its_target() -> None:
    """A link whose text is an examples/ path points at that same path, pinned or not."""
    wrong = [
        f"{page.relative_to(_SITE)}: [{text}] -> {path}"
        for page in _site_pages()
        for text, _, path in _GITHUB_EXAMPLE.findall(page.read_text(encoding="utf-8"))
        if text.startswith("examples/") and text.rstrip("/") != path.rstrip("/")
    ]
    assert not wrong, f"link text and target disagree: {wrong}"


_REPO = EXAMPLES.parent
_EXAMPLE_REF = re.compile(r"(?<![A-Za-z0-9_./-])examples/([A-Za-z0-9_.*<>-]+)")
# Files that name examples/ paths on purpose that are not this repo's layout:
# history, pinned upstream content, synthetic paths in tests, and the herdr
# uninstaller that still recognises launchers written before the move.
_PINNED = re.compile(r"/(?:tree|blob)/(?!main/)[^/\s]+/examples/")
_REF_EXEMPT = (
    "CHANGELOG.md",
    "changelog.d/",
    "skills/vendor/",
    "test/agent_plugins/fixtures/",
    "test/test_dependency_security_",
    "test/test_pr_review_workflow.py",
    "test/test_cao_contributing_skill_accuracy.py",
    "test/examples/test_examples_index.py",
    "examples/ui/herdr-app-cao-window/uninstall.sh",
    "examples/ui/herdr-app-cao-window/install.test.mjs",
)


def _tracked_text_files() -> list[Path]:
    names = subprocess.run(
        ["git", "ls-files", "-z"], cwd=_REPO, capture_output=True, text=True, check=True
    ).stdout.split("\0")
    return [
        _REPO / n
        for n in names
        if n
        and not n.startswith(_REF_EXEMPT)
        and not n.endswith(("package-lock.json", ".png", ".gif", ".jpg", ".mp4", ".svg"))
    ]


def test_repo_refers_to_examples_by_group() -> None:
    """Every ``examples/<x>`` the repo names is a group, the index, or a file-relative path."""
    allowed = {*GROUPS, "README.md"}
    wrong = []
    for path in _tracked_text_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for m in _EXAMPLE_REF.finditer(text):
            first = m.group(1)
            if first in allowed or first[0] in "*<" or (path.parent / "examples" / first).exists():
                continue
            line_text = text[text.rfind("\n", 0, m.start()) + 1 : text.find("\n", m.end())]
            if _PINNED.search(line_text):
                continue  # a link pinned to an older commit keeps that commit's path
            line = text.count("\n", 0, m.start()) + 1
            wrong.append(f"{path.relative_to(_REPO)}:{line}: examples/{first}")
    assert not wrong, f"refer to examples by group (examples/<group>/...): {wrong}"
