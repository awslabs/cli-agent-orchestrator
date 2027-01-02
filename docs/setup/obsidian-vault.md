---
feature: obsidian-vault
title: Set up an Obsidian vault for CAO memory
applies_to: cao memory vault status, scan, reconcile and migrate, plus the vault status API
user_steps: [4, 7]
consent_before: [2, 3, 4, 5, 7, 10]
touches: [project aliases in the CAO database, settings.json, settings backup, managed folder, CAO server, vault projection]
undo: false
---

# Set up an Obsidian vault for CAO memory as an agent-led runbook

Ask your agent to “connect this Obsidian vault to CAO memory” and follow along.

**Why a runbook**

- A vault mapping **replaces the native corpus** for its exact scope and scope
  ID. Even an empty or `index: false` mapping hides the native corpus while
  the mapping is active.
- Agent-scoped vault notes are available through explicit recall with a
  matching agent terminal. They are omitted from automatic injection and
  ordinary CLI recall without a resolvable terminal.
- `CAO_MEMORY_VAULT_ENABLED` can only disable file-defined vault settings.
- The scan quarantines hardlinked notes by default. A rename and edit between
  reconciliations can give a note a new identity unless it has a stable
  `cao.key`.

The [Obsidian vault reference](../obsidian-vault.md) covers the full configuration,
finding codes and recall behavior.

## Before you start

- Use macOS or Linux, a running CAO server and its matching CLI. A vault is an
  existing folder. Obsidian can stay closed.
- Use a vault that can be read by the server and review the mapped folders
  with the user. Indexed notes can enter agent context and go to a configured
  provider. The example turns off automatic injection for both mappings.
- The untouched repository demo yields three informational `link_dangling`
  rows from four deliberate cross-scope links. CAO resolves wikilinks
  within the same scope and scope ID by design and groups these findings by
  source note. Your own vault can show the same finding for links that work
  in Obsidian. The demo README's zero-finding baseline is incorrect. For
  this walkthrough, run `./vault-demo.sh up` in the demo's folder of a CAO
  git checkout, with `git`, `uv` and `sqlite3` on `PATH`. It writes seven
  Markdown files under `DemoVault` in
  `${CAO_VAULT_DEMO_DIR:-${TMPDIR:-/tmp}/cao-vault-demo}`, and stops if that
  demo directory already exists; then set `CAO_VAULT_DEMO_DIR` to a new path.
  Copy the `Notes` folder, with its six `.md` files, into the root of a
  disposable vault; step 4 adds the seventh, `CAO/Agent Notes.md`. Use a
  separate CAO home. The demo's `up` command already applies its own index.
  [Repository demo](../../examples/integrations/obsidian-vault-demo/README.md)
- The HTTP checks below use a local server with auth off. If auth is on, use
  the user's existing authenticated client for the same requests with read
  access and keep credentials out of the transcript.

### Rules for the agent

The operator is the person responsible for the server and its launch environment. The user is the person the agent works for. They may be the same person.

1. Stop at the first failed check and report the exact message. Resume from
   that check after the user has reviewed the fix.
2. Get the user's OK immediately before resolving a project ID in step 2.
   Also get their OK before backing up or writing settings, creating the
   managed folder, restarting, applying the projection, or undoing setup
   in steps 3, 4, 5, 7 and 10.
3. Hand steps 4 and 7 to the user and wait for confirmation. The commands in
   those steps affect the selected vault or CAO home.
4. Keep secret values out of commands and output. Report environment variable
   names only. Keep note bodies and unrelated settings out of the report.
5. Use the user's exact paths and scope identities. Ask one question at a time
   and keep the answers for the remaining checks.

## The steps at a glance

1. Choose the vault and mappings.
2. Identify the server and probe the build.
3. Record the native baseline and back up settings.
4. Have the user create or confirm the managed folder.
5. Configure the vault and restart.
6. Inspect status, scan and preview reconciliation.
7. Have the user apply reconciliation.
8. Verify recall against the stored projection.
9. Preview migration, if requested.
10. Undo, if needed.

## 1. Choose the vault and mappings

Ask in this order, skipping answers already provided.

1. Which existing absolute directory is the vault root?
2. What ID should CAO use for the vault? Use lowercase letters, digits and
   hyphens, beginning with a letter or digit, up to 32 characters.
3. Which vault-relative folder should CAO manage?
4. Which folder and memory scope should each mapping cover? Collect a project
   directory for each `project` mapping and the exact profile name for each
   `agent` mapping. Repeat for each mapping. Agree with the user which one
   contains the managed folder and is writable. Step 4 checks its path
   whether the folder already exists or will be created.
5. Which existing note with a known `cao.key` and scope should prove recall?
   If possible, also choose a native key in a global or project scope that
   will be mapped so you can check that it returns after undo.

Choose disjoint mapping folders and distinct `(scope, scope_id)` pairs. Use
relative POSIX paths without `..`. Omit `scope_id` for `global`. Use CAO's
resolved ID for `project` and the profile name for `agent`. Include only
folders the user approved for recall. Configure `inject` separately. The
demo uses `demo`, `Notes` for global and `CAO` for the writable project
mapping, with `vault-start-here` and `vault-agent-notes` as the recall keys.

In the agent's shell, set the agreed paths. Here and later, replace the
angle-bracket placeholders with the actual answers.

```bash
VAULT_ROOT='<absolute vault root>'
MANAGED_FOLDER='<relative managed folder>'
test -d "$VAULT_ROOT" && test -r "$VAULT_ROOT" && printf '%s\n' 'vault root readable'
```

**What you should see** is `vault root readable` and a mapping list the user
recognizes, with one writable folder containing the managed folder.

## 2. Identify the server and probe the build

Follow [Find the server's Python](snippets.md#find-the-servers-python).
Confirm that `cao config path` is the settings path for the CAO home the
operator uses to start that server. The CLI vault commands operate locally
against that home. Ask the operator to confirm the path if it is unclear.

```bash
cao config path
cao memory vault status --help
cao memory vault scan --help
cao memory vault reconcile --help
cao memory vault migrate --help
cao memory list --help
cao memory show --help
curl -fsS "http://127.0.0.1:${PORT}/settings/memory"
curl -fsS "http://127.0.0.1:${PORT}/memory/vault/status"
```

Check the agreed settings path and exit 0 from every help probe. Status and
reconcile include `--format`, scan includes `--dry-run`, reconcile and
migrate include `--apply`, and migrate, list and show include `--scope`. The
memory endpoint reports `"enabled":true` and `"settings_readable":true`. If
the vault endpoint reports `"configured":true`, stop and review the existing
mappings with the user. It returns `{"configured":false,"vaults":[]}` for a
first setup, but also for a disabled, invalid or unreadable `memory.vault`.
Run this read-only check of the same settings path to tell them apart. It
prints one word and no settings values.

```bash
SETTINGS="$(cao config path)" && "$CAO_PY" - "$SETTINGS" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
try:
    data = json.loads(path.read_text()) if path.exists() else {}
except (OSError, UnicodeDecodeError, ValueError):
    data = None
memory = data.get("memory", {}) if isinstance(data, dict) else None
if not isinstance(memory, dict):
    print("settings unreadable")
elif "vault" in memory:
    print("memory.vault present")
else:
    print("memory.vault absent")
PY
```

**What you should see** for a first setup is `"configured":false` and
`memory.vault absent`. If it prints `memory.vault present`, stop before
step 5. Show the user the existing object's vault IDs, roots, managed folders
and mapping folders and scopes, without other values, and ask whether to
keep, replace or repair it. If it prints `settings unreadable`, nothing, or
an error, stop and ask the user.

For each project mapping, explain that CAO's resolver can create or repoint
an alias for the working directory in the CAO database. Ask for the user's
OK immediately before this command. After they agree, run it from the
chosen project directory using the server's Python.

```bash
"$CAO_PY" -c 'from pathlib import Path; from cli_agent_orchestrator.services.memory_service import resolve_project_id; print(resolve_project_id(Path.cwd()))'
```

**What you should see** is the expected probe output and, for each project
mapping, a nonempty canonical project ID. Use that ID in step 5.

## 3. Record the native baseline and back up settings

For a mapped scope with an existing native note, record its key and scope.
For example, use the agreed global key and ask the server for its source.

These requests use global scope. For a project key, use
`?scope=project&scope_id=<resolved project ID>` instead of `?scope=global`
here and in the native-key checks of steps 8 and 10. It then prints
`<native key> project native`.

```bash
NATIVE_KEY='<existing native global memory key>'
curl -fsS "http://127.0.0.1:${PORT}/memory/${NATIVE_KEY}?scope=global" | "$CAO_PY" -c 'import json, sys; row = json.load(sys.stdin); print(row["key"], row["scope"], row["source_kind"])'
```

With the user's OK, follow [Back up settings.json](snippets.md#back-up-settingsjson).
Keep the printed backup or absence marker path and retain that file until
the user chooses to close the Undo window. If this scope starts empty,
record that baseline and proceed with the backup.

**What you should see** is `<native key> global native` for the global
baseline when one exists, followed by the settings path and the backup or
absence marker path described in the shared settings section.

## 4. Create or confirm the managed folder

Before handing the next block to the user, run this check. It validates the
path even if the managed folder already exists. If a check fails, stop and
agree on a real directory inside the vault.

```bash
check_managed_folder() {
  "$CAO_PY" - "$VAULT_ROOT" "$MANAGED_FOLDER" "$1" <<'PY'
import os
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve(strict=True)
if not root.is_dir():
    sys.exit("vault root must be a directory")
parts = sys.argv[2].split("/")
if any(part in ("", ".", "..") or "\\" in part for part in parts):
    sys.exit("managed folder must be a relative POSIX path")

path = root
for part in parts:
    path = path / part
    if path.is_symlink():
        sys.exit(f"managed folder contains a symlink: {path}")
    if path.exists() and not path.is_dir():
        sys.exit(f"managed folder component is not a directory: {path}")
if not path.resolve().is_relative_to(root):
    sys.exit("managed folder resolves outside the vault root")

if sys.argv[3] == "after":
    if not path.is_dir() or not os.access(path, os.W_OK | os.X_OK):
        sys.exit("managed folder is missing or unwritable")
    print("managed folder writable")
else:
    print("managed folder path checked")
PY
}
check_managed_folder before
```

Proceed when it prints `managed folder path checked`. Record the Python
path, vault root and managed folder for the postcheck.

> **User step.** With your OK, create the agreed folder in your own
> terminal. Set `VAULT_ROOT` and `MANAGED_FOLDER` to the answers from step 1
> in that terminal. If the directory already exists, confirm the exact
> directory CAO may manage. For the demo copy, copy `CAO/Agent Notes.md`
> from `DemoVault` into the managed folder after creating it.
> To prepare a zero-finding sample, make the demo's four cross-scope
> wikilinks plain text in the disposable copies. Remove the square brackets
> around `Managed Folder` and `Scopes` in `CAO/Agent Notes.md`, and around
> `Agent Notes` in both `Notes/Managed Folder.md` and `Notes/Wikilinks.md`.
> This removes four navigable Obsidian links and their backlinks from the
> walkthrough copy only. Keep the original demo vault for the graph
> demonstration.
>
> ```bash
> mkdir -p "$VAULT_ROOT/$MANAGED_FOLDER"
> ```

After confirmation, record whether the folder was created for this setup.
Run the postcheck in the same agent shell as the first block. If you resume
in a fresh shell, restore the recorded `CAO_PY`, `VAULT_ROOT`, and
`MANAGED_FOLDER` values and rerun the first block there before the postcheck.

```bash
check_managed_folder after
```

**What you should see** is `managed folder writable` for the agreed real
directory. Confirm the server runs as an account that can write there.

## 5. Configure the vault and restart

Write `memory.vault` only if step 2 printed `memory.vault absent` or the
user chose there to replace or repair the existing object, which the step 3
backup keeps. Show the proposed `memory.vault` object and review the scope replacement
with the user. With their OK, merge the object into the `settings.json` file
backed up in step 3. Preserve existing keys outside `memory.vault`. This
example uses the demo mappings. Replace the root and project ID with the
actual values and adapt the mappings to the agreements from step 1.

```json
{
  "memory": {
    "vault": {
      "enabled": true,
      "max_recall_body_chars": 1000,
      "vaults": [
        {
          "id": "demo",
          "root": "<absolute vault root>",
          "managed_folder": "CAO",
          "max_note_bytes": 262144,
          "max_notes": 20000,
          "max_frontmatter_bytes": 16384,
          "mappings": [
            {"folder": "Notes", "scope": "global", "index": true, "inject": false},
            {"folder": "CAO", "scope": "project", "scope_id": "<resolved project ID>", "index": true, "inject": false, "writable": true}
          ]
        }
      ]
    }
  }
}
```

The root must be an existing absolute directory outside CAO's home and
other protected paths. The single writable mapping needs `index: true`.
The example sets the explicit recall limit to the injection scope budget
and uses the default [scan bounds](../obsidian-vault.md#scan-selection-and-bounds).
Both mappings set `inject: false`, so the 1000 cap only clips explicit recall:
a longer note body comes back cut, ending in `[Content truncated for recall]`.
It also avoids the warning CAO logs for a cap above 1000. The default,
4096, still cuts a body longer than 4096 characters and logs that warning.
If full bodies matter, set a higher cap, up to the limit of 65536. It logs
the warning too, and a body longer than the cap is still cut.

Follow [Restart the server and wait for health](snippets.md#restart-the-server-and-wait-for-health)
and present the exact stop and start actions when asking for the user's OK.
Check what the restarted server sees.

```bash
curl -fsS "http://127.0.0.1:${PORT}/settings/memory"
curl -fsS "http://127.0.0.1:${PORT}/memory/vault/status"
```

**What you should see** is `server answers`, then `"enabled":true`,
`"settings_readable":true` and, in the second response, `"configured":true`
with your `vault_id` (`"demo"` in the example). If the CLI and server
disagree in the next step, verify their CAO homes and startup settings with
the operator, including `CAO_MEMORY_VAULT_ENABLED`.

## 6. Inspect, scan and preview

```bash
cao memory vault status
cao memory vault scan
cao memory vault reconcile
cao memory vault status
```

**What you should see** for the fresh demo projection is `vault_id: demo`
and `finding_counts: -`. Scan prints
`Scanned 7 note(s); 5466 bytes (limit 67108864).` and
`indexed: Notes/Start Here.md`. The preview's
key lines are `indexed: 7`, `quarantined: 0`, `skipped: 0` and
`findings: 0`. The second status still shows `status_counts: -` for an
empty projection. For a real vault, compare the counts with the approved
folders and review any nonzero findings before asking the user to apply.

Scan is read-only and shows each path and its state, including quarantined
paths. The dry run reports the total number of proposed findings. Status
lists codes and counts from the last applied projection. A note with an
informational link finding can still show `indexed:` in the scan.

For a nonzero preview, inspect the reported paths and suspected wikilinks
without changing the vault. Locate each suspected target in the vault and
compare the source and target folders against the mapping list from step 1.
The link resolver can use an indexed target in the same scope and scope ID.
If a target was meant to be in that mapping, correct a misspelling or add
the missing note with the user's OK, then repeat the preview. Preserve
deliberate cross-scope links if the user accepts the informational finding.
If you cannot account for the proposed total, stop before step 7. Agree
with the user on a disposable vault copy and separate CAO home where they
can apply reconciliation and inspect the resulting codes with
`cao memory vault status`. Return to the selected vault once the findings
are understood.

## 7. Apply reconciliation

> **User step.** In the same CAO home, review the mapping list and step 6's
> counts and the findings explained in that step. If you approve, run this
> in your own terminal. Keep the vault unchanged between preview and apply.
>
> ```bash
> cao memory vault reconcile --apply
> ```

After confirmation, read the local projection.

```bash
cao memory vault status
```

**What you should see** in the demo is `indexed: 7` and `findings: 0` in
the apply report, then `status_counts: indexed=7` and `finding_counts: -`
in status. The apply and preview use the same summary fields. Status after
the apply is the evidence that the projection changed.

## 8. Verify recall against the projection

Use the key and scope chosen in step 1. The demo checks a global note in the
local CLI and through the server. The pipeline prints only three metadata
fields. Use the same CAO home for both checks. Replace the demo key and scope
when checking another vault.

```bash
cao memory list --scope global
VAULT_KEY='vault-start-here'
curl -fsS "http://127.0.0.1:${PORT}/memory/${VAULT_KEY}?scope=global" | "$CAO_PY" -c 'import json, sys; row = json.load(sys.stdin); print(row["key"], row["scope"], row["source_kind"])'
```

From the project directory used for step 2, also run:

```bash
cao memory list --scope project
```

If you recorded a native key, check only its HTTP status while the
mapping is active.

```bash
NATIVE_HTTP_STATUS="$(curl -sS -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:${PORT}/memory/${NATIVE_KEY}?scope=global")" &&
  printf '%s\n' "$NATIVE_HTTP_STATUS" && test "$NATIVE_HTTP_STATUS" = 404
```

Expect `404` and exit 0. For any other status or a request error, stop and
check that the server and CLI use the same CAO home and mapping.

If you mapped agent notes, check from a plain CLI without a resolvable agent
terminal.

```bash
cao memory list --scope agent
```

For an agent mapping, use the running mapped profile's `memory_recall`
with `scope: "agent"`, `detail: "full"` and a phrase from the agreed note. The
result must include that key and `source_kind: vault`. If using MCP after the restart,
follow [Reconnect your MCP connection](snippets.md#reconnect-your-mcp-connection).
For a real project note use the project scope and the resolved scope ID in
the server request (`scope=project&scope_id=<resolved ID>`).

**What you should see** in the demo is `vault-start-here` with scope
`global` in the CLI list and `vault-start-here global vault` from the API.
The project list includes `vault-agent-notes` with scope `project`.
An ordinary CLI without a resolvable terminal prints `No memories found.`
for `cao memory list --scope agent` when only vault agent notes are present.
The native-key check prints only `404` while that scope is vault-mapped.

## 9. Preview migration, if requested

Preview only after confirming the scope and its writable mapping. From the
demo project directory, run the first command. For a writable global
mapping, use the second instead. Pass `--scope-id` for an explicit project
or agent identity.

```bash
cao memory vault migrate --scope project
cao memory vault migrate --scope global
```

Review `planned`, `failed`, `errors`, `skipped_vault_authoritative`,
`lossy_fields` and `source_kept` (notes that `--delete-source` would not move)
with the user
before considering a migration. Applying migration writes managed files and
receipts and makes retained native copies dormant. If the user wants that
separate operation, use the
[migration and receipt rollback procedure](../obsidian-vault.md#receipt-scoped-rollback).
The setup here ends with the preview.

**What you should see** is `dry_run: True` and `migrated: 0` for the
writable scope. A read-only global mapping gives
`Error: scope 'global' vault mapping is not writable`.

## 10. Undo

Get the user's approval for the exact stop and start actions in the
[shared restart plan](snippets.md#restart-the-server-and-wait-for-health) before
stopping the server. Follow [settings Undo](snippets.md#back-up-settingsjson) with
the backup or marker path saved in step 3, then use the approved start action
and check health. If settings changed since step 5, review those changes with
the user before whole-file Undo.
Any project alias created or repointed in step 2 stays in the
CAO database after restoring settings.
Remove the managed directory
with `rmdir` only if step 4 created it, it is empty and the user wants it
removed. Preserve any notes the user wants to keep. The derived vault
projection can remain in the database after disabling the mapping. Its
rows do not serve vault recall while the mapping is disabled.

```bash
curl -fsS "http://127.0.0.1:${PORT}/settings/memory"
curl -fsS "http://127.0.0.1:${PORT}/memory/vault/status"
curl -fsS "http://127.0.0.1:${PORT}/memory/${NATIVE_KEY}?scope=global" | "$CAO_PY" -c 'import json, sys; row = json.load(sys.stdin); print(row["key"], row["scope"], row["source_kind"])'
```

Repeat the native-key check only if you recorded that baseline. If the
user applied migration separately, use its receipt rollback procedure.
Restoring settings alone leaves a migrated native copy dormant.

**What you should see** is `server answers`,
`{"configured":false,"vaults":[]}` and, when a global native key was
recorded, `<native key> global native`. A local `cao memory vault status` check now returns
`Error: memory vault is disabled by configuration` for the original
unconfigured home.

## Symptom → fix

| What you see | What to check or change |
| --- | --- |
| `Error: memory vault is disabled by configuration` | Check the file's `memory.vault.enabled`, the CLI and server homes, and whether the disable-only `CAO_MEMORY_VAULT_ENABLED` override applies. |
| CLI error begins `Error: vault configuration unavailable: ` and includes `managed_folder must lie inside exactly one writable mapping` or `mappings must not resolve to the same (scope, scope_id)` | Correct the folder coverage or duplicate identity in step 5, then repeat step 6. |
| `warning: project scope_id '<id>' is not a known project id or alias` or `warning: project scope_id '<id>' is a cwd-hash alias and may change after a folder rename` | Verify the exact identity against the resolver in step 2. For a project with no override or remote, the cwd hash can change with the directory name. |
| `warning: agent-scoped mapping '<folder>' is recall-only and is not injected in this release` | Test explicit recall from a CAO terminal on that profile. |
| `max_recall_body_chars=4096 exceeds the injection scope budget 1000; the injection renderer requires its own lower cap` | The configured recall cap exceeds the injection scope cap. Confirm both budgets. The example explicitly sets the recall cap to 1000. |
| `quarantined: <path>` in scan and `hardlink_refused` in persisted `finding_counts` | Replace the hardlink with an independent copy after the user's OK, then scan and reconcile again. |
| `rename_with_edit_unresolved` or `rename_ambiguous` | Review the prior identity. Give the note a stable `cao.key` before a future rename and edit. |
| `link_dangling` | CAO can report this informational finding when an indexed note links to a missing target or to an existing note in another scope or scope ID. Fix an incorrect or missing same-scope target if that link was intended, then preview again. Preserve deliberate Obsidian links across scopes if the user accepts the finding. |
| `mapping_folder_missing`, `mapping_folder_unreadable`, `invalid_cao_block`, `key_collision`, `secret_detected`, or `symlink_refused` | Check folder paths and permissions, note metadata, duplicate keys, and credential-shaped content. See the [finding code reference](../issues/644-obsidian-vault-knowledge-source/adr-004-supported-markdown-boundary.md#the-boundary-table). |

## FAQ

**Does Obsidian need to run?** CAO scans the folder directly. Repeat the
preview and user-approved reconciliation after edits that affect the index.

**Can I keep both corpora visible in one scope?** A configured mapping owns
its scope and ID. Remove or disable that mapping to make the retained native
copies eligible again, subject to any migration receipts.

## Report to the user

Report the vault ID, mapped folders and scopes, whether any native corpus is
now hidden, the scan and apply counts, the recall key and source, any
migration preview, and the backup or marker path printed in step 3 to retain
until the user closes the Undo window.
