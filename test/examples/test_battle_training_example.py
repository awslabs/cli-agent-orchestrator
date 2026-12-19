"""Protocol-level unit tests for the battle-training-arena example.

These run in CI without network access or credentials:
``fetch_briefing_from_session`` only needs an object with ``list_tools`` and
``call_tool``, so a scriptable double stands in for a live MCP session.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent

EXAMPLE_DIR = (
    Path(__file__).resolve().parents[2]
    / "examples"
    / "integrations"
    / "battle-training-arena"
)
RUN_PY = EXAMPLE_DIR / "run.py"


def _load_run_module() -> Any:
    """Import examples/integrations/battle-training-arena/run.py by path."""
    spec = importlib.util.spec_from_file_location("battle_training_example_run", RUN_PY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


run = _load_run_module()


def _text_result(
    text: str, *, is_error: bool = False, structured: dict[str, Any] | None = None
) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        isError=is_error,
        structuredContent=structured,
    )


class FakeBattleTrainingSession:
    """Minimal scriptable stand-in for an initialized MCP ClientSession."""

    def __init__(
        self,
        *,
        ladders_result: CallToolResult,
        leaderboard_result: CallToolResult,
        tool_names: tuple[str, ...] = ("list_ladders", "get_ladder", "get_rules"),
    ) -> None:
        self._ladders_result = ladders_result
        self._leaderboard_result = leaderboard_result
        self._tool_names = tool_names
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> Any:
        return SimpleNamespace(
            tools=[SimpleNamespace(name=name) for name in self._tool_names]
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        self.calls.append((name, arguments))
        if name == "list_ladders":
            return self._ladders_result
        if name == "get_ladder":
            return self._leaderboard_result
        raise AssertionError(f"Unexpected tool call: {name}")


class TestParseToolResult:
    def test_parses_json_text(self) -> None:
        result = _text_result('{"ladders": [{"slug": "armor-s3"}]}')
        assert run.parse_tool_result(result) == {"ladders": [{"slug": "armor-s3"}]}

    def test_prefers_structured_content_when_ok(self) -> None:
        result = _text_result("ignored", structured={"entries": [{"name": "alpha"}]})
        assert run.parse_tool_result(result) == {"entries": [{"name": "alpha"}]}

    def test_raises_on_is_error_even_with_structured_content(self) -> None:
        result = _text_result(
            "rate limited", is_error=True, structured={"code": 429}
        )
        with pytest.raises(RuntimeError, match="rate limited"):
            run.parse_tool_result(result)

    def test_raises_on_is_error_with_structured_only(self) -> None:
        result = _text_result("", is_error=True, structured={"error": "forbidden"})
        with pytest.raises(RuntimeError, match="forbidden"):
            run.parse_tool_result(result)

    def test_returns_raw_text_for_non_json(self) -> None:
        result = _text_result("plain text status")
        assert run.parse_tool_result(result) == "plain text status"


class TestFetchBriefing:
    def test_fetches_and_slices_briefing(self) -> None:
        session = FakeBattleTrainingSession(
            ladders_result=_text_result(
                '{"ladders": [{"slug": "armor-s3", "status": "live", "name": "Armor S3"}]}'
            ),
            leaderboard_result=_text_result(
                '{"entries": ['
                '{"bot": "alpha", "rating": 1450},'
                '{"bot": "beta", "rating": 1410},'
                '{"bot": "gamma", "rating": 1390}'
                "]}"
            ),
        )
        briefing = asyncio.run(
            run.fetch_briefing_from_session(session, "https://example.test/mcp", limit=2)
        )
        assert briefing["endpoint"] == "https://example.test/mcp"
        assert briefing["tool_count"] == 3
        assert len(briefing["ladders"]) == 1
        assert [b["bot"] for b in briefing["top_bots"]] == ["alpha", "beta"]
        assert session.calls == [
            ("list_ladders", {}),
            ("get_ladder", {"limit": 2}),
        ]
        rendered = run.format_briefing_text(briefing)
        assert "armor-s3 [live] Armor S3" in rendered
        assert "1. alpha (rating=1450)" in rendered

    def test_rejects_non_json_or_non_dict_entries(self) -> None:
        session = FakeBattleTrainingSession(
            ladders_result=_text_result("unexpected plain text"),
            leaderboard_result=_text_result('{"entries": []}'),
        )
        with pytest.raises(RuntimeError, match="Expected a list of objects for ladders"):
            asyncio.run(
                run.fetch_briefing_from_session(session, "https://example.test/mcp", limit=2)
            )

        bad_entries_session = FakeBattleTrainingSession(
            ladders_result=_text_result('{"ladders": []}'),
            leaderboard_result=_text_result('{"entries": ["not-a-dict"]}'),
        )
        with pytest.raises(RuntimeError, match="Expected a list of objects for top_bots"):
            asyncio.run(
                run.fetch_briefing_from_session(
                    bad_entries_session, "https://example.test/mcp", limit=2
                )
            )

    def test_rejects_dict_missing_expected_keys(self) -> None:
        missing_ladders = FakeBattleTrainingSession(
            ladders_result=_text_result('{"error": "maintenance"}'),
            leaderboard_result=_text_result('{"entries": []}'),
        )
        with pytest.raises(RuntimeError, match="missing expected 'ladders' key"):
            asyncio.run(
                run.fetch_briefing_from_session(
                    missing_ladders, "https://example.test/mcp", limit=2
                )
            )

        missing_entries = FakeBattleTrainingSession(
            ladders_result=_text_result('{"ladders": []}'),
            leaderboard_result=_text_result('{"status": "unavailable"}'),
        )
        with pytest.raises(RuntimeError, match="missing expected 'entries' key"):
            asyncio.run(
                run.fetch_briefing_from_session(
                    missing_entries, "https://example.test/mcp", limit=2
                )
            )

    def test_rejects_non_positive_limit(self) -> None:
        session = FakeBattleTrainingSession(
            ladders_result=_text_result('{"ladders": []}'),
            leaderboard_result=_text_result('{"entries": []}'),
        )
        with pytest.raises(ValueError, match="limit must be >= 1"):
            asyncio.run(
                run.fetch_briefing_from_session(session, "https://example.test/mcp", limit=0)
            )
        with pytest.raises(SystemExit):
            run.main(["--limit", "-1"])
