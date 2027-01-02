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

Restart any running `cao-server` so it picks up the new version:

```bash
cao update
# then restart your server, e.g.
cao-server
```

### Go back after upgrading to version 2

CAO 3.0 upgrades the local database to schema version 2. CAO 2.x can't use that
file, so `cao-server`, `cao init`, `cao schedule`, `cao task`, `cao decisions list` and
`cao decisions purge` stop and don't change its data. Other commands don't check
this: `cao memory store`, for example, still saves to the file. Install CAO 3.0
again, or restore the backup from before the upgrade:

1. Stop the server and all CAO processes that use the database.
2. Find the backup in `CAO_HOME_DIR/db/backups/` (by default
   `~/.aws/cli-agent-orchestrator/db/backups/`). Its name contains `v0-to-v2` or
   `v1-to-v2` and the time of the upgrade. It lacks everything written after that time.
3. Move `CAO_HOME_DIR/db/cli-agent-orchestrator.db` and any matching `-journal`,
   `-wal` and `-shm` files to a safe place.
4. Copy the backup to `CAO_HOME_DIR/db/cli-agent-orchestrator.db` and start CAO 2.x.
