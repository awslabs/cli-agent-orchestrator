"""Regression tests for the native forget/store topic-lock race.

The paused cases use real OS processes. ``spawn`` keeps each process's
SQLite connections and locks independent of the test process.
"""

from __future__ import annotations

import asyncio
import fcntl
import multiprocessing as mp
import shutil
import threading
from pathlib import Path
from typing import IO, Any

import pytest
from sqlalchemy import create_engine

from cli_agent_orchestrator.clients.database import Base, MemoryMetadataModel
from cli_agent_orchestrator.services import memory_service as memory_service_module
from cli_agent_orchestrator.services.memory_service import MemoryService

pytestmark = pytest.mark.usefixtures("isolated_memory_db")

KEY = "race-note"


def _engine(db_path: Path) -> Any:
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return engine


def _service(base_dir: Path, db_path: Path) -> MemoryService:
    return MemoryService(base_dir=base_dir, db_engine=_engine(db_path))


def _state(svc: MemoryService, key: str = KEY) -> dict[str, bool]:
    wiki = svc.get_wiki_path("global", None, key)
    index = svc.get_index_path("global", None)
    entry = f"[{key}](global/{key}.md)"
    with svc._get_db_session() as db:
        rows = (
            db.query(MemoryMetadataModel)
            .filter_by(key=key, scope="global", source_kind="native")
            .count()
        )
    text = wiki.read_text(encoding="utf-8") if wiki.exists() else ""
    return {
        "file": wiki.exists(),
        "index": index.exists() and entry in index.read_text(encoding="utf-8"),
        "db": rows > 0,
        "old_text": "baseline" in text,
        "new_text": "new content" in text,
    }


def _assert_valid_end_state(observed: dict[str, bool]) -> None:
    """Both operations may succeed; the note is gone or only has new text."""
    if observed["file"]:
        assert observed["index"] and observed["db"]
        assert observed["new_text"] and not observed["old_text"]
    else:
        assert not observed["index"] and not observed["db"]


def _store_baseline(
    svc: MemoryService,
    key: str = KEY,
    *,
    scope: str = "global",
    terminal_context: dict[str, Any] | None = None,
) -> None:
    asyncio.run(
        svc.store(
            content="baseline",
            scope=scope,
            memory_type="user" if scope == "global" else "project",
            key=key,
            tags="baseline",
            terminal_context=terminal_context,
        )
    )


def _store_worker(
    base_dir: str, db_path: str, key: str, paused: Any, resume: Any, out: Any
) -> None:
    svc = _service(Path(base_dir), Path(db_path))
    real_update_index = svc._update_index

    def pausing_update_index(*args: Any, **kwargs: Any) -> Any:
        paused.set()
        if not resume.wait(30):
            raise RuntimeError("store resume timed out")
        return real_update_index(*args, **kwargs)

    svc._update_index = pausing_update_index  # type: ignore[method-assign]
    try:
        memory = asyncio.run(
            svc.store(
                content="new content",
                scope="global",
                memory_type="user",
                key=key,
                tags="new",
            )
        )
        out.put(("ok", memory.action))
    except BaseException as exc:  # noqa: BLE001 - reported to the parent
        out.put(("error", type(exc).__name__, str(exc)))


def _store_read_worker(
    base_dir: str, db_path: str, key: str, paused: Any, resume: Any, out: Any
) -> None:
    """Pause after is_update=True and before the topic read."""
    svc = _service(Path(base_dir), Path(db_path))
    wiki = svc.get_wiki_path("global", None, key)
    real_open = Path.open
    fired = False

    def pausing_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> IO[Any]:
        nonlocal fired
        if mode.startswith("r") and self == wiki and not fired:
            fired = True
            paused.set()
            if not resume.wait(30):
                raise RuntimeError("store resume timed out")
        return real_open(self, mode, *args, **kwargs)

    Path.open = pausing_open  # type: ignore[method-assign,assignment]
    try:
        memory = asyncio.run(
            svc.store(
                content="new content",
                scope="global",
                memory_type="user",
                key=key,
                tags="new",
            )
        )
        out.put(("ok", memory.action))
    except BaseException as exc:  # noqa: BLE001 - reported to the parent
        out.put(("error", type(exc).__name__, str(exc)))


def _forget_pause_before_index(
    base_dir: str, db_path: str, key: str, paused: Any, resume: Any, out: Any
) -> None:
    """Pause a forget after it unlinks the file, before index/DB cleanup."""
    svc = _service(Path(base_dir), Path(db_path))
    real_update_index = svc._update_index

    def pausing_update_index(*args: Any, **kwargs: Any) -> Any:
        if args and args[-1] == "remove":
            paused.set()
            if not resume.wait(30):
                raise RuntimeError("forget resume timed out")
        return real_update_index(*args, **kwargs)

    svc._update_index = pausing_update_index  # type: ignore[method-assign]
    try:
        result = asyncio.run(svc.forget(key, "global"))
        out.put(("ok", result.action))
    except BaseException as exc:  # noqa: BLE001 - reported to the parent
        out.put(("error", type(exc).__name__, str(exc)))


def _plain_store_worker(base_dir: str, db_path: str, key: str, out: Any) -> None:
    svc = _service(Path(base_dir), Path(db_path))
    try:
        memory = asyncio.run(
            svc.store(
                content="new content",
                scope="global",
                memory_type="user",
                key=key,
                tags="new",
            )
        )
        out.put(("ok", memory.action))
    except BaseException as exc:  # noqa: BLE001 - reported to the parent
        out.put(("error", type(exc).__name__, str(exc)))


def _forget_worker(base_dir: str, db_path: str, key: str, out: Any, started: Any = None) -> None:
    svc = _service(Path(base_dir), Path(db_path))
    try:
        if started is not None:
            started.set()
        memory_service_module.MEMORY_FORGET_LOCK_TIMEOUT_SECONDS = 10.0
        result = asyncio.run(svc.forget(key, "global"))
        out.put(("ok", result.action))
    except BaseException as exc:  # noqa: BLE001 - reported to the parent
        out.put(("error", type(exc).__name__, str(exc)))


def _lock_holder(lock_path: str, ready: Any, release: Any) -> None:
    fd = open(lock_path, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready.set()
        if not release.wait(30):
            raise RuntimeError("lock holder release timed out")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()


def _start_paused_store(
    mode: str, tmp_path: Path, db_path: Path, key: str, mp_ctx: Any
) -> tuple[Any, Any, Any, Any]:
    paused, resume = mp_ctx.Event(), mp_ctx.Event()
    out = mp_ctx.Queue()
    target = _store_worker if mode == "index" else _store_read_worker
    proc = mp_ctx.Process(
        target=target,
        args=(str(tmp_path), str(db_path), key, paused, resume, out),
    )
    proc.start()
    assert paused.wait(20), "store did not reach its pause point"
    return proc, paused, resume, out


@pytest.mark.parametrize("mode", ["index", "read"])
def test_forget_waits_for_in_progress_store(tmp_path: Path, mode: str) -> None:
    """The two paused interleavings from the bug report stay consistent."""
    db_path = tmp_path / "memory.db"
    svc = _service(tmp_path, db_path)
    _store_baseline(svc)

    mp_ctx = mp.get_context("spawn")
    store, _paused, resume, store_out = _start_paused_store(mode, tmp_path, db_path, KEY, mp_ctx)
    forget_out = mp_ctx.Queue()
    forget_started = mp_ctx.Event()
    forget = mp_ctx.Process(
        target=_forget_worker,
        args=(str(tmp_path), str(db_path), KEY, forget_out, forget_started),
    )
    forget.start()
    assert forget_started.wait(20)

    # An unfixed forget finishes here and deletes the note. A fixed forget is
    # blocked on the topic lock and must leave every artifact in place.
    try:
        early = forget_out.get(timeout=1.0)
    except Exception:
        early = None
    assert early is None, f"forget completed while the store held the note lock: {early}"
    assert forget.is_alive()
    mid = _state(svc)
    assert mid["file"] and mid["index"] and mid["db"]

    resume.set()
    store.join(30)
    forget.join(30)
    assert store.exitcode == 0
    assert forget.exitcode == 0
    assert store_out.get(timeout=5)[0] == "ok"
    assert forget_out.get(timeout=5) == ("ok", "deleted")

    # Forget ran after the save and removed all three artifacts.
    _assert_valid_end_state(_state(svc))
    assert _state(svc) == {
        "file": False,
        "index": False,
        "db": False,
        "old_text": False,
        "new_text": False,
    }


def test_save_waits_for_forget_between_steps(tmp_path: Path) -> None:
    """A save that arrives after unlink but before index/DB cleanup waits."""
    db_path = tmp_path / "memory.db"
    svc = _service(tmp_path, db_path)
    _store_baseline(svc)

    mp_ctx = mp.get_context("spawn")
    paused, resume = mp_ctx.Event(), mp_ctx.Event()
    forget_out = mp_ctx.Queue()
    forget = mp_ctx.Process(
        target=_forget_pause_before_index,
        args=(str(tmp_path), str(db_path), KEY, paused, resume, forget_out),
    )
    forget.start()
    assert paused.wait(20), "forget did not reach its pause point"

    save_out = mp_ctx.Queue()
    save = mp_ctx.Process(
        target=_plain_store_worker,
        args=(str(tmp_path), str(db_path), KEY, save_out),
    )
    save.start()
    try:
        early = save_out.get(timeout=1.0)
    except Exception:
        early = None
    assert early is None, f"save ran while forget held the note lock: {early}"
    assert save.is_alive()

    resume.set()
    forget.join(30)
    save.join(30)
    assert forget.exitcode == 0
    assert save.exitcode == 0
    assert forget_out.get(timeout=5) == ("ok", "deleted")
    assert save_out.get(timeout=5)[0] == "ok"
    _assert_valid_end_state(_state(svc))


def test_error_halfway_frees_the_lock(tmp_path: Path) -> None:
    """An index failure after unlink must not leave the note lock held."""
    svc = _service(tmp_path, tmp_path / "memory.db")
    _store_baseline(svc)
    real_update_index = svc._update_index

    def fail_index(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("induced index failure")

    svc._update_index = fail_index  # type: ignore[method-assign]
    with pytest.raises(OSError, match="induced index failure"):
        asyncio.run(svc.forget(KEY, "global"))
    svc._update_index = real_update_index  # type: ignore[method-assign]

    # This must acquire the lock, not time out as busy, and clear the leftover
    # index line/metadata from the failed attempt.
    result = asyncio.run(svc.forget(KEY, "global"))

    assert result.action == "absent"
    _assert_valid_end_state(_state(svc))
    assert _state(svc) == {
        "file": False,
        "index": False,
        "db": False,
        "old_text": False,
        "new_text": False,
    }


def test_absent_forget_does_not_create_project_folder(tmp_path: Path) -> None:
    """A typo'd project scope must not create a folder or a lock file."""
    svc = _service(tmp_path, tmp_path / "memory.db")

    result = asyncio.run(svc.forget("never-was", "project", scope_id="no-such-project"))

    assert result.action == "absent"
    assert not (tmp_path / "no-such-project").exists()


def test_busy_forget_waits_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy note must not stop other work on the server's event loop."""
    db_path = tmp_path / "memory.db"
    svc = _service(tmp_path, db_path)
    _store_baseline(svc)
    wiki = svc.get_wiki_path("global", None, KEY)
    lock_path = wiki.parent / f".{wiki.stem}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        memory_service_module,
        "MEMORY_FORGET_LOCK_TIMEOUT_SECONDS",
        0.2,
        raising=False,
    )

    async def scenario() -> list[str]:
        events: list[str] = []

        async def do_forget() -> None:
            try:
                await svc.forget(KEY, "global")
            except RuntimeError:
                events.append("forget")

        async def tick() -> None:
            await asyncio.sleep(0.05)
            events.append("tick")

        await asyncio.gather(do_forget(), tick())
        return events

    mp_ctx = mp.get_context("spawn")
    ready, release = mp_ctx.Event(), mp_ctx.Event()
    holder = mp_ctx.Process(target=_lock_holder, args=(str(lock_path), ready, release))
    holder.start()
    assert ready.wait(20)
    try:
        assert asyncio.run(scenario()) == ["tick", "forget"]
    finally:
        release.set()
        holder.join(30)
    assert holder.exitcode == 0


@pytest.mark.parametrize("key", [KEY, "missing-note"])
def test_busy_forget_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """A lock held past the timeout yields a plain busy error, no mutation."""
    db_path = tmp_path / "memory.db"
    svc = _service(tmp_path, db_path)
    if key == KEY:
        _store_baseline(svc, key)
    before = _state(svc, key)

    wiki = svc.get_wiki_path("global", None, key)
    lock_path = wiki.parent / f".{wiki.stem}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        memory_service_module,
        "MEMORY_FORGET_LOCK_TIMEOUT_SECONDS",
        0.2,
        raising=False,
    )

    mp_ctx = mp.get_context("spawn")
    ready, release = mp_ctx.Event(), mp_ctx.Event()
    holder = mp_ctx.Process(target=_lock_holder, args=(str(lock_path), ready, release))
    holder.start()
    assert ready.wait(20)
    try:
        with pytest.raises(RuntimeError, match="busy"):
            asyncio.run(svc.forget(key, "global"))
        assert _state(svc, key) == before
    finally:
        release.set()
        holder.join(30)
    assert holder.exitcode == 0


def test_forget_leaves_lock_file(tmp_path: Path) -> None:
    """The lock file is a stable rendezvous point, not note content."""
    svc = _service(tmp_path, tmp_path / "memory.db")
    _store_baseline(svc)
    wiki = svc.get_wiki_path("global", None, KEY)
    lock_path = wiki.parent / f".{wiki.stem}.lock"

    assert asyncio.run(svc.forget(KEY, "global")).action == "deleted"
    assert lock_path.exists()


def test_vault_forget_busy_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A busy native peer must not let vault forget deindex first."""
    from test.fixtures.vault_factory import build_vault_fixture

    from sqlalchemy.orm import sessionmaker

    from cli_agent_orchestrator.clients.database import (
        Base,
        MemoryMetadataModel,
        VaultExclusionModel,
        VaultNoteModel,
    )
    from cli_agent_orchestrator.services import memory_service, settings_service
    from cli_agent_orchestrator.services.vault import reader
    from cli_agent_orchestrator.services.vault import reconcile as reconcile_module
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    engine = create_engine(f"sqlite:///{tmp_path / 'vault.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    monkeypatch.setattr(reconcile_module, "SessionLocal", session_factory)
    monkeypatch.setattr(reader, "SessionLocal", session_factory)
    monkeypatch.setattr(reconcile_module, "_replace_vault_edges", lambda *_a, **_k: None)
    monkeypatch.setattr(reconcile_module, "_clear_stale_vault_edges", lambda *_a, **_k: None)
    monkeypatch.setattr(reconcile_module, "_emit_audit_events", lambda *_a, **_k: None)
    monkeypatch.setattr(memory_service, "_is_memory_enabled", lambda: True)
    fixture = build_vault_fixture(tmp_path)
    config = VaultConfig(enabled=True, vaults=[fixture.vault])
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)

    svc = MemoryService(base_dir=tmp_path / "native", db_engine=engine)
    asyncio.run(
        svc.store(
            content="managed vault body",
            scope="global",
            memory_type="reference",
            key="managed-topic",
        )
    )
    with session_factory() as db:
        assert db.query(VaultNoteModel).filter_by(cao_key="managed-topic").one().status == "indexed"
        assert (
            db.query(MemoryMetadataModel)
            .filter_by(key="managed-topic", source_kind="vault")
            .count()
            == 1
        )

    wiki = svc.get_wiki_path("global", None, "managed-topic")
    lock_path = wiki.parent / f".{wiki.stem}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        memory_service_module,
        "MEMORY_FORGET_LOCK_TIMEOUT_SECONDS",
        0.2,
        raising=False,
    )
    mp_ctx = mp.get_context("spawn")
    ready, release = mp_ctx.Event(), mp_ctx.Event()
    holder = mp_ctx.Process(target=_lock_holder, args=(str(lock_path), ready, release))
    holder.start()
    assert ready.wait(20)
    try:
        with pytest.raises(RuntimeError, match="busy"):
            asyncio.run(svc.forget("managed-topic", "global"))
    finally:
        release.set()
        holder.join(30)

    with session_factory() as db:
        assert db.query(VaultNoteModel).filter_by(cao_key="managed-topic").one().status == "indexed"
        assert db.query(VaultExclusionModel).filter_by(cao_key="managed-topic").count() == 0
        assert (
            db.query(MemoryMetadataModel)
            .filter_by(key="managed-topic", source_kind="vault")
            .count()
            == 1
        )


def test_absent_forget_removes_leftover_index_line(tmp_path: Path) -> None:
    """A second forget reports absent but clears the index line left by damage."""
    svc = _service(tmp_path, tmp_path / "memory.db")
    _store_baseline(svc)
    wiki = svc.get_wiki_path("global", None, KEY)
    wiki.unlink()  # simulate the file loss that left the index/row behind
    assert _state(svc)["index"] and _state(svc)["db"]

    result = asyncio.run(svc.forget(KEY, "global"))

    assert result.action == "absent"
    _assert_valid_end_state(_state(svc))
    assert _state(svc) == {
        "file": False,
        "index": False,
        "db": False,
        "old_text": False,
        "new_text": False,
    }


def test_cleanup_skips_busy_note_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Server-start cleanup must skip a busy note and expire the next one."""
    from datetime import datetime, timedelta, timezone

    from cli_agent_orchestrator.services import cleanup_service
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    base_dir = tmp_path / "memory"
    db_path = tmp_path / "memory.db"
    svc = _service(base_dir, db_path)
    ctx = {"session_name": "cleanup-session"}
    free_key, busy_key = "free-note", "busy-note"
    # Stored second means it appears first in index.md, so cleanup meets the
    # busy note before the free one.
    _store_baseline(svc, free_key, scope="session", terminal_context=ctx)
    _store_baseline(svc, busy_key, scope="session", terminal_context=ctx)
    old = (datetime.now(timezone.utc) - timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    index = svc.get_index_path("session", "cleanup-session")
    lines = index.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if f"[{free_key}](" in line or f"[{busy_key}](" in line:
            lines[i] = line.replace(line.split("updated:")[-1], old)
    index.write_text("\n".join(lines) + "\n", encoding="utf-8")

    monkeypatch.setattr(cleanup_service, "MEMORY_BASE_DIR", base_dir)
    monkeypatch.setattr(memory_service_module, "MEMORY_BASE_DIR", base_dir)
    monkeypatch.setattr(
        memory_service_module,
        "MEMORY_FORGET_LOCK_TIMEOUT_SECONDS",
        0.2,
        raising=False,
    )
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "get_vault_config", lambda: VaultConfig(enabled=False))

    wiki = svc.get_wiki_path("session", "cleanup-session", busy_key)
    lock_path = wiki.parent / f".{wiki.stem}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    mp_ctx = mp.get_context("spawn")
    ready, release = mp_ctx.Event(), mp_ctx.Event()
    holder = mp_ctx.Process(target=_lock_holder, args=(str(lock_path), ready, release))
    holder.start()
    assert ready.wait(20)
    try:
        with caplog.at_level("WARNING"):
            asyncio.run(cleanup_service.cleanup_expired_memories())
    finally:
        release.set()
        holder.join(30)

    assert "busy" in caplog.text
    assert not svc.get_wiki_path("session", "cleanup-session", free_key).exists()
    assert svc.get_wiki_path("session", "cleanup-session", busy_key).exists()


def _lock_is_held(lock_path: Path) -> bool:
    """Whether some open file holds the note lock (flock is per open file)."""
    if not lock_path.exists():
        return False
    with open(lock_path, "a") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(probe, fcntl.LOCK_UN)
        return False


def _spy_on_writes(
    svc: MemoryService, monkeypatch: pytest.MonkeyPatch, lock_path: Path
) -> list[tuple[str, bool]]:
    """Record every write forget makes, and whether the note lock was held then."""
    from cli_agent_orchestrator.services import memory_entities

    calls: list[tuple[str, bool]] = []

    def spy(name: str, real: Any) -> Any:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            calls.append((name, _lock_is_held(lock_path)))
            return real(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(svc, "_update_index", spy("index", svc._update_index))
    monkeypatch.setattr(svc, "_delete_metadata", spy("metadata", svc._delete_metadata))
    monkeypatch.setattr(svc, "_purge_relationships", spy("relations", svc._purge_relationships))
    monkeypatch.setattr(
        memory_entities, "forget_topic", spy("mentions", memory_entities.forget_topic)
    )
    return calls


def _relations_service(svc: MemoryService, monkeypatch: pytest.MonkeyPatch) -> Any:
    from sqlalchemy.orm import sessionmaker

    from cli_agent_orchestrator.services import memory_relationship_service

    monkeypatch.setattr(
        memory_relationship_service, "SessionLocal", sessionmaker(bind=svc._db_engine)
    )
    return memory_relationship_service.MemoryRelationshipService()


def test_save_that_creates_the_folder_after_forget_looked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save that makes the note's folder after forget's first look stays whole."""
    svc = _service(tmp_path, tmp_path / "memory.db")
    folder = svc.get_wiki_path("global", None, KEY).parent
    assert not folder.exists()

    forget_looked, store_paused, resume_store = (threading.Event() for _ in range(3))
    real_exists = Path.exists

    def exists(self: Path, *args: Any, **kwargs: Any) -> bool:
        found = real_exists(self, *args, **kwargs)
        if self == folder and not forget_looked.is_set():
            # Only forget runs yet; hold it here until the save is half done.
            forget_looked.set()
            assert store_paused.wait(20), "save did not reach its pause point"
        return found

    real_update_index = svc._update_index

    def pausing_update_index(*args: Any, **kwargs: Any) -> Any:
        if args[-1] != "remove":
            # The note file is written; its index line and row are not yet.
            store_paused.set()
            assert resume_store.wait(20), "save was not resumed"
        return real_update_index(*args, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)
    monkeypatch.setattr(svc, "_update_index", pausing_update_index)

    results: dict[str, Any] = {}

    def run(name: str, coro_factory: Any) -> None:
        try:
            results[name] = asyncio.run(coro_factory())
        except BaseException as exc:  # noqa: BLE001 - reported below
            results[name] = exc

    forget = threading.Thread(
        target=run, args=("forget", lambda: svc.forget(KEY, "global")), daemon=True
    )
    store = threading.Thread(
        target=run,
        args=(
            "store",
            lambda: svc.store(
                content="new content", scope="global", memory_type="user", key=KEY, tags="new"
            ),
        ),
        daemon=True,
    )
    forget.start()
    assert forget_looked.wait(20), "forget did not look at the folder"
    store.start()
    forget.join(20)
    assert not forget.is_alive(), "forget waited for the save; it had nothing to wait for"
    resume_store.set()
    store.join(20)
    assert not store.is_alive()

    assert not isinstance(results["store"], BaseException), results["store"]
    assert _state(svc) == {
        "file": True,
        "index": True,
        "db": True,
        "old_text": False,
        "new_text": True,
    }
    assert results["forget"].action == "absent"


@pytest.mark.parametrize("trace", ["index", "metadata", "relations"])
def test_forget_after_folder_removed_cleans_up_under_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trace: str
) -> None:
    """A note folder removed by hand: forget clears what is left, holding the lock."""
    svc = _service(tmp_path, tmp_path / "memory.db")
    relations = _relations_service(svc, monkeypatch)
    _store_baseline(svc)
    _store_baseline(svc, "other-note")
    relations.create("global", None, KEY, "other-note", "relates_to", "human")
    wiki = svc.get_wiki_path("global", None, KEY)
    shutil.rmtree(wiki.parent)  # the index lives one folder up and stays
    # Leave only the one kind of trace this case is about.
    if trace != "index":
        svc._update_index("global", None, KEY, "", "", "", "2026-01-01T00:00:00Z", "remove")
    if trace != "metadata":
        svc._delete_metadata(KEY, "global", None)
    if trace != "relations":
        relations.purge_for_key("global", None, KEY)
    assert not wiki.parent.exists()
    calls = _spy_on_writes(svc, monkeypatch, wiki.parent / f".{wiki.stem}.lock")

    result = asyncio.run(svc.forget(KEY, "global"))

    assert result.action == "absent"
    assert calls, "forget left the stale trace in place"
    assert all(held for _name, held in calls), calls
    assert _state(svc) == {
        "file": False,
        "index": False,
        "db": False,
        "old_text": False,
        "new_text": False,
    }
    assert not relations.purge_for_key("global", None, KEY)


def test_forget_of_a_note_that_never_was_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No folder, no lock file and no write when nothing names the note."""
    svc = _service(tmp_path, tmp_path / "memory.db")
    _relations_service(svc, monkeypatch)
    _store_baseline(svc, "other-note")  # the index exists, without this note's line
    index = svc.get_index_path("session", "s-1")
    before = index.read_bytes()
    wiki = svc.get_wiki_path("session", "s-1", "never-was")
    assert not wiki.parent.exists()
    calls = _spy_on_writes(svc, monkeypatch, wiki.parent / f".{wiki.stem}.lock")

    result = asyncio.run(svc.forget("never-was", "session", scope_id="s-1"))

    assert result.action == "absent"
    assert calls == []
    assert not wiki.parent.exists()
    assert index.read_bytes() == before
