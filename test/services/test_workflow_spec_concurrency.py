"""Process-level races for workflow spec create and update publication."""

from __future__ import annotations

import hashlib
import multiprocessing
import os
import queue
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from cli_agent_orchestrator.services import workflow_spec_service as svc
from cli_agent_orchestrator.utils import atomic_file

BASE = "INPUTS = {}\nVALUE = 'base'\n"
UNICODE_PARENT_ALIASES = [
    pytest.param("ünicode", id="case"),
    pytest.param("U\u0308nicode", id="normalization"),
]


def _large_source(label: str) -> str:
    # Padded well past a trivial file so the write/publish these tests race against
    # takes long enough to actually land a race, but kept comfortably under
    # SCRIPT_LINT_MAX_SOURCE_CHARS (128 KiB, #969/#970) -- a padded spec this size is
    # a test fixture, not a real workflow script, so it must stay inside the real
    # linter's cap or every write here is refused before the race ever starts.
    return f"INPUTS = {{}}\nVALUE = {label!r}\n# {label}" + ("x" * 100_000) + "\n"


def _create_worker(
    scan_dir: str,
    label: str,
    start: Any,
    results: Any,
) -> None:
    from cli_agent_orchestrator.services import workflow_spec_service

    start.wait(timeout=10)
    try:
        spec = workflow_spec_service.create_workflow(
            "contended", _large_source(label), scan_dir=scan_dir
        )
        results.put(("ok", label, spec.content_hash))
    except BaseException as exc:  # noqa: BLE001 - child result must reach parent
        results.put(("error", label, type(exc).__name__))


def _update_worker(
    scan_dir: str,
    label: str,
    expected_hash: str,
    start: Any,
    results: Any,
) -> None:
    from cli_agent_orchestrator.services import workflow_spec_service

    start.wait(timeout=10)
    try:
        spec = workflow_spec_service.update_workflow(
            "contended",
            _large_source(label),
            expected_hash,
            scan_dir=scan_dir,
        )
        results.put(("ok", label, spec.content_hash))
    except BaseException as exc:  # noqa: BLE001 - child result must reach parent
        results.put(("error", label, type(exc).__name__, getattr(exc, "actual", None)))


def _named_update_worker(
    scan_dir: str,
    name: str,
    label: str,
    expected_hash: str,
    start: Any,
    results: Any,
) -> None:
    from cli_agent_orchestrator.services import workflow_spec_service

    start.wait(timeout=10)
    try:
        spec = workflow_spec_service.update_workflow(
            name,
            _large_source(label),
            expected_hash,
            scan_dir=scan_dir,
        )
        results.put(("ok", label, spec.content_hash))
    except BaseException as exc:  # noqa: BLE001 - child result must reach parent
        results.put(("error", label, type(exc).__name__, getattr(exc, "actual", None)))


def _large_yaml_source() -> str:
    # A builder-style YAML spec padded with a comment, so its publish is not instant either.
    return (
        '"version": 2\n'
        '"name": "contended"\n'
        '"steps":\n'
        '  - "id": "s1"\n'
        '    "provider": "claude_code"\n'
        '    "agent": "dev"\n'
        '    "prompt": "go"\n'
        '    "next":\n'
        "# " + ("y" * 100_000) + "\n"
    )


def _cross_tier_create_worker(
    scan_dir: str,
    tier: str,
    start: Any,
    results: Any,
) -> None:
    from cli_agent_orchestrator.services import workflow_spec_service

    start.wait(timeout=10)
    try:
        if tier == "yaml":
            written = workflow_spec_service.create_yaml_workflow(
                "contended", _large_yaml_source(), scan_dir=scan_dir
            )
            results.put(("ok", tier, written.content_hash))
        else:
            spec = workflow_spec_service.create_workflow(
                "contended", _large_source(tier), scan_dir=scan_dir
            )
            results.put(("ok", tier, spec.content_hash))
    except BaseException as exc:  # noqa: BLE001 - child result must reach parent
        results.put(("error", tier, type(exc).__name__))


def _run_pair(target: Any, args: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Barrier(3)
    results = ctx.Queue()
    processes = [
        ctx.Process(target=target, args=(*worker_args, start, results)) for worker_args in args
    ]
    for process in processes:
        process.start()
    start.wait(timeout=10)
    for process in processes:
        process.join(timeout=20)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
            pytest.fail("workflow writer did not finish within the bounded join")
        assert process.exitcode == 0

    received: list[tuple[Any, ...]] = []
    for _ in processes:
        try:
            received.append(results.get(timeout=30))
        except queue.Empty:
            pytest.fail("workflow writer exited without returning a result")
    return received


def test_two_process_creates_have_exactly_one_winner(tmp_path: Path) -> None:
    outcomes = _run_pair(
        _create_worker,
        [(str(tmp_path), "alpha"), (str(tmp_path), "bravo")],
    )

    winners = [outcome for outcome in outcomes if outcome[0] == "ok"]
    losers = [outcome for outcome in outcomes if outcome[0] == "error"]
    assert len(winners) == 1, outcomes
    assert len(losers) == 1, outcomes
    assert losers[0][2] == "FileExistsError"

    final = (tmp_path / "contended.py").read_bytes()
    winner_label = winners[0][1]
    assert final == _large_source(winner_label).encode("utf-8")
    assert winners[0][2] == hashlib.sha256(final).hexdigest()


def test_python_and_yaml_creates_of_one_name_have_exactly_one_winner(tmp_path: Path) -> None:
    """Both tiers' writers take the same lock, so the second sees the first's file.

    With a per-tier lock both could pass their existence checks and both publish, leaving a
    ``.py`` beside a ``.yaml``: the same-stem collision every later read refuses.
    """
    outcomes = _run_pair(
        _cross_tier_create_worker,
        [(str(tmp_path), "python"), (str(tmp_path), "yaml")],
    )

    winners = [outcome for outcome in outcomes if outcome[0] == "ok"]
    losers = [outcome for outcome in outcomes if outcome[0] == "error"]
    assert len(winners) == 1, outcomes
    assert len(losers) == 1, outcomes
    assert losers[0][2] == "TierCollisionError"

    published = "contended.yaml" if winners[0][1] == "yaml" else "contended.py"
    assert sorted(os.listdir(tmp_path)) == [published]
    assert winners[0][2] == hashlib.sha256((tmp_path / published).read_bytes()).hexdigest()


def test_two_same_hash_process_updates_have_exactly_one_winner(tmp_path: Path) -> None:
    created = svc.create_workflow("contended", BASE, scan_dir=str(tmp_path))

    outcomes = _run_pair(
        _update_worker,
        [
            (str(tmp_path), "alpha", created.content_hash),
            (str(tmp_path), "bravo", created.content_hash),
        ],
    )

    winners = [outcome for outcome in outcomes if outcome[0] == "ok"]
    losers = [outcome for outcome in outcomes if outcome[0] == "error"]
    assert len(winners) == 1, outcomes
    assert len(losers) == 1, outcomes
    assert losers[0][2] == "StaleSpecError"

    final = (tmp_path / "contended.py").read_bytes()
    winner_label = winners[0][1]
    assert final == _large_source(winner_label).encode("utf-8")
    assert winners[0][2] == hashlib.sha256(final).hexdigest()
    assert losers[0][3] == winners[0][2]


def test_case_variants_select_same_workflow_lock_identity(tmp_path: Path) -> None:
    safe_base = os.path.realpath(tmp_path)
    mixed_case = svc._workflow_lock_identity(
        svc._safe_spec_path(tmp_path / "MixedCase.py", safe_base), safe_base
    )
    lower_case = svc._workflow_lock_identity(
        svc._safe_spec_path(tmp_path / "mixedcase.py", safe_base), safe_base
    )

    assert mixed_case == lower_case
    assert atomic_file._lock_path_for_identity(mixed_case) == atomic_file._lock_path_for_identity(
        lower_case
    )


def test_case_alias_same_hash_updates_have_exactly_one_winner(tmp_path: Path) -> None:
    created = svc.create_workflow("MixedCase", BASE, scan_dir=str(tmp_path))
    mixed_case = tmp_path / "MixedCase.py"
    lower_case = tmp_path / "mixedcase.py"
    try:
        case_aliases_same_file = os.path.samefile(mixed_case, lower_case)
    except FileNotFoundError:
        case_aliases_same_file = False
    if not case_aliases_same_file:
        pytest.skip("temporary filesystem is case-sensitive")

    outcomes = _run_pair(
        _named_update_worker,
        [
            (str(tmp_path), "MixedCase", "alpha", created.content_hash),
            (str(tmp_path), "mixedcase", "bravo", created.content_hash),
        ],
    )

    winners = [outcome for outcome in outcomes if outcome[0] == "ok"]
    losers = [outcome for outcome in outcomes if outcome[0] == "error"]
    assert len(winners) == 1, outcomes
    assert len(losers) == 1, outcomes
    assert losers[0][2] == "StaleSpecError"

    final = mixed_case.read_bytes()
    winner_label = winners[0][1]
    assert final == _large_source(winner_label).encode("utf-8")
    assert winners[0][2] == hashlib.sha256(final).hexdigest()
    assert losers[0][3] == winners[0][2]


def _unicode_parent_aliases(tmp_path: Path, alias_name: str) -> tuple[Path, Path]:
    canonical_parent = tmp_path / "Ünicode"
    canonical_parent.mkdir()
    alias_parent = tmp_path / alias_name
    try:
        aliases_same_parent = os.path.samefile(canonical_parent, alias_parent)
    except FileNotFoundError:
        aliases_same_parent = False
    if not aliases_same_parent:
        pytest.skip(f"temporary filesystem does not support {alias_name!r} alias")
    return canonical_parent, alias_parent


@pytest.mark.parametrize("alias_name", UNICODE_PARENT_ALIASES)
def test_unicode_parent_aliases_select_same_workflow_lock_identity(
    tmp_path: Path, alias_name: str
) -> None:
    canonical_parent, alias_parent = _unicode_parent_aliases(tmp_path, alias_name)
    canonical_target = svc._safe_spec_path(canonical_parent / "workflow.py", str(canonical_parent))
    alias_target = svc._safe_spec_path(alias_parent / "workflow.py", str(alias_parent))

    assert svc._workflow_lock_identity(
        canonical_target, os.path.realpath(canonical_parent)
    ) == svc._workflow_lock_identity(alias_target, os.path.realpath(alias_parent))


@pytest.mark.parametrize("alias_name", UNICODE_PARENT_ALIASES)
def test_unicode_parent_alias_same_hash_updates_have_exactly_one_winner(
    tmp_path: Path, alias_name: str
) -> None:
    canonical_parent, alias_parent = _unicode_parent_aliases(tmp_path, alias_name)
    created = svc.create_workflow("contended", BASE, scan_dir=str(canonical_parent))

    outcomes = _run_pair(
        _update_worker,
        [
            (str(canonical_parent), "alpha", created.content_hash),
            (str(alias_parent), "bravo", created.content_hash),
        ],
    )

    winners = [outcome for outcome in outcomes if outcome[0] == "ok"]
    losers = [outcome for outcome in outcomes if outcome[0] == "error"]
    assert len(winners) == 1, outcomes
    assert len(losers) == 1, outcomes
    assert losers[0][2] == "StaleSpecError"

    final = (canonical_parent / "contended.py").read_bytes()
    winner_label = winners[0][1]
    assert final == _large_source(winner_label).encode("utf-8")
    assert winners[0][2] == hashlib.sha256(final).hexdigest()
    assert losers[0][3] == winners[0][2]


def test_distinct_physical_parents_select_distinct_workflow_lock_identities(
    tmp_path: Path,
) -> None:
    first_parent = tmp_path / "first"
    second_parent = tmp_path / "second"
    first_parent.mkdir()
    second_parent.mkdir()

    first_target = svc._safe_spec_path(first_parent / "workflow.py", str(first_parent))
    second_target = svc._safe_spec_path(second_parent / "workflow.py", str(second_parent))

    assert svc._workflow_lock_identity(
        first_target, os.path.realpath(first_parent)
    ) != svc._workflow_lock_identity(second_target, os.path.realpath(second_parent))


def test_workflow_lock_identity_refuses_unavailable_parent_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = svc._safe_spec_path(tmp_path / "workflow.py", str(tmp_path))
    parent = os.path.dirname(target)
    real_stat = os.stat

    def _refuse_target_parent(
        path: os.PathLike[str] | str, *args: Any, **kwargs: Any
    ) -> os.stat_result:
        if os.fspath(path) == parent:
            raise PermissionError(f"refused {path}")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(svc.os, "stat", _refuse_target_parent)

    with pytest.raises(
        atomic_file.LockUnavailableError,
        match="cannot identify workflow lock parent",
    ):
        svc._workflow_lock_identity(target, parent)


def test_workflow_lock_identity_rechecks_target_containment_before_stat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = "/validated/workflows/example.py"
    parent = "/validated/workflows"
    real_realpath = os.path.realpath

    def _redirect_target_after_validation(path: os.PathLike[str] | str) -> str:
        value = os.fspath(path)
        if value == parent:
            return parent
        if value == target:
            return "/outside/example.py"
        return real_realpath(path)

    monkeypatch.setattr(svc.os.path, "realpath", _redirect_target_after_validation)

    with pytest.raises(
        atomic_file.LockUnavailableError,
        match="escapes its canonical parent",
    ):
        svc._workflow_lock_identity(target, parent)


def test_workflow_lock_identity_rejects_sibling_prefix_after_realpath(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = "/validated/workflows/example.py"
    parent = "/validated/workflows"
    real_realpath = os.path.realpath

    def _redirect_target_to_sibling_prefix(path: os.PathLike[str] | str) -> str:
        value = os.fspath(path)
        if value == parent:
            return parent
        if value == target:
            return "/validated/workflows-evil/example.py"
        return real_realpath(path)

    monkeypatch.setattr(svc.os.path, "realpath", _redirect_target_to_sibling_prefix)

    with pytest.raises(
        atomic_file.LockUnavailableError,
        match="escapes its canonical parent",
    ):
        svc._workflow_lock_identity(target, parent)


def test_concurrent_reader_observes_only_complete_old_or_new_bytes(tmp_path: Path) -> None:
    created = svc.create_workflow("contended", BASE, scan_dir=str(tmp_path))
    new_source = _large_source("reader-safe")
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Barrier(2)
    results = ctx.Queue()
    process = ctx.Process(
        target=_update_worker,
        args=(str(tmp_path), "reader-safe", created.content_hash, start, results),
    )
    process.start()
    start.wait(timeout=10)

    target = tmp_path / "contended.py"
    allowed = {BASE.encode("utf-8"), new_source.encode("utf-8")}
    observed: set[bytes] = set()
    deadline = time.monotonic() + 20
    while process.is_alive() and time.monotonic() < deadline:
        observed.add(target.read_bytes())
    process.join(timeout=30)

    assert process.exitcode == 0
    assert results.get(timeout=30)[0] == "ok"
    observed.add(target.read_bytes())
    assert observed <= allowed
    assert target.read_bytes() == new_source.encode("utf-8")


def test_failed_create_contender_releases_lock_for_next_writer(tmp_path: Path) -> None:
    svc.create_workflow("contended", BASE, scan_dir=str(tmp_path))

    with pytest.raises(FileExistsError):
        svc.create_workflow("contended", _large_source("loser"), scan_dir=str(tmp_path))

    (tmp_path / "contended.py").unlink()
    winner = svc.create_workflow("contended", _large_source("next"), scan_dir=str(tmp_path))
    assert winner.source == _large_source("next")


def test_service_lock_timeout_preserves_target_and_releases_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "contended.py"
    target.write_text(BASE, encoding="utf-8")
    holder_ready = threading.Event()
    release_holder = threading.Event()
    lock_identity = svc._workflow_lock_identity(
        svc._safe_spec_path(target, str(tmp_path)), os.path.realpath(tmp_path)
    )

    def _hold() -> None:
        with atomic_file.strict_identity_lock(lock_identity, target):
            holder_ready.set()
            release_holder.wait(timeout=30)

    holder = threading.Thread(target=_hold)
    holder.start()
    assert holder_ready.wait(timeout=30)

    real_strict_lock = atomic_file.strict_identity_lock

    @contextmanager
    def _short_lock(identity: str, path: Path):
        with real_strict_lock(identity, path, lock_timeout=0.1):
            yield

    monkeypatch.setattr(svc, "strict_identity_lock", _short_lock)
    try:
        with pytest.raises(atomic_file.LockTimeoutError):
            svc.update_workflow(
                "contended",
                _large_source("never"),
                hashlib.sha256(BASE.encode("utf-8")).hexdigest(),
                scan_dir=str(tmp_path),
            )
        assert target.read_text(encoding="utf-8") == BASE
    finally:
        release_holder.set()
        holder.join(timeout=30)

    assert not holder.is_alive()
    with real_strict_lock(lock_identity, target, lock_timeout=0.5):
        pass


def test_service_refuses_unsupported_lock_without_touching_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "contended.py"
    target.write_text(BASE, encoding="utf-8")
    monkeypatch.setattr(atomic_file, "_FCNTL_AVAILABLE", False)

    with pytest.raises(atomic_file.LockUnavailableError):
        svc.update_workflow(
            "contended",
            _large_source("never"),
            hashlib.sha256(BASE.encode("utf-8")).hexdigest(),
            scan_dir=str(tmp_path),
        )

    assert target.read_text(encoding="utf-8") == BASE
    assert sorted(path.name for path in tmp_path.iterdir()) == ["contended.py"]


def _paused_writer(
    scan_dir: str,
    db_path: str,
    operation: str,
    expected_hash: str,
    locked: Any,
    release: Any,
    results: Any,
) -> None:
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.services import workflow_spec_service

    constants.DATABASE_FILE = Path(db_path)
    persist = workflow_spec_service._persist_spec

    def paused_persist(*args: Any, **kwargs: Any):
        locked.set()
        if not release.wait(timeout=15):
            raise RuntimeError("writer was not released")
        return persist(*args, **kwargs)

    workflow_spec_service._persist_spec = paused_persist
    try:
        if operation == "create":
            workflow_spec_service.create_workflow("contended", BASE, scan_dir=scan_dir)
        else:
            workflow_spec_service.update_workflow(
                "contended", _large_source("updated"), expected_hash, scan_dir=scan_dir
            )
        results.put(("writer", "ok"))
    except BaseException as exc:  # noqa: BLE001 - return child failures to parent
        results.put(("writer", type(exc).__name__))


def _delete_worker(
    scan_dir: str,
    db_path: str,
    started: Any,
    done: Any,
    results: Any,
) -> None:
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.services import workflow_spec_service

    constants.DATABASE_FILE = Path(db_path)
    started.set()
    try:
        workflow_spec_service.delete_workflow("contended", scan_dir=scan_dir)
        results.put(("delete", "ok"))
    except BaseException as exc:  # noqa: BLE001 - return child failures to parent
        results.put(("delete", type(exc).__name__))
    finally:
        done.set()


@pytest.mark.parametrize("operation", ["create", "update"])
def test_delete_waits_for_same_name_writer_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from cli_agent_orchestrator.clients.database import _migrate_workflow_index

    db_path = tmp_path / "index.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path)
    _migrate_workflow_index()
    expected_hash = ""
    if operation == "update":
        expected_hash = svc.create_workflow("contended", BASE, scan_dir=str(tmp_path)).content_hash

    ctx = multiprocessing.get_context("spawn")
    locked, release, started, done = (ctx.Event() for _ in range(4))
    results = ctx.Queue()
    writer = ctx.Process(
        target=_paused_writer,
        args=(str(tmp_path), str(db_path), operation, expected_hash, locked, release, results),
    )
    deleter = ctx.Process(
        target=_delete_worker,
        args=(str(tmp_path), str(db_path), started, done, results),
    )
    writer.start()
    try:
        assert locked.wait(timeout=10), "writer never reached publication under its lock"
        deleter.start()
        assert started.wait(timeout=10), "delete process never started"
        assert not done.wait(timeout=0.5), "delete ran while the writer still held its lock"
        assert (tmp_path / "contended.py").exists() == (operation == "update")
    finally:
        release.set()
        for process in (writer, deleter):
            if process.pid is not None:
                process.join(timeout=20)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)

    assert writer.exitcode == deleter.exitcode == 0
    assert sorted(results.get(timeout=30) for _ in range(2)) == [("delete", "ok"), ("writer", "ok")]
    assert not (tmp_path / "contended.py").exists()
    with svc._connect() as conn:
        assert conn.execute("SELECT name FROM workflow_index").fetchall() == []
    with pytest.raises(KeyError):
        svc.delete_workflow("contended", scan_dir=str(tmp_path))
