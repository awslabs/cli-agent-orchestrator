"""An exact read opens the vault note whose key it was given (#1974)."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.services import memory_service, settings_service
from cli_agent_orchestrator.services.memory_service import MemoryNotFoundError, MemoryService
from cli_agent_orchestrator.services.vault import reader, reconcile
from cli_agent_orchestrator.services.vault.config import FolderMapping, VaultConfig, VaultSpec

LONG_NAME = "Why the brass valve must be turned before the iron one is opened"


@pytest.fixture
def open_vault(tmp_path, monkeypatch):
    """Index real vault notes and return the service that reads them."""

    def build(notes: dict[str, str]) -> MemoryService:
        folder = tmp_path / "vault" / "Notes"
        folder.mkdir(parents=True)
        for name, text in notes.items():
            (folder / f"{name}.md").write_text(text, encoding="utf-8")
        vault = VaultSpec(
            id="exact-key",
            root=str(tmp_path / "vault"),
            managed_folder="CAO",
            mappings=[
                FolderMapping(folder="Notes", scope="global"),
                FolderMapping(folder="CAO", scope="agent", scope_id="writer", writable=True),
            ],
        )
        engine = create_engine(f"sqlite:///{tmp_path / 'state.db'}")
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)
        monkeypatch.setattr(reconcile, "SessionLocal", session)
        monkeypatch.setattr(reader, "SessionLocal", session)
        monkeypatch.setattr(memory_service, "_is_memory_enabled", lambda: True)
        config = VaultConfig(enabled=True, vaults=[vault])
        monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
        reconcile.reconcile(vault, apply=True, run_id="exact-key")
        return MemoryService(base_dir=tmp_path / "native", db_engine=engine)

    return build


@pytest.mark.asyncio
async def test_a_double_hyphen_key_does_not_stop_the_reconcile(open_vault):
    service = open_vault({LONG_NAME: "Brass valve first.", "Other": "Iron valve second."})

    recalled = await service.recall(query="valve", scope="global")

    assert {note.content for note in recalled} == {"Brass valve first.", "Iron valve second."}


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["global", None])
async def test_a_recalled_key_with_a_double_hyphen_opens_its_note(open_vault, scope):
    service = open_vault({LONG_NAME: "Brass valve first."})
    (recalled,) = await service.recall(query="brass valve", scope="global")
    assert "--" in recalled.key  # the name is cut right after a hyphen

    note = await service.get_memory(recalled.key, scope=scope)

    assert (note["key"], note["content"]) == (recalled.key, "Brass valve first.")


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["global", None])
async def test_two_keys_that_differ_only_in_hyphens_open_their_own_note(open_vault, scope):
    service = open_vault(
        {
            "Double": "---\ncao: {key: my--key}\n---\nDouble hyphen.",
            "Single": "---\ncao: {key: my-key}\n---\nSingle hyphen.",
        }
    )

    assert "Double hyphen." in (await service.get_memory("my--key", scope=scope))["content"]
    assert "Single hyphen." in (await service.get_memory("my-key", scope=scope))["content"]


@pytest.mark.asyncio
async def test_a_loosely_typed_key_still_opens_the_note(open_vault):
    """Pins existing behavior."""
    service = open_vault({"Single": "---\ncao: {key: my-key}\n---\nSingle hyphen."})

    for typed in ("My-Key", "my--key"):
        assert (await service.get_memory(typed, scope="global"))["key"] == "my-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["../Notes/Single", "../../native/x", "/etc/passwd"])
async def test_a_key_shaped_like_a_path_opens_nothing(open_vault, key):
    """Pins existing behavior."""
    service = open_vault({"Single": "---\ncao: {key: my-key}\n---\nSingle hyphen."})

    with pytest.raises(MemoryNotFoundError):
        await service.get_memory(key, scope="global")
