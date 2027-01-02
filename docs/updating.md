# Updating CAO

`cao update` upgrades CAO in place. It reads uv's install receipt
(`<uv tool dir>/cli-agent-orchestrator/uv-receipt.toml`) to detect **how CAO was
installed**, then runs the uv command that actually advances that kind of
install — because a single command (`uv tool upgrade`) does *not* correctly
update every install source.

```bash
cao update
```

## Why the command is source-aware

CAO is installed as a [uv tool](https://docs.astral.sh/uv/concepts/tools/), and
uv records the original install source in the receipt. Different sources need
different upgrade actions:

| Installed via | Receipt shape | `cao update` runs | Why |
|---|---|---|---|
| `uv tool install git+…@main` (recommended) | `git = "…?rev=main"` | `uv tool upgrade cli-agent-orchestrator --reinstall` | uv reuses the receipt, including the Git ref and any `--with` requirements. `--reinstall` refreshes moving refs such as `@main`, while an explicit commit remains pinned. |
| `uv tool install cli-agent-orchestrator` | `{ name = "…" }` | `uv tool upgrade cli-agent-orchestrator` | Re-resolves to the latest published release. |
| `uv tool install 'cli-agent-orchestrator==X.Y.Z'` (or any constraint: `<`, `~=`, …) | `specifier = "…"` | `uv tool install 'cli-agent-orchestrator[<extras>]@latest' --upgrade --with …` | **Any version constraint** can hold the install below the latest release, making `uv tool upgrade` a no-op that still reports success; `@latest` unpins to the newest release. That command writes a new receipt from its own arguments, so CAO's extras and every other recorded requirement are passed back. If one can't be (a git, URL, editable or marker entry, a wheel or directory that no longer exists, or index settings under `[tool.options]` while anything else is carried, since a carried package and its dependencies would be resolved without them), `cao update` exits non-zero before uv runs and prints the receipt path with a command to finish by hand. For an editable or pinned git entry that command is already in the form uv needs (`--with-editable`, `git+<url>@<ref>`, with a branch such as `feature/x` written `feature%2Fx` as uv records it). An editable checkout that no longer exists is named and left as a placeholder. A wheel or directory goes back as `<name> @ <path>`, so uv refuses one that now holds a different project. |
| `uv tool install .` (local clone) | `directory = "/path"` | *(nothing — prints guidance)* | A local source tree has no remote to advance. `cao update` tells you to update the source and reinstall. |
| `uv tool install ./dist/x.whl` | `path = "/path/x.whl"` | *(nothing — prints guidance)* | A built wheel is a frozen artifact. `cao update` tells you to rebuild and reinstall. |
| `uv tool install --editable .` | `editable = "/path"` | *(nothing — prints guidance)* | An editable clone has no remote to advance. `cao update` tells you to update the source and reinstall **with `--editable`** to preserve the editable install. |

For local installs, `cao update` exits non-zero and tells you to update the
source (or rebuild a wheel) before reinstalling. The reinstall hint carries
CAO's own recorded extras on the local source and other recorded requirements
as `--with` arguments. If an extra requirement or index setting cannot be
reconstructed safely, the refusal names the receipt and prints a command to
finish by hand, sometimes with `<...>` placeholders. If CAO's own requirement
contains an unsupported key (such as `marker`) or malformed extras, it names
the key and receipt but prints no reinstall command. The same applies if the
receipt disappears or becomes unreadable between source detection and the
reinstall hint. In every refusal, the update/rebuild step and, for a local
checkout, the `git pull` suggestion remain visible. A receipt unreadable at
source detection instead falls back to the registry upgrade below. For a
directory with no extras:

```text
update the local source, then reinstall: uv tool install /path --reinstall
(for a git checkout, first run: git -C /path pull)
```

## Requirements and fallbacks

- **uv must be on `PATH`.** `cao update` upgrades the uv tool install; it does
  not manage a `pip install`. If uv is absent, it says so and points you at
  [uv's install docs](https://docs.astral.sh/uv/).
- **CAO must have been installed as a uv tool.** If it wasn't, `uv` reports the
  install is unknown and `cao update` surfaces that with a non-zero exit —
  update it with the package manager you actually used.
- **A missing, unreadable, or malformed receipt** degrades safely to
  `uv tool upgrade cli-agent-orchestrator` rather than raising a parser
  traceback. (For a *malformed* receipt, `uv tool upgrade` may then reject it
  and exit non-zero with its own message — e.g. "missing a valid receipt" — but
  `cao update` never crashes with a Python traceback.)

## After updating

### Database upgrades, backups and recovery

On startup, CAO checks its numbered schema-migration record before modifying
the database. An unrecorded existing database is backed up before the 2.5
baseline is verified and stamped; future pending upgrades are backed up before
their first migration. Backups are consistent SQLite snapshots in
`CAO_HOME_DIR/db/backups/`, with no automatic rotation. CAO refuses an upgrade
if it cannot make and verify a backup. The [version 2 space check](#first-start-with-database-schema-version-2)
applies to both migration steps and covers temporary files. A live file copy can omit
transactions or WAL data.

Other database-writing entry points check the record before writing, including
the CLI, gateway and local memory paths. After a newer binary upgrades the
database, older CAO 3.x processes refuse guarded writers and ORM database
connections, not every read-only command. `cao schedule` and the `cao decisions`
`list` and `purge` commands refuse, as do workflow journal writes; read-only
`cao decisions status` still reports. Older `cao-server` processes return HTTP
503 with restart advice in `detail` for a schema refusal on `GET /sessions`,
`GET /sessions/{name}`, `GET /sessions/{name}/terminals`,
`GET /terminals/{id}`, `GET /terminals/{id}/working-directory`,
`GET /terminals/{id}/output`, `GET /terminals/{id}/output/range` and
`GET /terminals/{id}/siblings`.
The shared runner-error handling also returns 503 on schema refusal for
`POST /sessions`, `DELETE /sessions/{name}`, both terminal-creation routes under
`/sessions/{name}/terminals`, terminal input, key, exit, run-step and deletion,
inbox-message creation, and flow runs. Other broad-catch routes, including
`GET /terminals/{id}/inbox/messages`,
still return 500 with the same restart advice in `detail`; they are not the
session and terminal status/output paths polled by the CLI, MCP dashboard and
web UI. A schema refusal never means the database write succeeded. Examples of affected
memory commands include
`cao memory list`, `cao memory show`, `cao memory export`, `cao memory lint`,
`cao memory vault status` and `cao memory relationships list` or `inspect`.
Agents' long-lived MCP servers also refuse `memory_recall` when it
accesses the database. A migration still in progress instead says "retry when
it finishes". Restart CAO processes and restart agent sessions to restart
their MCP servers after upgrading CAO. An in-flight
write can still pass its check immediately before another process commits a
new schema version; the guard does not make a check and subsequent write atomic.

Use `cao db status` to inspect the database without creating it, taking the
migration lock or running an upgrade. It shows the schema classification,
recorded migration history, this binary's HEAD and pending steps, the last
recorded server and migration lock holders, and snapshot sizes. Lock-file
records may be stale even when their PID is alive; PID liveness does not prove
the lock is held. A missing database reports
`no database yet`. For machine-readable output, `cao db status --json` returns:

| Field | Type | Meaning |
| --- | --- | --- |
| `path` | string | Database file path. |
| `classification` | string | Schema or diagnostic state (values below). |
| `records` | array of objects | Migration records with `version`, `name`, `state`, `cao_version`, `started_at`, `applied_at`, and `backup_path`. |
| `head` | integer | Latest migration version known to this binary. |
| `pending` | array of objects | Pending steps with `version` and `name`. |
| `server_lock_holder` | object or null | Last recorded server holder: `pid`, `port`, `started_at`, `version`. |
| `server_lock_alive` | boolean or null | Recorded server PID liveness, or null when unknown. |
| `migration_lock_holder` | string or null | Last recorded migration lock-file text. |
| `migration_lock_alive` | boolean or null | Recorded migration PID liveness, or null when unknown. |
| `backups` | array of objects | Snapshots newest first, then ignored entries; each has `path`, `size` (bytes), `mtime_ns`, `snapshot` (boolean), and `timestamp` (string or null). |
| `error` | string or null | Diagnostic error, if any. |

`classification` values:

- `no database yet`: database file is missing.
- `fresh`: database has no schema yet.
- `legacy`: recognised schema without a migration record.
- `vN`: recorded migration version N.
- `too new`: the migration version is newer than this binary, an unknown step name
  is recorded, or migration history has a gap.
- `foreign`: unrecognised schema or malformed migration records, including a
  file that is not a SQLite database and SQLite schema corruption.
- `unreadable`: a database read failed with retryable SQLite errors, or the
  database file could not be opened; retry when SQLite becomes available.
- `interrupted (rerunnable: the next start re-runs it)`: a started step can be retried.
- `interrupted (not rerunnable: restore from the backup)`: restore is required.

This is diagnostic output, not a compatibility check:
even an incompatible schema is reported rather than upgraded or refused.

Use `cao db backups` to list CAO snapshots newest first by the timestamp in
their filenames; other files are shown as ignored and never count toward
retention. `cao db backups --keep 3`
previews retention without deleting anything; add `--apply` to delete eligible
older snapshots under the migration lock. At least one snapshot must be kept.
Previewing or applying retention requires an existing database with at least one
migration record so CAO can protect referenced backups. Without either, the
preview refuses to show a deletion plan; restore the database before using `--apply`.
Backups named by a `started` migration or by the migration-backup record are
always retained. Symlinks and files outside `db/backups/` are never deleted.
Before unlinking, CAO opens a snapshot without following symlinks and checks
its identity, size and modification time while holding the directory and file
descriptors. POSIX unlinks by filename, so another process with write access
to `db/backups/` can still replace that name between the final check and
unlink. Do not modify that directory concurrently with `--apply`.
Without an explicit `--keep`, all snapshots remain; CAO never prunes them
automatically.

If startup refuses a newer, unknown or interrupted non-rerunnable migration, stop **every**
CAO process first. Move `CAO_HOME_DIR/db/cli-agent-orchestrator.db` and any
matching `-journal`, `-wal` and `-shm` files aside, then copy the indicated backup into
the original database path and reinstall the older CAO release that wrote it.
Inspect the recorded `cao_version` and the error's backup path before choosing
the release. Do not open a migrated database with an older CAO binary; it is
unsupported. A CLI process cannot apply a post-baseline upgrade while the
server is running: restart `cao-server` to let it complete the upgrade.

If a numbered migration stops because SQLite ran out of space, free space and
retry the upgrade. SQLite can use temporary files on a different filesystem
from the database and its backup. For memory exhaustion, free memory before
retrying. If SQLite cannot open or write the database, correct its access or
permissions first. Retry messages include the SQLite error name when available.
If the upgrade to version 1 (the 2.5 baseline) fails, fix the reported problem and
retry first. If retrying fails, stop all CAO processes and report the error.
Keep the current database and its journal files. If you need to return to the
previous release, follow the restore steps above with the pre-upgrade backup in
`CAO_HOME_DIR/db/backups/`. Match the UTC timestamp in the error to the filename
or check the recorded backup path with `cao db status`.
The backup lacks everything written after it.

If a legacy schema step fails on a routine restart after the baseline was
already applied, the failed step may be partly applied, and earlier legacy steps
of this start may already be committed. The refusal names the failing step,
for example `_migrate_memory_indexes`; include that name when you report the
failure. Retry after resolving temporary SQLite problems; if it fails again,
reinstall the CAO 3.x release run before this one; if this release applied the
baseline, do not downgrade. Report the failure. The recorded `cao_version` in
`cao_schema_migrations` names the release that applied the numbered baseline
migration, not necessarily the most recent release that started the database.
**Do not restore an older backup for this case**: it predates successful writes
to the current database.
If baseline verification finds a missing required column or index on a routine
restart, do not replace the database with an older backup either: report the
schema gap and preserve the current database for diagnosis.

If backup integrity verification fails, keep the original database and its
sidecars untouched until every CAO process has stopped. Copy the damaged database
to a separate location together with any matching `-journal`, `-wal` and `-shm`
files, and recover into a **new** database file, never over the
original or a backup:

```bash
sqlite3 damaged-copy.db '.recover' | sqlite3 recovered.db
sqlite3 recovered.db 'PRAGMA integrity_check;'
```

Review the recovered data before replacing the original database; move its
`-journal`, `-wal` and `-shm` sidecars aside first.

## Restarting the server

### First start with database schema version 2

Before the first start, stop the server and every older CAO process that uses its
database, including CLI jobs. Start the new server. The first start takes longer
because CAO backs up an existing database in `db/backups/` and upgrades it to
version 2. The database path, files and settings stay the same. This release
supports local use only.
If `db/backups/` is a symbolic link, replace the link with a real folder, then start again.

Have six times the database size free if the database, backup and SQLite temp
files share a volume. If SQLite temporary files are on a separate volume, have
four times the size free there and twice the size free for the database. The volume containing
`db/backups/` also needs space for one copy of the database.
If the database and SQLite temporary files share a volume, allow five times the
size for them together plus the space for the backup. If SQLite cannot find a
usable temporary directory, set `SQLITE_TMPDIR` to one and retry.
If the version 2 transaction fails, correct the reported problem and retry the
current database. An interrupted transaction is rolled back by SQLite.

### Go back after upgrading to version 2

1. Stop the server and all CAO processes that use the database.
2. With the new CLI, use `cao db status` and `cao db backups` to find the snapshot
   from before the upgrade. `cao db status` shows the recorded backup path
   next to the migration version. A `v0-to-v2` snapshot is for CAO 2.7 or
   earlier. A `v1-to-v2` snapshot is for a CAO 3.0 beta. The snapshot contains
   data only up to its timestamp.
3. Move `CAO_HOME_DIR/db/cli-agent-orchestrator.db` and any matching `-journal`,
   `-wal` and `-shm` files to a safe location. Copy the chosen snapshot to
   `CAO_HOME_DIR/db/cli-agent-orchestrator.db`. Keep the snapshot and moved files.
4. Reinstall and start the matching older release after the copy is in place.
   Keep older releases away from the version 2 file.

### Version 2 database changed by an older CAO

CAO 2.7.0, 2.6.0 and 2.4.1 can open a version 2 database and remove ownership
columns from `memory_metadata` or `project_aliases`. CAO 2.7.0 also empties the
project alias cache. New tasks, events, and plan requests then fail in 2.7.0.

If startup names a version 2 file and missing columns or tables, stop any older
CAO processes using that file. The current release stops before startup repairs.
Keep the current database and its journal files. They hold writes made after
the upgrade backup. Do not restore that backup over the current database.
Report the startup error to the CAO maintainers for repair guidance.

### Normal restart

Restart any running `cao-server` so it picks up the new version:

```bash
cao update
# then restart your server, e.g.
cao-server
```
