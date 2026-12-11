"""Keep the blog lifecycle figure consistent with worker teardown behavior."""

from pathlib import Path
from xml.etree import ElementTree

FIGURE = (
    Path(__file__).resolve().parents[1]
    / "docusaurus/blog/2026-12-09-why-are-you-still-designing-agents/ephemeral-lifecycle.svg"
)
SVG = "{http://www.w3.org/2000/svg}"


def test_ephemeral_lifecycle_distinguishes_worker_teardown() -> None:
    root = ElementTree.parse(FIGURE).getroot()
    description = root.find(f"{SVG}desc")
    assert description is not None
    assert "handoff" in description.text and "success" in description.text
    assert "assign" in description.text and "deletes its terminal" in description.text

    labels = [label.text for label in root.findall(f"{SVG}text")]
    assert "handoff: gone on success" in labels
    assert "assign: delete terminal" in labels
    assert "its last turn is its answer" not in labels
    assert "Claude: last turn = answer" in labels
