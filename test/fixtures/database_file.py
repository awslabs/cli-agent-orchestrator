"""Point CAO's database at one test file, for the raw connections and the ORM alike."""

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator import constants


def use_legacy_schema(monkeypatch):
    """Keep tests of the original baseline on schema version 1."""
    from cli_agent_orchestrator.clients import schema_migrations

    monkeypatch.setattr(schema_migrations, "MIGRATIONS", schema_migrations.MIGRATIONS[:1])
    monkeypatch.setattr(schema_migrations, "HEAD", 1)


@pytest.fixture
def legacy_schema(monkeypatch):
    use_legacy_schema(monkeypatch)


def use_database_file(monkeypatch: pytest.MonkeyPatch, path: Path):
    """Route ``constants.DATABASE_FILE`` and ``database.engine``/``SessionLocal`` to ``path``.

    ``init_db`` runs the legacy chain, which fails loudly (#775): ``create_all`` uses the
    module engine while the column migrators open ``DATABASE_FILE``, so both must name
    the same file. Returns the engine; monkeypatch undoes the routing, and the engine is
    disposed with it.
    """
    from cli_agent_orchestrator.clients import database

    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(
        database, "SessionLocal", sessionmaker(autocommit=False, autoflush=False, bind=engine)
    )
    return engine
