import asyncio
from unittest.mock import patch

from click.testing import CliRunner
from sqlalchemy import create_engine

from cli_agent_orchestrator.cli.commands.memory import import_cmd
from cli_agent_orchestrator.clients.database import Base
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
