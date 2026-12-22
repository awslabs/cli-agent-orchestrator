"""Guard the Backend Support section of docs/antigravity-cli.md."""

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_antigravity_page_does_not_call_herdr_unsupported() -> None:
    assert "not yet supported" not in (REPO / "docs" / "antigravity-cli.md").read_text()
