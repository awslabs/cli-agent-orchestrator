import asyncio
import json
from unittest.mock import patch

from click.testing import CliRunner
from sqlalchemy import create_engine

from cli_agent_orchestrator.cli.commands.memory import import_cmd, list_memories
from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.services.memory_archive import get_backend
from cli_agent_orchestrator.services.memory_service import MemoryService


def test_cli_positional_path_reports_actions_and_dry_run(tmp_path):
    source = tmp_path / "provider"
    source.mkdir()
    (source / "MEMORY.md").write_text("Index", encoding="utf-8")
    (source / "use-pytest.md").write_text("---\ntype: feedback\n---\nUse pytest.")
    engine = create_engine(f"sqlite:///{tmp_path / 'cli.db'}")
    Base.metadata.create_all(engine)
    service = MemoryService(base_dir=tmp_path / "store", db_engine=engine)

    with patch(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service", return_value=service
    ):
        dry = CliRunner().invoke(
            import_cmd,
            [str(source), "--format", "claude_code_auto_memory", "--scope", "global", "--dry-run"],
        )
        assert dry.exit_code == 0, dry.output
        assert "use-pytest.md: would_import" in dry.output
        assert "MEMORY.md: skip_index" in dry.output
        assert not service.get_wiki_path("global", None, "use-pytest").exists()
        real = CliRunner().invoke(
            import_cmd, [str(source), "--format", "claude_code_auto_memory", "--scope", "global"]
        )
    assert real.exit_code == 0, real.output
    assert "use-pytest.md: imported" in real.output
    assert "parsed: 1" in real.output
    assert "MEMORY.md: skip_index (origin=" not in real.output


def test_cli_rejects_replace_without_touching_native_note(tmp_path):
    source = tmp_path / "provider"
    source.mkdir()
    (source / "existing.md").write_text("No write", encoding="utf-8")
    engine = create_engine(f"sqlite:///{tmp_path / 'cli.db'}")
    Base.metadata.create_all(engine)
    service = MemoryService(base_dir=tmp_path / "store", db_engine=engine)
    asyncio.run(service.store("Existing native guidance", scope="global", key="existing"))
    original = service.get_wiki_path("global", None, "existing").read_bytes()
    with patch(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service", return_value=service
    ):
        result = CliRunner().invoke(
            import_cmd,
            [
                str(source),
                "--format",
                "claude_code_auto_memory",
                "--scope",
                "global",
                "--conflict",
                "replace",
            ],
        )
    assert result.exit_code != 0
    assert "conflict policy must be skip" in result.output
    assert service.get_wiki_path("global", None, "existing").read_bytes() == original


def test_cli_explain_marks_unused_import_ineligible_until_recalled(tmp_path):
    source = tmp_path / "provider"
    source.mkdir()
    (source / "import-tip.md").write_text(
        "---\nname: import-tip\ntype: feedback\n---\nSynthetic explain guidance\n",
        encoding="utf-8",
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'cli.db'}")
    Base.metadata.create_all(engine)
    service = MemoryService(base_dir=tmp_path / "store", db_engine=engine)
    assert (
        get_backend("claude_code_auto_memory")(service)
        .import_bundle(source, "global", "skip", False)
        .imported
        == 1
    )

    with (
        patch(
            "cli_agent_orchestrator.cli.commands.memory._get_memory_service", return_value=service
        ),
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_explain_enabled",
            return_value=True,
        ),
    ):

        def explain():
            result = CliRunner().invoke(
                list_memories,
                [
                    "--query",
                    "Synthetic explain guidance",
                    "--explain",
                    "--scope",
                    "global",
                    "--format",
                    "json",
                ],
            )
            assert result.exit_code == 0, result.output
            return next(
                row for row in json.loads(result.output)["candidates"] if row["key"] == "import-tip"
            )

        unused = explain()
        assert unused["injection"] == "excluded"
        assert unused["exclusion_reasons"] == ["unused-import"]
        asyncio.run(service.recall(query="Synthetic explain guidance", scope="global"))
        recalled = explain()
        assert recalled["injection"] == "eligible"
        assert recalled["exclusion_reasons"] == []
