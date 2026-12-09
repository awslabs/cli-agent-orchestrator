# memory-and-graph

## What exists

`services/memory_service.py` stores and recalls scoped wiki notes. The native OKF
archive backend exports and imports bundles; `services/memory_archive/claude_code_auto_memory.py`
imports direct Claude Code auto-memory notes without writing back to the provider.
Vault-bound notes use the configured vault instead of native wiki files. See
[the memory guide](../memory.md) for scopes, eligibility and relationship details.

## How a user reaches it

Use `cao memory store`, `cao memory recall`, `cao memory export` and
`cao memory import`. The provider importer is opt-in via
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

An OKF export of a provider import contains `provider-import`, but importing
that OKF bundle strips the reserved tag with a warning and creates ordinary
memory. A successful `--conflict replace` discards the old note and its access
history; a rejected replace must leave both intact. The provider importer
reports how many files it skipped beyond the 500-file limit, while retaining
the first 500 as its candidate set.
