"""Regression tests for wiki_lint event-loop responsiveness."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine

from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.services import settings_service, wiki_lint


@pytest.fixture
def db_engine(tmp_path: Path) -> Any:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'lint-offload.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return engine


@pytest.mark.asyncio
async def test_stale_claim_detector_does_not_block_event_loop(
    tmp_path: Path, db_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def _held_detector(rows: list, repo_root_resolved: str) -> list:
        started.set()
        release.wait(30)
        finished.set()
        return []

    async def _no_audit(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(wiki_lint, "_detect_stale_claims", _held_detector)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.audit_log.write_audit",
        _no_audit,
    )

    async def _wait_for_detector() -> None:
        while not started.is_set():
            await asyncio.sleep(0.01)

    lint_task = asyncio.create_task(
        wiki_lint.run_lint(
            "test-project",
            repo_root=str(tmp_path),
            base_dir=tmp_path / "memory",
            db_engine=db_engine,
        )
    )
    try:
        await asyncio.wait_for(_wait_for_detector(), timeout=30)
        await asyncio.sleep(0)
        ran_during_detector = not finished.is_set()
    finally:
        release.set()
    await lint_task
    assert ran_during_detector
