# Memory and graph

Code citations in this entry were checked against commit `0326f75014b3168099fc39c85b14d0c265603b9a`.

## What exists

Native notes are Markdown topics; SQLite mirrors lookup metadata and provenance. Each native topic may carry `kind=fact|ruling|state` on a separate line below its original header. Unset and vault notes have no kind. A state note remains recallable but never enters a startup block. Related notes have scoped graph edges.

## How a user reaches it

Use MCP `memory_store` and `memory_recall`, or the local `cao memory store` command. `memory.injection.mode=v2` enables task-ranked startup notes; `memory.injection.note_rulings=["release-check"]` lists approved ruling-note keys, after explicit settings rules. The list defaults to empty.

Forgetting a key that does not exist returns `absent` without creating a project memory directory or topic lock file.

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

The first line is the store command's output; the remaining lines are the show command's output. Store `--kind state` under another key and verify `show` still returns it but the next first-message block does not. Set `memory.injection.mode=v2` and list `release-check` under `memory.injection.note_rulings`, start a fresh terminal, and verify the global ruling appears under Standing rules; the state note must not appear. An update now needs `cao memory store … --approved-rule`; an agent with shell access can invoke the flag, so it is not an OS boundary. Remove the key to unpin it.

## What usually lies

- **Symptom:** A `memory_type=user` note appears to be human-authored. **Cause:** Type is a classification, not provenance. **Fix:** Inspect source metadata (`docs/memory.md`).
- **Symptom:** An unlisted agent-authored ruling does not pin. **Cause:** Approval is the key list, not the note's source. **Fix:** List the reviewed key in settings (`src/cli_agent_orchestrator/services/memory_injection_v2.py:209`).
- **Symptom:** A listed provider-import ruling or a state note does not appear in startup context. **Cause:** Imported rulings cannot pin, and curated recall excludes state. **Fix:** Check the warning for imported rulings; use explicit recall for state notes (`src/cli_agent_orchestrator/services/memory_service.py:6460`).
- **Symptom:** The approval setting appears to protect against an agent with shell access. **Cause:** It is an operator control, not an OS boundary. **Fix:** Restrict shell and settings-file access separately (`docs/memory.md`).

## Provider imports

Relationship editing and vault operations are not covered by this drive step.

The native OKF archive backend exports and imports bundles
(`src/cli_agent_orchestrator/services/memory_archive/okf.py:193`);
`src/cli_agent_orchestrator/services/memory_archive/claude_code_auto_memory.py:109`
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
  (`src/cli_agent_orchestrator/mcp_server/server.py:2102`,
  `src/cli_agent_orchestrator/services/memory_service.py:3578`,
  `src/cli_agent_orchestrator/api/main.py:12008`,
  `src/cli_agent_orchestrator/cli/commands/memory.py:738`,
  `src/cli_agent_orchestrator/cli/commands/memory.py:848`).
- **Symptom:** Curator recall suddenly returns no native notes.
  **Cause:** The `provider.import` metadata DB query failed, so its entire native
  candidate batch is excluded. **Fix:** Restore database access and retry;
  individual missing wiki files exclude only their own candidate
  (`src/cli_agent_orchestrator/services/memory_provider_import_policy.py:80`).
- **Symptom:** Re-importing an OKF export of a provider note can remove its reserved
  tag. **Cause:** OKF strips the tag on a new key or replace, but merge into a
  genuine import retains provenance. **Fix:** Choose the intended conflict policy
  rather than expecting an OKF import to reconstruct provider identity
  (`src/cli_agent_orchestrator/services/memory_archive/okf.py:355`,
  `docs/memory.md:845`). A successful replace starts a new note, losing access
  history and typed relationships (`src/cli_agent_orchestrator/services/memory_archive/okf.py:444`).
- **Symptom:** A directory with more than 500 candidate notes imports fewer than
  its file count. **Cause:** The importer limits direct candidate notes and skips
  `MEMORY.md`. **Fix:** Check the skipped-limit field and split the batch
  (`src/cli_agent_orchestrator/services/memory_archive/claude_code_auto_memory.py:157`).
