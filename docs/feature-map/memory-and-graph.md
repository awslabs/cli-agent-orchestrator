# memory-and-graph

## What exists

`services/memory_service.py` stores and recalls scoped wiki notes. The native OKF
archive backend exports and imports bundles; `services/memory_archive/claude_code_auto_memory.py`
imports direct Claude Code auto-memory notes without writing back to the provider.
Vault-bound notes use the configured vault instead of native wiki files. See
[the memory guide](../memory.md) for scopes, eligibility and relationship details.

## How a user reaches it

Use the MCP tools `memory_store` and `memory_recall` for notes, and the
`cao memory export` and `cao memory import` CLI commands for bundles. The provider importer is opt-in via
`--format claude_code_auto_memory` and supports `--scope global|project|federated`
and `--conflict skip` only.

## How to drive it

In an isolated home with an initialized database and a synthetic provider
directory containing a direct `tip.md`, run:

```bash
cao memory import ./provider-notes --format claude_code_auto_memory --scope global --dry-run
cao memory import ./provider-notes --format claude_code_auto_memory --scope global
```

The first run reports `would_import` without writing. The second reports
`imported`. These commands were exercised against a synthetic note in an
isolated test home.

## What usually lies

An OKF export of a provider import contains `provider-import`. Re-importing
as a new key or with `--conflict replace` strips that tag with a warning and creates
ordinary memory; merging into an existing import retains the tag and provenance.
A successful replace creates a new note with a new row ID and zeroed access history,
clears its provenance, and purges its typed relationships; a rejected replace must
leave all of those intact. The provider importer
reports how many files it skipped beyond the 500-file limit, while retaining
the first 500 as its candidate set.
