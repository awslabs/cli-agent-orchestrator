# Memory and graph

The code citations in this partial entry were checked against commit
`ce854a8b3fb06bc8dc8ff7e7bbb11073c22df895`. The `memory_service.py`, `server.py`,
`settings_service.py` and `docs/memory.md` citations were also checked against
`fbeda2b864483a4b45ae956b1eb91dc3fe84186e`. The citations for note kinds,
approved ruling pins and state notes (such as `CuratorStateSource`) refer to
pull request #1640. The main drive step covers native notes. Relationship
editing and vault operations have separate workflows.

## What exists

Native notes are Markdown topics; SQLite mirrors lookup metadata and provenance. Each native topic may carry `kind=fact|ruling|state` on a separate line below its original header. Unset and vault notes have no kind. A state note remains recallable but never enters a startup block. Related notes have scoped graph edges.
Native-to-vault migration refuses the entire scope before writing if any native note has `kind=state`. Follow [the native removal steps](../memory.md#removing-state-notes-before-vault-migration) before retrying. Other kinds are reported as lossy on migration.

The deterministic dream stages selected native memory scopes outside the wiki
tree, tests typed reversible changes against recall, and never changes the source.
The bundled workflow that applies these changes automatically with undo is not
yet available.

Scoped wiki notes are stored by `MemoryService.store` in
`src/cli_agent_orchestrator/services/memory_service.py`.
At startup, `cleanup_expired_memories` skips busy notes and checks each
expired note's index entry again under its write lock. This preserves saves
that completed after the initial scan. A missing session directory can be
recreated with just a lock file to serialize metadata cleanup with writers.
The sweep and the expiry report use the same project and session IDs
(`src/cli_agent_orchestrator/services/cleanup_service.py`).
With entity indexing enabled, host aliases mention a canonical host when the
alias name appears in note body text, not just its header tags or title;
`memory_map` exposes the caller-visible entity mentions.
Script workflows resolve root-project and global memory at admission; their run row stores a digest,
and the first agent terminal persists the bounded, redacted manifest block before injection
(`src/cli_agent_orchestrator/services/frozen_run_memory.py`).
Opt-in `memory.receipt.enabled` persists content-free, per-worker write events;
the local handoff result and the existing assign supervisor reply show
delegation-fenced writes (`record_event` in `src/cli_agent_orchestrator/services/memory_write_receipt.py`).
Elastic and remote-owner results instead report `memory_receipt_unavailable`.
If an index update or receipt insert fails after a durable note write, a failure
marker, when it can be persisted, causes later local receipt reads to report
unavailable rather than no writes.

Opt-in `memory.usage_receipt.enabled` records what `memory_recall` returns to
agents and which notes they open with `memory_get`
(`src/cli_agent_orchestrator/services/memory_usage_receipt.py`).
`cao memory doctor` shows the figures with `--check recall` and `--check usage`,
and forgetting a note removes its name from the receipts.
See [usage receipts](../memory.md#usage-receipts).

## How a user reaches it

Use MCP `memory_store` and `memory_recall`, or the local `cao memory store` command. `memory.injection.mode=v2` enables task-ranked startup notes. In v2, eligible global `kind=ruling` notes listed in `memory.injection.note_rulings` are pinned after `memory.injection.pinned_rules` in the same six-rule slot. The approval list defaults to empty.

Set `memory.state.replace=true` to keep one visible current entry on native state saves. The store reply carries a `memory_restore` call. The same file holds the archive and grows with each save.

Use the `memory.store_scope_feedback.enabled` setting (default `false`) for opt-in
store replies showing the note's audience and a non-blocking project-scope hint.
Use `project` for facts about one repository; `global` for facts true in every
project. The existing MCP reply is unchanged when the setting is off.
With `memory.store_similar.enabled` (default `false`), the reply to a new note
lists up to three similar notes of its scope (`find_similar` in
`src/cli_agent_orchestrator/services/memory_similar.py`).

To keep notes in an Obsidian vault, run `cao memory vault init ROOT
--map 'Folder:scope' --managed FOLDER`. It builds and saves the
[`memory.vault`](../obsidian-vault.md#configure-a-vault) object, deriving a
project mapping's `scope_id` from the current directory or `--project-dir`.
An already-configured vault is only replaced with `--force`. Alternatives:
set the whole object with `cao config set memory.vault '<json object>'`
(subkeys are rejected), or edit it in `settings.json`. After any of these,
run `cao memory vault status` to check the configuration.

Run `cao memory dream --scope global|project --dry-run`; choose a separate
scratch directory with `--staging-root` when testing. There is no apply mode.

To see content-free write receipts, set `memory.receipt.enabled` to `true`
before delegating; it defaults to `false` and does not grant memory write tools.

Forgetting a key when its project memory directory does not exist returns `absent` without creating the directory or a topic lock file. If the directory already exists, the forget creates the topic lock file even for a missing key.

## How to drive it

Use an isolated CAO home (see [feature-map setup](README.md#conventions)) with initialized storage. Run `cao memory store 'Ship after review' --scope global --key release-check --kind ruling`, then `cao memory show release-check --scope global | sed -n '1,5p'`. A scratch-home run prints:

```text
Stored global/release-check
Key:     release-check
Scope:   global
Type:    project
Kind:    ruling
Tags:    (none)
```

The first line is the store command's output; the remaining lines are the show command's output. Store `--kind state` under another key and verify `show` still returns it but the next first-message block does not. Set `memory.injection.mode=v2` and list `release-check` under `memory.injection.note_rulings`, start a fresh terminal, and verify the global ruling appears under Standing rules; the state note must not appear. An update now needs `cao memory store … --approved-rule`; a listed ruling must fit on one line and at most 300 normalized characters, or the store refuses it. Older unfitting rulings are skipped with a warning rather than partially pinned. An agent with shell access can invoke the flag, so it is not an OS boundary. Remove the key from `memory.injection.note_rulings` to unpin it.

Run `uv run pytest test/services/test_memory_service.py -k TestCleanupConcurrency`.
Check that cleanup preserves a concurrent save, skips a locked note and removes
an unchanged expired note after the writer releases the lock.
Run `uv run pytest test/cli/commands/test_memory_doctor_checks.py -k expiry`
to check that the report identifies the same notes as the sweep.

Set `memory.state.replace=true` in the isolated home and restart the MCP server, which registers `memory_restore` only at startup. Then save two bodies to the same key with the MCP tool `memory_store` and `kind="state"`; the `cao memory store` command prints no undo call. Check that `cao memory show` displays the second body and `memory_get(include_history=true)` returns both. Apply the undo call from the second reply and verify `show` displays the first body again.

In an isolated test home, set `memory.store_scope_feedback.enabled=true` and
store a synthetic new global note naming the current repository with `memory_store`.
Verify `reach` describes recall across projects and `hint` suggests storing
in `project` with the resolved key, then forgetting the global copy only after
success; repeat with the setting off and verify both fields are absent. The targeted
`test/mcp_server/test_memory_store_scope_feedback.py` performs this drive without
touching the live memory store.

In an isolated home with two dated synthetic notes and an initialized database,
run `cao memory dream --scope global --dry-run --staging-root ./scratch-dream`.
Expect `DRY-RUN scope=global`, counts and before/after metrics. Check that
the source note files and database rows are unchanged and the staging directory
is outside the source memory wiki. No result means the score gate may have
blocked the proposed change; read the `BLOCKED` lines.

Relationship editing and vault operations are not covered by these drive steps.

## What usually lies

- **Symptom:** A script-run terminal reads memory that its manifest does not contain. **Cause:**
  A provider can read a project file left by another terminal when the legacy
  `memory.injection.write_project_files` setting is on. **Fix:** Keep that setting off when relying
  on workflow approvals; script terminals skip writing the file but cannot remove shared content
  (`src/cli_agent_orchestrator/services/terminal_service.py`).

- **Symptom:** A `memory_type=user` note appears to be human-authored. **Cause:** Type is a classification, not provenance. **Fix:** Inspect source metadata (`docs/memory.md`).
- **Symptom:** An unlisted agent-authored ruling does not pin. **Cause:** Approval is the key list, not the note's source. **Fix:** List the reviewed key in settings (`build_injection_v2` in `src/cli_agent_orchestrator/services/memory_injection_v2.py`).
- **Symptom:** A listed provider-import ruling or a state note does not appear in startup context. **Cause:** Imported rulings cannot pin, and every first-message path excludes state notes: the v1 block and the v2 block, their related notes and worker briefing all skip `kind=state`, and curated recall excludes it too. **Fix:** Check the warning for imported rulings; use explicit recall for state notes (`MemoryService.get_memory_context` and `MemoryService.get_memory_context_v2` in `src/cli_agent_orchestrator/services/memory_service.py`, `_eligible` in `src/cli_agent_orchestrator/services/memory_injection_v2.py`, `resolve_memory_pack` in `src/cli_agent_orchestrator/services/memory_briefing.py`, `CuratorStateSource` in `src/cli_agent_orchestrator/services/memory_provider_import_policy.py`).
- **Symptom:** The approval setting appears to protect against an agent with shell access. **Cause:** It is an operator control, not an OS boundary. **Fix:** Restrict shell and settings-file access separately (`docs/memory.md`).

## Provider imports

The native OKF archive backend exports and imports bundles
(`OkfArchiveBackend.export_bundle` and `OkfArchiveBackend.import_bundle` in
`src/cli_agent_orchestrator/services/memory_archive/okf.py`).
When a note's history may be incomplete, the bundle's `index.md` names the note under
`History may be incomplete`, and `GET /memory/export` gives the number of such notes in the
`X-CAO-Incomplete-History` header (`export_memories_endpoint` in
`src/cli_agent_orchestrator/api/main.py`).
`ClaudeCodeAutoMemoryBackend.import_bundle` in
`src/cli_agent_orchestrator/services/memory_archive/claude_code_auto_memory.py`
imports direct Claude Code auto-memory notes without writing back to the provider.
Vault-bound notes use the configured vault instead of native wiki files. See
[the memory guide](../memory.md) for scopes, eligibility and relationship details.

Use the
`cao memory export` and `cao memory import` CLI commands for bundles. The provider importer is opt-in via
`--format claude_code_auto_memory` and supports `--scope global|project|federated`
and `--conflict skip` only.

### How to drive it

In an isolated home with an initialized database and a synthetic provider
directory containing a direct `tip.md`, run:

```bash
cao memory import ./provider-notes --format claude_code_auto_memory --scope global --dry-run
cao memory import ./provider-notes --format claude_code_auto_memory --scope global

```

Captured stdout in an initialized isolated home with a synthetic `tip.md`:

```text
DRY RUN — nothing written: ./provider-notes -> scope global
  imported: 1  replaced: 0  merged: 0  skipped (conflict): 0  rejected: 0
  see-also links dropped: 0  bodies escaped: 0  timestamps clamped: 0
  parsed: 1  duplicates: 0  skipped (file count limit exceeded): 0
  tip.md: would_import (origin=provider_import)
Imported: ./provider-notes -> scope global
  imported: 1  replaced: 0  merged: 0  skipped (conflict): 0  rejected: 0
  see-also links dropped: 0  bodies escaped: 0  timestamps clamped: 0
  parsed: 1  duplicates: 0  skipped (file count limit exceeded): 0
  tip.md: imported (origin=provider_import)
```

### What usually lies

- **Symptom:** An unused imported note does not appear in first-message context.
  **Cause:** The v1 and v2 start-note gates use the same tag-and-preamble-marker
  detector, then check access history; a legacy tag without the marker is ordinary.
  **Fix:** Use MCP `memory_recall` or `POST /internal/memory/recall` to explicitly
  recall the note; CLI `cao memory list/show` do not count by default
  (`memory_recall` in `src/cli_agent_orchestrator/mcp_server/server.py`,
  `MemoryService.recall` and its `record_access` flag in
  `src/cli_agent_orchestrator/services/memory_service.py`,
  `internal_memory_recall` for `POST /internal/memory/recall` in
  `src/cli_agent_orchestrator/api/main.py`,
  `is_non_accessing_inspection_enabled` in
  `src/cli_agent_orchestrator/services/settings_service.py`, and
  `list_memories` and `show` in `src/cli_agent_orchestrator/cli/commands/memory.py`).
- **Symptom:** Curator recall suddenly returns no native notes.
  **Cause:** The `provider.import` metadata DB query failed, so its entire native
  candidate batch is excluded. **Fix:** Restore database access and retry;
  individual missing wiki files exclude only their own candidate
  (`CuratorImportSource.excluded` in
  `src/cli_agent_orchestrator/services/memory_provider_import_policy.py`).
- **Symptom:** Re-importing an OKF export of a provider note can remove its reserved
  tag. **Cause:** OKF strips the tag on a new key or replace, but merge into a
  genuine import retains provenance. **Fix:** Choose the intended conflict policy
  rather than expecting an OKF import to reconstruct provider identity
  (`OkfArchiveBackend._import_one_topic` in
  `src/cli_agent_orchestrator/services/memory_archive/okf.py`, and the
  "Provenance and injection" item in `docs/memory.md`). A successful replace
  starts a new note, losing access history and typed relationships (the replace
  branch of the same `_import_one_topic`).
- **Symptom:** A directory with more than 500 candidate notes imports fewer than
  its file count. **Cause:** The importer limits direct candidate notes and skips
  `MEMORY.md`. **Fix:** Check the skipped-limit field and split the batch
  (`MAX_FILES` and `ClaudeCodeAutoMemoryBackend.import_bundle` in
  `src/cli_agent_orchestrator/services/memory_archive/claude_code_auto_memory.py`).

## Worker briefing

Opt-in worker briefing packs resolve keys and a query under the newly registered
worker's identity and attach up to eight one-line reference hooks to its first
message (`src/cli_agent_orchestrator/services/memory_briefing.py:239`).
For local worker delegation, first enable `memory.briefing.enabled` (default
`false`, and `memory.enabled` must remain on), then pass a `memory` pack to
`assign` or `handoff`.

With `memory.role_family.enabled=true`, local ephemeral helpers sharing a
family can recall each other's agent-scope lessons; installed profiles retain
their own agent scopes.
The role-family setting defaults to false; enable it with
`cao config set memory.role_family.enabled true` to opt in.

### How to drive it

Illustrative MCP call (not executed for this page, so no output is shown):
with the briefing opt-in enabled, from a local CAO agent terminal, invoke
`assign(agent_profile="developer", message="Fix the bug", memory={"keys": ["example-key"], "query": "database fix"})`.
For a briefed worker, inspect `memory_briefing.briefed` (key/scope pairs),
`memory_briefing.dropped` (key/reason pairs), and the content-free digest in
the assign/handoff result. A missing or inaccessible key reports the same
`unavailable` reason; extra visible keys beyond eight report `over_limit`.
For a writing worker, inspect `memory_written` on the handoff result or the
one `[CAO memory receipt]` block on the existing assign callback. `op` records
`created`, `updated`, or `superseded`; `undo` appears only when the exact
version-pinned restore hint is available. With the flag off, there is no block.

For a local role-family check, create two ephemeral agents with different
purposes and `memory_family="builder"`, store a synthetic `scope="agent"`
lesson from the first, then recall it from the second. A different family
must not see that lesson.

### What usually lies

- **Symptom:** A helper's family note is not visible to another helper.
  **Cause:** Role families are off by default or remote memory is configured.
  **Fix:** Set `memory.role_family.enabled=true` on the local memory owner and
  use the same family for both helpers; remote memory resolves its own registry.

- **Symptom:** The worker receives no briefing hooks. **Cause:** Briefing is
  disabled, the pack was omitted, or no eligible worker-visible note matched.
  **Fix:** Enable `memory.briefing.enabled`, pass `memory={"keys": [...]}` on a
  local assign/handoff, and check the result's `memory_briefing.dropped`
  (`src/cli_agent_orchestrator/services/memory_briefing.py:104`,
  `src/cli_agent_orchestrator/services/memory_briefing.py:182`).
- **Symptom:** A key visible to the delegating agent is unavailable to the
  worker. **Cause:** Lookup uses the worker's session and project identity;
  agent-only and federated notes are excluded. **Fix:** Use a worker-visible
  project or global note; do not infer existence from an unavailable reason
  (`src/cli_agent_orchestrator/services/memory_briefing.py:123`,
  `src/cli_agent_orchestrator/services/memory_briefing.py:177`).
