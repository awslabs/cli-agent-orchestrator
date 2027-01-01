# Updating CAO

## What exists

`cao update` reads uv's tool receipt to choose an upgrade or print local-install
reinstallation guidance. Local guidance carries recorded `--with` requirements;
if their source cannot be reconstructed, it names the receipt instead of
silently dropping extras. See [updating](../updating.md).

On startup, numbered database upgrades name SQLite errors when available.
They give specific steps for disk space, memory exhaustion, and database access
failures. See [database recovery](../updating.md#database-upgrades-backups-and-recovery).

The first start with schema version 2 checks space for SQLite temporary files,
backs up an existing database, and upgrades it for local use. To go back, stop
CAO and restore the matching snapshot before opening it with an older release.
Backup listings show a new snapshot only after its integrity check succeeds.
Follow the [restore steps](../updating.md#go-back-after-upgrading-to-version-2).

## How a user reaches it

Run `cao update` from a uv tool install. A local directory, wheel or editable
source prints guidance rather than changing the installed tool.

## How to drive it

Do not upgrade the installed tool just to check this path. Run the mocked
receipt cases instead:

```bash
uv run pytest test/cli/commands/test_update_cmd.py -k local_hint_ -q -p no:cacheprovider --no-cov
```

Output: `6 passed, 77 deselected` (the tests mock uv subprocess execution).

## What usually lies

- A local-install hint can look copyable while dropping deciders: the
  `--with` values must be reconstructed from `[tool].requirements`
  (`src/cli_agent_orchestrator/cli/commands/update.py`, `_unpin_args`).
- A recorded git `?rev=` is not a source to paste into uv: the hand-finish
  form uses `git+<url>@<ref>` (`_hand_finish_args` in the same module).
