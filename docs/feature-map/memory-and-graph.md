# memory-and-graph

The code citations in this partial entry were checked against commit
`ce854a8b3fb06bc8dc8ff7e7bbb11073c22df895`.
Relationship editing and vault operations are not covered by this drive step.

## What exists

The deterministic dream stages selected native memory scopes outside the wiki
tree, tests typed reversible changes against recall, and never changes the source.
The bundled workflow that applies these changes automatically with undo is not
yet available.

`src/cli_agent_orchestrator/services/memory_service.py:1102` stores scoped wiki notes.
The native OKF archive backend exports and imports bundles
(`src/cli_agent_orchestrator/services/memory_archive/okf.py:193`);
`src/cli_agent_orchestrator/services/memory_archive/claude_code_auto_memory.py:109`
imports direct Claude Code auto-memory notes without writing back to the provider.
Vault-bound notes use the configured vault instead of native wiki files. See
[the memory guide](../memory.md) for scopes, eligibility and relationship details.
With entity indexing enabled, host aliases mention a canonical host when the
alias name appears in note body text, not just its header tags or title;
`memory_map` exposes the caller-visible entity mentions.
Opt-in worker briefing packs resolve keys and a query under the newly registered
worker's identity and attach up to eight one-line reference hooks to its first
message (`src/cli_agent_orchestrator/services/memory_briefing.py:239`).
Opt-in `memory.receipt.enabled` persists content-free, per-worker write events;
the local handoff result and the existing assign supervisor reply show
delegation-fenced writes (`src/cli_agent_orchestrator/services/memory_write_receipt.py:36`).
Elastic and remote-owner results instead report `memory_receipt_unavailable`.
If an index update or receipt insert fails after a durable note write, a failure
marker, when it can be persisted, causes later local receipt reads to report
unavailable rather than no writes.
Script workflows resolve root-project and global memory at admission; their run row stores a digest,
and the first agent terminal persists the bounded, redacted manifest block before injection
(`src/cli_agent_orchestrator/services/frozen_run_memory.py`).

## How a user reaches it

To keep notes in an Obsidian vault, set the whole
[`memory.vault`](../obsidian-vault.md#configure-a-vault) object with
`cao config set memory.vault '<json object>'` (subkeys are rejected), or edit
it in `settings.json`, then run `cao memory vault status` to check the
configuration.

Run `cao memory dream --scope global|project --dry-run`; choose a separate
scratch directory with `--staging-root` when testing. There is no apply mode.

Use the MCP tools `memory_store` and `memory_recall` for notes, and the
`memory.store_scope_feedback.enabled` setting (default `false`) for opt-in
store replies showing the note's audience and a non-blocking project-scope hint.
Use `project` for facts about one repository; `global` for facts true in every
project. The existing MCP reply is unchanged when the setting is off. Use
`cao memory export` and `cao memory import` CLI commands for bundles. The provider importer is opt-in via
`--format claude_code_auto_memory` and supports `--scope global|project|federated`
and `--conflict skip` only.
With `memory.project_identity.enabled=true`, `cao memory which` shows the canonical
remote project and its proven identities. `cao memory project list` shows
reversible join receipts; `cao memory project split JOIN_ID` removes the joined
identity from contextual recall without moving notes. A `remote_spelling` split
hides old-identity notes even from the original checkout; `cao memory list --all`
finds them, and `cao memory project link JOIN_ID` restores contextual recall by
reactivating the receipt. The setting defaults to off.
Set it with `cao config set memory.project_identity.enabled true`.
SSH remotes with dotted hosts use the host as written, regardless of `HostName`;
dotless aliases resolve through SSH config when lookup succeeds. A dotted SSH
alias such as `gh.work` is not resolved and gets its own project. A dotless SSH
alias whose `HostName` differs from the HTTPS remote's host (for example
`Host gh` with `HostName ssh.github.com` for GitHub SSH over port 443) also gets
its own project. The port of an `ssh://` remote is ignored. A failed `ssh -G`
lookup is cached for 60 seconds; meanwhile a dotless alias resolves as written.
A folder whose remote changes to a different repository is not joined to its old
project; CAO logs a warning and records an undone receipt. After a real rename, run
`cao memory project link JOIN_ID`; do not link a fork. Each old project has one
receipt, so after remotes A, B, then C the folder cannot link A's or B's notes to C
(`cao memory list --all` finds them). `cao memory delete` acts on the current
identity only, so a note found through a join is not deleted from that checkout.
Turning the setting off also stops searching joined identities.
If `which` or `project list` reports missing identity tables, run `cao init` or
restart `cao-server` before retrying.
For local worker delegation, first enable `memory.briefing.enabled` (default
`false`, and `memory.enabled` must remain on), then pass a `memory` pack to
`assign` or `handoff`.
To see content-free write receipts, set `memory.receipt.enabled` to `true`
before delegating; it defaults to `false` and does not grant memory write tools.

## How to drive it

In an isolated home (`HOME=$(mktemp -d)`), drive it with a stub `ssh`:

1. Make the stub: create `$HOME/bin/ssh` containing
   `#!/bin/sh` and `echo "hostname github.com"`, and `chmod +x` it. CAO runs the
   bare `ssh -G <alias>` from `PATH`, so put it first: `export PATH="$HOME/bin:$PATH"`.
2. Create two repositories: `git init a && git -C a remote add origin git@github-work:acme/widgets.git`
   and `git init b && git -C b remote add origin https://github.com/acme/widgets.git`.
3. Create the database with `cao init`, then enable the setting:
   `cao config set memory.project_identity.enabled true`.
4. Run `cao memory which` in `a`, then in `b`. Both print `Project: github-com-acme-widgets`.
   Once `a` has resolved, both also list `github-work-acme-widgets`, because it is
   a join source of the shared project.
5. `cao memory project list` prints three receipts under `github-com-acme-widgets`:
   one `remote_spelling` receipt whose source is `github-work-acme-widgets`, and one
   `folder_hash` receipt for each of `a` and `b`. `cao memory project split <join-id>`
   with the `remote_spelling` receipt's ID removes the alias spelling from contextual recall.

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

In an isolated home with an initialized database and a synthetic provider
directory containing a direct `tip.md`, run:

```bash
cao memory import ./provider-notes --format claude_code_auto_memory --scope global --dry-run
cao memory import ./provider-notes --format claude_code_auto_memory --scope global

```

Illustrative MCP call (not executed as part of the captured stdout below):
with the briefing opt-in enabled, from a local CAO agent terminal, invoke
`assign(agent_profile="developer", message="Fix the bug", memory={"keys": ["example-key"], "query": "database fix"})`.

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

For a briefed worker, inspect `memory_briefing.briefed` (key/scope pairs),
`memory_briefing.dropped` (key/reason pairs), and the content-free digest in
the assign/handoff result. A missing or inaccessible key reports the same
`unavailable` reason; extra visible keys beyond eight report `over_limit`.
For a writing worker, inspect `memory_written` on the handoff result or the
one `[CAO memory receipt]` block on the existing assign callback. `op` records
`created`, `updated`, or `superseded`; `undo` appears only when the exact
version-pinned restore hint is available. With the flag off, there is no block.

## What usually lies

- **Symptom:** A script-run terminal reads memory that its manifest does not contain. **Cause:**
  A provider can read a project file left by another terminal when the legacy
  `memory.injection.write_project_files` setting is on. **Fix:** Keep that setting off when relying
  on workflow approvals; script terminals skip writing the file but cannot remove shared content
  (`src/cli_agent_orchestrator/services/terminal_service.py`).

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

- **Symptom:** An unused imported note does not appear in first-message context.
  **Cause:** The v1 and v2 start-note gates use the same tag-and-preamble-marker
  detector, then check access history; a legacy tag without the marker is ordinary.
  **Fix:** Use MCP `memory_recall` or `POST /internal/memory/recall` to explicitly
  recall the note; CLI `cao memory list/show` do not count by default
  (`src/cli_agent_orchestrator/mcp_server/server.py:2146`,
  `src/cli_agent_orchestrator/services/memory_service.py:3747`,
  `src/cli_agent_orchestrator/api/main.py:12303`,
  `src/cli_agent_orchestrator/api/main.py:12220`,
  `src/cli_agent_orchestrator/services/settings_service.py:1178`,
  `src/cli_agent_orchestrator/cli/commands/memory.py:826`,
  `src/cli_agent_orchestrator/cli/commands/memory.py:891`).
- **Symptom:** Curator recall suddenly returns no native notes.
  **Cause:** The `provider.import` metadata DB query failed, so its entire native
  candidate batch is excluded. **Fix:** Restore database access and retry;
  individual missing wiki files exclude only their own candidate
  (`src/cli_agent_orchestrator/services/memory_provider_import_policy.py:51`).
- **Symptom:** Re-importing an OKF export of a provider note can remove its reserved
  tag. **Cause:** OKF strips the tag on a new key or replace, but merge into a
  genuine import retains provenance. **Fix:** Choose the intended conflict policy
  rather than expecting an OKF import to reconstruct provider identity
  (`src/cli_agent_orchestrator/services/memory_archive/okf.py:338`,
  `docs/memory.md:1067`). A successful replace starts a new note, losing access
  history and typed relationships (`src/cli_agent_orchestrator/services/memory_service.py:5908`).
- **Symptom:** A directory with more than 500 candidate notes imports fewer than
  its file count. **Cause:** The importer limits direct candidate notes and skips
  `MEMORY.md`. **Fix:** Check the skipped-limit field and split the batch
  (`src/cli_agent_orchestrator/services/memory_archive/claude_code_auto_memory.py:157`).
