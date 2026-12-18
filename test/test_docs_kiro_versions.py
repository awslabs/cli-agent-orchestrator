"""Guard the Supported kiro-cli versions table in docs/kiro-cli.md."""

from __future__ import annotations

import re
from pathlib import Path

from cli_agent_orchestrator.providers.kiro_v3_schema import SUPPORTED_KIRO_CLI_VERSIONS

REPO = Path(__file__).resolve().parents[1]


def _parse_supported_kiro_cli_table(markdown: str) -> dict[str, str]:
    section_match = re.search(
        r"^### Supported kiro-cli versions\s*\n(?P<body>.*?)(?=^#{1,6}\s|\Z)",
        markdown,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert section_match is not None, "Missing '### Supported kiro-cli versions' section"

    table_lines = [
        line.strip()
        for line in section_match.group("body").splitlines()
        if line.strip().startswith("|")
    ]
    # First two rows are header + separator.
    assert len(table_lines) > 2, "Supported kiro-cli versions table has no data rows"

    rows: dict[str, str] = {}
    for line in table_lines[2:]:
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        assert len(cells) >= 3, f"Expected 3 columns in table row: {line!r}"
        version = cells[0].strip("`")
        status = cells[2]
        assert version not in rows, f"Duplicate version row in docs/kiro-cli.md: {version}"
        rows[version] = status
    return rows


def test_docs_kiro_cli_versions_table_matches_supported_versions() -> None:
    doc = (REPO / "docs" / "kiro-cli.md").read_text(encoding="utf-8")
    rows = _parse_supported_kiro_cli_table(doc)

    assert set(rows) == set(SUPPORTED_KIRO_CLI_VERSIONS.keys())
    for version, entry in SUPPORTED_KIRO_CLI_VERSIONS.items():
        has_pending_text = "pending operator verification" in rows[version].lower()
        assert has_pending_text is entry.pending_operator_verification, (
            f"Version {version} docs status {rows[version]!r} disagrees with "
            f"pending_operator_verification={entry.pending_operator_verification}"
        )
