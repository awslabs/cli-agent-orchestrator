# memory-and-graph

Existing code citations in this partial entry were checked against commit
`2e802c681d3124c5d9fb3dec0cd30698b8f6f669`; the worker-briefing
citations below were checked against `4fb35264c764eef712da5b54dce938b3e033fdc3`.
Relationship editing and vault operations are not covered by this drive step.

## What exists

`src/cli_agent_orchestrator/services/memory_service.py:1066` stores scoped wiki notes.
The native OKF archive backend exports and imports bundles
(`src/cli_agent_orchestrator/services/memory_archive/okf.py:193`);
`src/cli_agent_orchestrator/services/memory_archive/claude_code_auto_memory.py:109`
imports direct Claude Code auto-memory notes without writing back to the provider.
Vault-bound notes use the configured vault instead of native wiki files. See
[the memory guide](../memory.md) for scopes, eligibility and relationship details.
Opt-in worker briefing packs resolve keys and a query under the newly registered
worker's identity and attach up to eight one-line reference hooks to its first
message (`src/cli_agent_orchestrator/services/memory_briefing.py:239`).

## How a user reaches it

Use the MCP tools `memory_store` and `memory_recall` for notes, and the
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
its own project. A second remote change in one folder does not join the middle
remote; turning the setting off also stops searching joined identities.
If `which` or `project list` reports missing identity tables, run `cao init` or
restart `cao-server` before retrying.
For local worker delegation, first enable `memory.briefing.enabled` (default
`false`, and `memory.enabled` must remain on), then pass a `memory` pack to
`assign` or `handoff`.

## How to drive it

In an isolated home, create two local git repositories with equivalent SSH
and HTTPS origin URLs, configure a synthetic SSH alias's `HostName` (use an
isolated `ssh -G` wrapper so the real user configuration is not read), and enable
`memory.project_identity.enabled`. Run `cao memory which` in each directory;
both print the same project ID. `cao memory project list` prints the joined
legacy identity with a receipt; splitting that receipt removes its old folder
from contextual recall.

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

## What usually lies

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
  (`src/cli_agent_orchestrator/mcp_server/server.py:2092`,
  `src/cli_agent_orchestrator/services/memory_service.py:3578`,
  `src/cli_agent_orchestrator/api/main.py:11948`,
  `src/cli_agent_orchestrator/api/main.py:11875`,
  `src/cli_agent_orchestrator/services/settings_service.py:1103`,
  `src/cli_agent_orchestrator/cli/commands/memory.py:750`,
  `src/cli_agent_orchestrator/cli/commands/memory.py:815`).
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
  `docs/memory.md:845`). A successful replace starts a new note, losing access
  history and typed relationships (`src/cli_agent_orchestrator/services/memory_service.py:5710`).
- **Symptom:** A directory with more than 500 candidate notes imports fewer than
  its file count. **Cause:** The importer limits direct candidate notes and skips
  `MEMORY.md`. **Fix:** Check the skipped-limit field and split the batch
  (`src/cli_agent_orchestrator/services/memory_archive/claude_code_auto_memory.py:157`).
