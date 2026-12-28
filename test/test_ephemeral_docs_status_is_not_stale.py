"""Guard the operator-facing status for the experimental ephemeral-agent feature."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_ephemeral_docs_describe_shipped_status_and_remaining_limits() -> None:
    guide = (REPO / "docs" / "ephemeral-agents.md").read_text(encoding="utf-8")
    status = guide.split("## Operator settings", maxsplit=1)[0].lower()

    assert "keep `ephemeral.enabled` false outside testing" not in status
    assert not re.search(r"unfinished.{0,100}(?:#1079|#1622)", status)
    assert "ephemeral.enabled` defaults to false" in status
    assert "[honesty statement](#honesty-statement)" in status
    assert "advisory" in status

    design = (REPO / "docs" / "issues" / "801-ephemeral-agents" / "design.md").read_text(
        encoding="utf-8"
    )
    assert not re.search(r"workflow_tool_ceiling and runtime refusal remain\s+planned", design)
    assert not re.search(r"\*\*E3: Hardening[^\n]*planned", design)
    assert "**Planned E3 sweep" not in design
    assert "**Coverage:** Planned E3" not in design
    assert "no orphan sweep ships" not in design
    assert (
        "No startup/periodic orphan sweep or GC-row/audit-retention pruning ships yet" not in design
    )

    setup = (REPO / "docs" / "ephemeral-agents-agent-setup.md").read_text(encoding="utf-8")
    assert re.search(r"get their explicit OK\s+before step 4", setup)

    settings = (
        REPO / "src" / "cli_agent_orchestrator" / "services" / "settings_service.py"
    ).read_text(encoding="utf-8")
    assert re.search(r'EPHEMERAL_DEFAULTS\s*=\s*\{[^}]*"enabled":\s*False', settings)
