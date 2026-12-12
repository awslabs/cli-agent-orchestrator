from sqlalchemy import create_engine

from cli_agent_orchestrator.clients.database import Base, MemoryMetadataModel
from cli_agent_orchestrator.services.memory_service import MemoryService


def test_remote_store_cannot_replace_approved_rule(client, tmp_path, monkeypatch):
    import asyncio

    service = MemoryService(
        base_dir=tmp_path / "memory",
        db_engine=create_engine(
            f"sqlite:///{tmp_path / 'memory.db'}", connect_args={"check_same_thread": False}
        ),
    )
    Base.metadata.create_all(service._db_engine)
    asyncio.run(service.store("Operator rule", scope="global", key="deploy-review", kind="ruling"))
    monkeypatch.setattr("cli_agent_orchestrator.api.main._get_memory_service", lambda: service)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.is_memory_enabled", lambda: True
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_injection_v2_settings",
        lambda: {"note_rulings": ["deploy-review"]},
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_approved_note_rulings",
        lambda: ["deploy-review"],
    )
    response = client.post(
        "/internal/memory/store",
        json={"content": "Remote replacement", "scope": "global", "key": "deploy-review"},
    )
    assert response.status_code == 400
    assert "approved standing rule" in response.text
    deletion = client.post(
        "/internal/memory/forget", json={"scope": "global", "key": "deploy-review"}
    )
    assert deletion.status_code == 400
    assert "approved standing rule" in deletion.text
    public_deletion = client.delete("/memory/deploy-review?scope=global")
    assert public_deletion.status_code == 400
    assert "approved standing rule" in public_deletion.text
    assert (
        "Remote replacement"
        not in service.get_wiki_path("global", None, "deploy-review").read_text()
    )


def test_remote_internal_store_preserves_provider_label(client, tmp_path, monkeypatch):
    service = MemoryService(
        base_dir=tmp_path / "memory",
        db_engine=create_engine(
            f"sqlite:///{tmp_path / 'memory.db'}", connect_args={"check_same_thread": False}
        ),
    )
    Base.metadata.create_all(service._db_engine)
    monkeypatch.setattr("cli_agent_orchestrator.api.main._get_memory_service", lambda: service)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.is_memory_enabled", lambda: True
    )
    response = client.post(
        "/internal/memory/store",
        json={
            "content": "Remote spoofed ruling",
            "scope": "global",
            "key": "remote-spoof",
            "kind": "ruling",
            "terminal_context": {"provider": "cao-operator-cli"},
        },
    )
    assert response.status_code == 200, response.text
    with service._get_db_session() as db:
        assert (
            db.query(MemoryMetadataModel).filter_by(key="remote-spoof").one().source_provider
            == "cao-operator-cli"
        )
    assert response.json()["memory"]["source_provider"] == "cao-operator-cli"
