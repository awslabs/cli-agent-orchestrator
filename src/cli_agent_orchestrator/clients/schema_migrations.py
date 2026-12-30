"""Ordered schema upgrades with a recorded, verified 2.5 baseline.

While HEAD is 1, the legacy chain runs on every start; when v2 lands it freezes.
New schema changes merged from main then need numbered, idempotent migrations,
and legacy changes made before v2 require a corresponding manifest update.
"""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Callable, Iterator
from uuid import uuid4

from sqlalchemy.exc import DBAPIError

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients.schema_manifest import (
    NONUNIQUE_INDEXES_V1,
    SCHEMA_MANIFEST_V1,
    TOLERATED_UNIQUE_INDEXES,
    is_pre_baseline_table,
)
from cli_agent_orchestrator.utils import server_lock

logger = logging.getLogger(__name__)
SCHEMA_MIGRATE_LOCK_TIMEOUT_S = constants.SCHEMA_MIGRATE_LOCK_TIMEOUT_S
RECORD_TABLE = "cao_schema_migrations"
_RUNNING_SCHEMA_MIGRATION: ContextVar[bool] = ContextVar("running_schema_migration", default=False)
_MIGRATION_ACTIVE: tuple[int, int] | None = None
CREATE_RECORD = """CREATE TABLE IF NOT EXISTS cao_schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('started','applied')),
    cao_version TEXT NOT NULL,
    started_at TEXT NOT NULL,
    applied_at TEXT,
    backup_path TEXT
)"""


class SchemaError(RuntimeError):
    """A database cannot safely be opened by this binary."""


class SchemaTooNewError(SchemaError):
    """The recorded version is not understood by this binary."""


class SchemaHistoryGapError(SchemaTooNewError):
    """Applied schema history has a missing migration."""


class UnrecognisedSchemaError(SchemaError):
    """The database does not have a recognised CAO layout."""


class SchemaRetryableError(SchemaError):
    """A transient SQLite failure prevents checking the database."""


class MigrationInterruptedError(SchemaError):
    """An unfinished non-rerunnable migration needs manual recovery."""


def schema_refusal_detail(error: SchemaError) -> str:
    """Return fixed HTTP advice without exposing the database path or writer version."""
    if isinstance(error, SchemaRetryableError):
        return "Database schema could not be checked; retry when SQLite is available (see docs/updating.md)."
    if isinstance(error, MigrationInterruptedError):
        return "Database migration is incomplete; retry after it finishes or restore a known-good backup (see docs/updating.md)."
    if isinstance(error, SchemaTooNewError):
        return "Database schema is newer or unknown; restart this process with the installed CAO (upgrade CAO if necessary); see docs/updating.md."
    return "Database schema is unrecognised; restore a known-good backup (see docs/updating.md)."


class MigrationFailedError(SchemaError):
    """A migration failed before its version was stamped."""


class LegacyMigratorError(SchemaError):
    """A legacy schema step failed independently of manifest verification."""


class SchemaBackupError(SchemaError):
    """A consistent snapshot could not be made."""


class MigrationLockTimeout(SchemaError):
    """Another process is still upgrading the database."""


class ServerRunningError(SchemaError):
    """A running server must upgrade the database itself."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]
    transactional: bool
    rerunnable: bool


def _apply_baseline(connection: sqlite3.Connection) -> None:
    from cli_agent_orchestrator.clients import database

    token = database._RUNNING_LEGACY_MIGRATION.set(True)
    try:
        try:
            database._apply_legacy_schema()
        except Exception as error:
            if isinstance(error, LegacyMigratorError):
                raise
            raise LegacyMigratorError(str(error)) from error
    finally:
        database._RUNNING_LEGACY_MIGRATION.reset(token)
    _verify_manifest(connection)


MIGRATIONS = (Migration(1, "baseline_2_5", _apply_baseline, False, True),)
HEAD = MIGRATIONS[-1].version


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_tenant_tables(connection: sqlite3.Connection) -> None:
    """Create the identity tables in the caller's transaction.

    Keep foreign-key enforcement off on the migration connection and run
    ``PRAGMA foreign_key_check`` before committing. Enable enforcement on normal write connections.
    The ``*_by`` columns hold ``principal:<id>`` or ``operator:<name>``, with NULL for CAO itself.
    """
    for statement in (
        """CREATE TABLE IF NOT EXISTS tenant (
            id TEXT NOT NULL PRIMARY KEY CHECK (id <> ''),
            slug TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('local', 'standard')),
            status TEXT NOT NULL CHECK (status IN ('active', 'suspended')),
            settings_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            created_by TEXT
        )""",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_tenant_local ON tenant (kind) WHERE kind = 'local'",
        """CREATE TABLE IF NOT EXISTS principal (
            id TEXT NOT NULL PRIMARY KEY CHECK (id <> ''),
            kind TEXT NOT NULL CHECK (kind = 'user'),
            display_name TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS installation (
            id TEXT NOT NULL PRIMARY KEY,
            mode TEXT NOT NULL CHECK (mode IN ('local', 'shared')),
            local_tenant_id TEXT NOT NULL REFERENCES tenant (id),
            local_principal_id TEXT NOT NULL REFERENCES principal (id),
            shared_enabled_at TEXT,
            shared_enabled_by TEXT
        )""",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_installation_singleton ON installation ((1))",
        """CREATE TABLE IF NOT EXISTS membership (
            id TEXT NOT NULL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenant (id),
            principal_id TEXT NOT NULL REFERENCES principal (id),
            role TEXT NOT NULL CHECK (role IN ('admin', 'member')),
            status TEXT NOT NULL CHECK (status IN ('active', 'removed')),
            authz_version INTEGER NOT NULL DEFAULT 1 CHECK (typeof(authz_version) = 'integer'),
            created_at TEXT NOT NULL,
            created_by TEXT,
            removed_at TEXT,
            removed_by TEXT,
            UNIQUE (tenant_id, principal_id)
        )""",
    ):
        connection.execute(statement)


def seed_local_identity(connection: sqlite3.Connection) -> None:
    """Seed the local identity and check its tables' references in the caller's transaction.

    Keep foreign-key enforcement off on the migration connection and run
    ``PRAGMA foreign_key_check`` before committing. Enable enforcement on normal write connections.
    """
    if connection.execute("SELECT 1 FROM installation").fetchone() is None:
        installation_id, tenant_id, principal_id, membership_id = (str(uuid4()) for _ in range(4))
        created_at = _now()
        connection.execute(
            "INSERT INTO tenant (id, slug, display_name, kind, status, created_at) "
            "VALUES (?, 'local', 'Local', 'local', 'active', ?)",
            (tenant_id, created_at),
        )
        connection.execute(
            "INSERT INTO principal (id, kind, display_name, status, created_at) "
            "VALUES (?, 'user', 'Local owner', 'active', ?)",
            (principal_id, created_at),
        )
        connection.execute(
            "INSERT INTO installation (id, mode, local_tenant_id, local_principal_id) "
            "VALUES (?, 'local', ?, ?)",
            (installation_id, tenant_id, principal_id),
        )
        connection.execute(
            "INSERT INTO membership (id, tenant_id, principal_id, role, status, created_at) "
            "VALUES (?, ?, ?, 'admin', 'active', ?)",
            (membership_id, tenant_id, principal_id, created_at),
        )

    for table in ("installation", "membership"):
        if connection.execute(f"PRAGMA foreign_key_check({table})").fetchone() is not None:
            raise sqlite3.IntegrityError(f"Foreign-key check failed for {table}")


def _writer_version() -> str:
    try:
        return version("cli-agent-orchestrator")
    except PackageNotFoundError:
        return "unknown"


def _sqlite_cause(error: BaseException) -> sqlite3.DatabaseError | None:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, sqlite3.DatabaseError):
            return current
        if isinstance(current, DBAPIError) and isinstance(current.orig, sqlite3.DatabaseError):
            return current.orig
        current = current.__cause__
    return None


@contextmanager
def _migration_lock(path: Path) -> Iterator[int]:
    lock = path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + SCHEMA_MIGRATE_LOCK_TIMEOUT_S
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    holder = os.read(descriptor, 128).decode("ascii", errors="replace").strip()
                    raise MigrationLockTimeout(
                        f"Another CAO process ({holder or 'holder unknown'}) is upgrading "
                        f"the database under schema lock {lock}; retry when it finishes"
                    ) from error
                time.sleep(0.05)
        _lock_phase(descriptor, "checking")
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _migration_lock_holder(path: Path) -> Iterator[str | None]:
    lock = path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        yield None
        return
    except OSError as error:
        raise SchemaRetryableError(f"Cannot check schema migration lock {lock}: {error}") from error
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                os.lseek(descriptor, 0, os.SEEK_SET)
                holder = os.read(descriptor, 128).decode("ascii", errors="replace").strip()
            except OSError as error:
                raise SchemaRetryableError(
                    f"Cannot read schema migration lock {lock}: {error}"
                ) from error
            yield holder or "holder unknown"
            return
        except OSError as error:
            raise SchemaRetryableError(
                f"Cannot check schema migration lock {lock}: {error}"
            ) from error
        yield None
    finally:
        os.close(descriptor)


def _lock_phase(descriptor: int, phase: str) -> None:
    os.lseek(descriptor, 0, os.SEEK_SET)
    os.write(descriptor, f"pid {os.getpid()}, phase {phase}".encode("ascii"))
    os.ftruncate(descriptor, os.lseek(descriptor, 0, os.SEEK_CUR))


def _verify_manifest(connection: sqlite3.Connection) -> None:
    problems = []
    for table, (columns, indexes) in SCHEMA_MANIFEST_V1.items():
        if (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            is None
        ):
            problems.append(table)
            continue
        existing = {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}
        problems.extend(f"{table}.{column}" for column in columns if column not in existing)
        unique = {row[1] for row in connection.execute(f'PRAGMA index_list("{table}")') if row[2]}
        for name in indexes:
            if name not in unique:
                if name in TOLERATED_UNIQUE_INDEXES:
                    logger.warning("Missing %s; run cao memory repair --apply", name)
                else:
                    problems.append(f"{table}.{name}")
        for name in NONUNIQUE_INDEXES_V1.get(table, ()):
            if name not in {row[1] for row in connection.execute(f'PRAGMA index_list("{table}")')}:
                logger.warning("Missing non-unique index %s; queries may scan", name)
    if problems:
        raise ValueError("Missing schema: " + ", ".join(problems))


def _backup(source: sqlite3.Connection, path: Path, from_version: int) -> Path:
    backup_dir = path.parent / "backups"
    destination = backup_dir / (
        f"{path.stem}.v{from_version}-to-v{HEAD}."
        f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}.db"
    )
    try:
        size = path.stat().st_size
        if shutil.disk_usage(path.parent).free < 2 * size:
            raise SchemaBackupError(
                f"Insufficient free space for schema backup of {path}: need at least "
                f"{2 * size} bytes; clear space, including old backups in {backup_dir}, and retry"
            )
        backup_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(backup_dir, 0o700)
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        try:
            with closing(sqlite3.connect(destination)) as copy:
                with copy:
                    source.backup(copy)
                    if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise SchemaBackupError(
                            f"Source database {path} failed backup integrity check; "
                            "restore a known-good copy or recover with sqlite3 .recover "
                            "(see docs/updating.md)"
                        )
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        return destination
    except (OSError, sqlite3.Error) as error:
        raise SchemaBackupError(f"Cannot back up database before upgrade: {error}") from error


def _check_server() -> None:
    lock_path = server_lock.SERVER_LOCK_FILE
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as error:
            holder = server_lock.read_holder(lock_path)
            detail = f" (held by pid {holder.pid}, version {holder.version})" if holder else ""
            raise ServerRunningError(f"restart cao-server to finish the upgrade{detail}") from error
    finally:
        os.close(descriptor)


def _change_counter(path: Path) -> int:
    with path.open("rb") as database_file:
        database_file.seek(24)
        return int.from_bytes(database_file.read(4), "big")


def _check_record_rows(rows: list[tuple]) -> int:
    known = {step.version: step for step in MIGRATIONS}
    for step_version, name, state, writer, backup_path in rows:
        if step_version not in known or step_version > HEAD or name != known[step_version].name:
            raise SchemaTooNewError(
                f"Schema version {step_version} written by CAO {writer} exceeds or is unknown "
                f"to this binary (HEAD {HEAD}); upgrade CAO, or restore the backup made "
                f"before that upgrade ({backup_path or 'no recorded backup'}); see docs/updating.md"
            )
        if state == "started" and not known[step_version].rerunnable:
            raise MigrationInterruptedError(
                f"Migration {step_version} was interrupted; restore "
                f"{backup_path or 'a known-good backup'} (see docs/updating.md)"
            )
    applied = max((row[0] for row in rows if row[2] == "applied"), default=0)
    if any(
        step not in {row[0] for row in rows if row[2] == "applied"}
        for step in range(1, applied + 1)
    ):
        raise SchemaHistoryGapError(
            "Unknown gap in schema history; restore a matching backup (see docs/updating.md)"
        )
    return applied


def _migration_skip_active() -> bool:
    return _RUNNING_SCHEMA_MIGRATION.get() and _MIGRATION_ACTIVE == (
        os.getpid(),
        threading.get_ident(),
    )


def require_writable(connection: sqlite3.Connection, path: Path) -> None:
    try:
        _require_writable(connection, path)
    except sqlite3.DatabaseError as error:
        raise _schema_read_error(error, path) from error


def _require_writable(connection: sqlite3.Connection, path: Path) -> None:
    if _migration_skip_active():
        return
    record = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (RECORD_TABLE,)
    ).fetchone()
    if record is None:
        return
    rows = connection.execute(
        "SELECT version, name, state, cao_version, backup_path "
        "FROM cao_schema_migrations ORDER BY version"
    ).fetchall()
    try:
        _check_record_rows(rows)
    except SchemaError as error:
        if isinstance(error, MigrationInterruptedError):
            with _migration_lock_holder(path) as holder:
                if holder is not None:
                    nonrerunnable = {step.version for step in MIGRATIONS if not step.rerunnable}
                    version = next(
                        row[0] for row in rows if row[2] == "started" and row[0] in nonrerunnable
                    )
                    raise MigrationInterruptedError(
                        f"{path}: migration {version} in progress ({holder}); "
                        "retry when it finishes"
                    ) from error
                rows = connection.execute(
                    "SELECT version, name, state, cao_version, backup_path "
                    "FROM cao_schema_migrations ORDER BY version"
                ).fetchall()
                try:
                    _check_record_rows(rows)
                except SchemaError as updated_error:
                    error = updated_error
                else:
                    return
        if isinstance(error, SchemaTooNewError) and not isinstance(error, SchemaHistoryGapError):
            recorded = max((row[0] for row in rows), default=0)
            writer = next((row[3] for row in rows if row[0] == recorded), "unknown")
            raise SchemaTooNewError(
                f"{path}: schema version {recorded} written by CAO {writer} is unknown "
                "to this process; restart this process with the installed CAO "
                "(upgrade CAO if necessary); see docs/updating.md"
            ) from error
        raise type(error)(f"{path}: {error}") from error


def require_writable_path(path: Path | None = None) -> None:
    if _migration_skip_active():
        return
    path = Path(path if path is not None else constants.DATABASE_FILE)
    if not path.is_file():
        return
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True)) as connection:
            require_writable(connection, path)
    except sqlite3.DatabaseError as error:
        raise _schema_read_error(error, path) from error


def connect_checked(
    path: Path | str | None = None, *, mode: str | None = None, **kwargs
) -> sqlite3.Connection:
    """Open ``path`` (default: the CAO database) after checking its schema is writable.

    ``mode`` opens it through a ``file:`` URI with that SQLite mode (``rw`` never
    creates the file); other keyword arguments go to ``sqlite3.connect``.
    """
    path = Path(path if path is not None else constants.DATABASE_FILE)
    # Annotated: with **kwargs, mypy cannot pick a sqlite3.connect overload.
    connection: sqlite3.Connection
    if mode is not None:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, **kwargs)
    else:
        connection = sqlite3.connect(path, **kwargs)
    try:
        require_writable(connection, path)
    except BaseException:
        connection.close()
        raise
    return connection


def _classify(connection: sqlite3.Connection) -> tuple[int, bool, str | None]:
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if not tables:
        return 0, True, None
    if RECORD_TABLE not in tables:
        if "terminals" not in tables and not all(is_pre_baseline_table(t) for t in tables):
            raise UnrecognisedSchemaError(
                "Unrecognised database schema; restore a CAO backup (see docs/updating.md)"
            )
        return 0, False, None
    rows = connection.execute(
        "SELECT version, name, state, cao_version, backup_path "
        "FROM cao_schema_migrations ORDER BY version"
    ).fetchall()
    applied = _check_record_rows(rows)
    pending_backup = next((row[4] for row in rows if row[2] == "started"), None)
    if applied < HEAD and pending_backup is None and "cao_schema_migration_backups" in tables:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(cao_schema_migration_backups)")
        }
        if "change_counter" in columns:
            backup = connection.execute(
                "SELECT backup_path, change_counter FROM cao_schema_migration_backups "
                "WHERE target_version=? AND from_version<=?",
                (HEAD, applied),
            ).fetchone()
            if (
                backup
                and Path(backup[0]).is_file()
                and backup[1] == _change_counter(constants.DATABASE_FILE)
            ):
                pending_backup = backup[0]
    return applied, False, pending_backup


def _schema_read_error(error: sqlite3.DatabaseError, path: Path) -> SchemaError:
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    if code in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_ERROR):
        return UnrecognisedSchemaError(
            f"Cannot read CAO schema in {path}: {error}; restore a known-good "
            "backup (see docs/updating.md)"
        )
    return SchemaRetryableError(
        f"Cannot read CAO schema in {path}: {error}; retry when SQLite is available "
        "(see docs/updating.md)"
    )


def _classify_safe(connection: sqlite3.Connection, path: Path) -> tuple[int, bool, str | None]:
    try:
        return _classify(connection)
    except sqlite3.DatabaseError as error:
        raise _schema_read_error(error, path) from error
    except SchemaError as error:
        raise type(error)(f"{path}: {error}") from error


def check() -> None:
    """Read-only compatibility check before uvicorn owns the startup lifecycle."""
    path = constants.DATABASE_FILE
    if not path.exists():
        return
    with _migration_lock(path):
        try:
            with closing(
                sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            ) as connection:
                _classify_safe(connection, path)
        except SchemaRetryableError as error:
            if (
                getattr(error.__cause__, "sqlite_errorcode", 0) == sqlite3.SQLITE_READONLY_ROLLBACK
                or (getattr(error.__cause__, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_BUSY
            ):
                return
            raise
        except sqlite3.DatabaseError as error:
            if (
                getattr(error, "sqlite_errorcode", 0) == sqlite3.SQLITE_READONLY_ROLLBACK
                or (getattr(error, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_BUSY
            ):
                return
            raise _schema_read_error(error, path) from error


def migrate(*, caller: str = "cli") -> None:
    """Refuse incompatible files before running any legacy schema operation."""
    global _MIGRATION_ACTIVE
    path = constants.DATABASE_FILE
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _migration_lock(path) as lock_descriptor:
        try:
            connection = sqlite3.connect(path, isolation_level=None)
        except sqlite3.DatabaseError as error:
            raise _schema_read_error(error, path) from error
        with closing(connection), connection:
            current, fresh, pending_backup = _classify_safe(connection, path)
            steps = [step for step in MIGRATIONS if step.version > current]
            if caller != "server" and any(step.version > 1 for step in steps):
                _check_server()
            backup_path = pending_backup
            if not fresh and steps and backup_path is None:
                _lock_phase(lock_descriptor, "backing up")
                try:
                    backup_path = str(_backup(connection, path, current))
                except SchemaBackupError:
                    raise
                except Exception as error:
                    raise SchemaBackupError(f"Cannot back up database: {error}") from error
                counter = _change_counter(path)
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS cao_schema_migration_backups ("
                        "target_version INTEGER PRIMARY KEY, from_version INTEGER NOT NULL, "
                        "backup_path TEXT NOT NULL, change_counter INTEGER)"
                    )
                    columns = {
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(cao_schema_migration_backups)"
                        )
                    }
                    if "change_counter" not in columns:
                        connection.execute(
                            "ALTER TABLE cao_schema_migration_backups ADD COLUMN change_counter INTEGER"
                        )
                    connection.execute(
                        "INSERT OR REPLACE INTO cao_schema_migration_backups "
                        "(target_version, from_version, backup_path, change_counter) "
                        "VALUES (?, ?, ?, ?)",
                        (HEAD, current, backup_path, counter + 1),
                    )
                    connection.execute("COMMIT")
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
            connection.execute(CREATE_RECORD)
            for step in steps:
                _lock_phase(lock_descriptor, f"applying v{step.version}")
                try:
                    if step.transactional:
                        connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        "INSERT OR REPLACE INTO cao_schema_migrations "
                        "(version, name, state, cao_version, started_at, applied_at, backup_path) "
                        "VALUES (?, ?, 'started', ?, ?, NULL, ?)",
                        (step.version, step.name, _writer_version(), _now(), backup_path),
                    )
                    token = _RUNNING_SCHEMA_MIGRATION.set(True)
                    previous_owner = _MIGRATION_ACTIVE
                    _MIGRATION_ACTIVE = (os.getpid(), threading.get_ident())
                    try:
                        step.apply(connection)
                    finally:
                        _MIGRATION_ACTIVE = previous_owner
                        _RUNNING_SCHEMA_MIGRATION.reset(token)
                    connection.execute(
                        "UPDATE cao_schema_migrations SET state='applied', applied_at=? "
                        "WHERE version=?",
                        (_now(), step.version),
                    )
                    if (
                        step.version == HEAD
                        and backup_path is not None
                        and connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='cao_schema_migration_backups'"
                        ).fetchone()
                    ):
                        connection.execute(
                            "DELETE FROM cao_schema_migration_backups WHERE target_version=?",
                            (HEAD,),
                        )
                    if step.transactional:
                        connection.execute("COMMIT")
                except Exception as error:
                    if step.transactional and connection.in_transaction:
                        connection.execute("ROLLBACK")
                    cause = _sqlite_cause(error)
                    if cause is not None:
                        refusal = _schema_read_error(cause, path)
                        if isinstance(refusal, SchemaRetryableError):
                            if isinstance(error, LegacyMigratorError):
                                raise SchemaRetryableError(
                                    f"{refusal}; legacy step: {error}"
                                ) from cause
                            raise refusal from cause
                    raise MigrationFailedError(
                        f"Migration {step.version} ({step.name}) failed: {error}; "
                        f"restore {backup_path or 'a known-good backup'} "
                        f"(see docs/updating.md); database: {path}"
                    ) from error
            if HEAD == 1 and current == 1:
                try:
                    _apply_baseline(connection)
                except LegacyMigratorError as error:
                    cause = _sqlite_cause(error)
                    if cause is not None:
                        refusal = _schema_read_error(cause, path)
                        if isinstance(refusal, SchemaRetryableError):
                            raise SchemaRetryableError(
                                f"{refusal}; legacy step: {error}"
                            ) from cause
                    raise MigrationFailedError(
                        f"Legacy schema step failed: {error}; the failed step may be partly applied, "
                        "and earlier legacy steps of this start may already be committed. Retry; "
                        "if it fails again, reinstall the CAO 3.x release run before this one; "
                        "if this release applied the baseline, do not downgrade. Report this "
                        "(see docs/updating.md); "
                        f"database: {path}"
                    ) from error
                except Exception as error:
                    cause = _sqlite_cause(error)
                    if cause is not None:
                        refusal = _schema_read_error(cause, path)
                        if isinstance(refusal, SchemaRetryableError):
                            raise refusal from cause
                    raise MigrationFailedError(
                        f"Baseline verification failed: {error}; do not replace the current "
                        "database with an older backup. Retry, or reinstall the CAO 3.x release "
                        "run before this one; if this release applied the baseline, do not downgrade. "
                        f"Report this (see docs/updating.md); database: {path}"
                    ) from error
            from cli_agent_orchestrator.clients.database import _restrict_db_file_permissions

            _restrict_db_file_permissions()
