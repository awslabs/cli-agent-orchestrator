"""Contract checks for memory injection documentation."""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MEMORY_DOC = REPO_ROOT / "docs" / "memory.md"
CONFIGURATION_DOC = REPO_ROOT / "docs" / "configuration.md"
CHANGELOG = REPO_ROOT / "CHANGELOG.md"
API_DOC = REPO_ROOT / "docs" / "api.md"


def test_feature_map_memory_area_links_guide_and_mentions_worker_briefing():
    feature_map = (REPO_ROOT / "docs" / "feature-map" / "README.md").read_text()
    row = next(line for line in feature_map.splitlines() if line.startswith("| 10 |"))
    assert row.rstrip() == (
        "| 10 | memory-and-graph | `cao memory`, the vault, worker briefing | "
        "[memory-and-graph.md](memory-and-graph.md) |"
    )


def test_briefing_guide_explains_pack_limits_without_follow_up():
    section = (
        MEMORY_DOC.read_text().split("## Briefing a worker", 1)[1].split("## How It Works", 1)[0]
    )
    for term in ("`keys`", "`query`", "`access`", "slash", "256", "200", "ten"):
        assert term in section
    assert "follow-up" not in section
    assert "newest" in section and "older" in section
    assert "keys or tags" in section
    assert "[v2 Selection limits](#selection-limits)" in section


def test_briefing_api_fields_and_error_contract_are_documented():
    fields = (
        API_DOC.read_text(encoding="utf-8")
        .split("#### Worker memory briefing fields", 1)[1]
        .split("#### Delegation body fields", 1)[0]
    )
    for term in (
        "memory_pack",
        "memory_briefing",
        "memory.keys must be a list of at most 10 nonempty keys",
        "memory.query must be at most 200 characters",
        "memory_pack is only supported on local assign and handoff",
        "`422`; invalid objects return `400`",
    ):
        assert term in fields


def test_briefing_api_documents_only_reachable_errors_and_single_backslash():
    fields = (
        API_DOC.read_text()
        .split("#### Worker memory briefing fields", 1)[1]
        .split("#### Delegation body fields", 1)[0]
    )
    assert "memory_pack cannot be combined with reuse_terminal_id" in fields
    assert "worker memory briefing is unavailable for remote placement" not in fields
    assert "`\\`" in fields
    assert "`\\\\`" not in fields


def test_feature_map_marks_unrun_briefing_drive_as_illustrative_and_cites_traps():
    entry = (REPO_ROOT / "docs" / "feature-map" / "memory-and-graph.md").read_text()
    assert "Illustrative MCP call (not executed" in entry
    for line in ("memory_briefing.py:104", "memory_briefing.py:123", "memory_briefing.py:182"):
        assert line in entry


def test_context_injection_discloses_process_local_restart_limit():
    context_injection = MEMORY_DOC.read_text(encoding="utf-8").split(
        "## Context Injection", maxsplit=1
    )[1]

    normalized = context_injection.lower().replace("`", "")
    assert "exactly-once tracking is in-process" in normalized
    assert "cao-server restarts" in normalized


def _changelog_entries() -> list[str]:
    """Every changelog entry on one line, whether a release has collected its fragment or not."""
    fragments = sorted((REPO_ROOT / "changelog.d").glob("*.md"))
    paths = [CHANGELOG, *(path for path in fragments if path.name != "README.md")]
    text = "\n".join(path.read_text(encoding="utf-8") for path in paths)
    return [" ".join(entry.split()) for entry in re.split(r"(?m)^(?=- |#)", text)]


def test_start_prompt_provider_and_kill_switch_docs_match_runtime():
    from cli_agent_orchestrator.services.terminal_service import (
        RUNTIME_SKILL_PROMPT_PROVIDERS,
    )

    expected_provider_names = {
        "claude_code": "Claude Code",
        "codex": "Codex",
        "kimi_cli": "Kimi CLI",
        "antigravity_cli": "Antigravity CLI",
        "omp": "OMP",
        "grok_cli": "Grok CLI",
        "mcode": "MiniMax Code",
        "qwen_cli": "Qwen Code",
        "vibe": "Mistral Vibe",
    }
    assert set(expected_provider_names) == RUNTIME_SKILL_PROMPT_PROVIDERS

    memory_text = MEMORY_DOC.read_text(encoding="utf-8")
    start_prompt_entries = [
        entry
        for entry in _changelog_entries()
        if "memory" in entry and "start prompt" in entry.replace("-", " ")
    ]
    for display_name in expected_provider_names.values():
        assert display_name in memory_text
        assert any(
            display_name in entry for entry in start_prompt_entries
        ), f"no changelog entry says that {display_name} gets memory in its start prompt"

    configuration_text = CONFIGURATION_DOC.read_text(encoding="utf-8")
    assert "first-message or provider start-prompt route" in configuration_text

    normalized_memory = " ".join(memory_text.split())
    kill_switch = normalized_memory.split(
        "The operator's local `memory.enabled` / `CAO_MEMORY_ENABLED` switch", maxsplit=1
    )[1]
    assert "first-message and provider start-prompt context injection" in kill_switch

    context_injection = normalized_memory.split("## Context Injection", maxsplit=1)[1]
    assert "workflow steps stay on the frozen first-message route" in context_injection
