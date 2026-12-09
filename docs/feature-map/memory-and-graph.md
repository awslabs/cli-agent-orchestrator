# Memory and Graph

## What Exists

CAO stores scoped Markdown memories with SQLite metadata and optional relationships.
The one-way `claude_code_auto_memory` importer reads direct provider Markdown notes,
normalizes filenames into keys and skips existing or similar notes. The importer
reserves the `provider-import` tag. An imported note is excluded from v1 first-message
context (including related expansion) until it has been recalled.

## How to Reach It

Use `cao memory import PATH --format claude_code_auto_memory --scope global --dry-run`
to inspect a directory before importing. Remove `--dry-run` to write new notes.
Only the `skip` conflict policy is supported for this format. See
[memory documentation](../memory.md) for other scopes and memory operations.

## How to Drive It

In an isolated test environment, run
`pytest test/services/test_memory_archive_claude_code_auto_memory.py test/cli/commands/test_memory_claude_import.py`.
The synthetic fixtures exercise filename mapping, dry-run, provenance, no-follow
reads, duplicates, and first-message eligibility without reading a real store.

## What Usually Lies

The `imported` count excludes same-key and similar-content skips. A `would_import`
action is a dry-run prediction, not a write. The provider's `MEMORY.md` is an index,
not an importable note. Explicit recall can return an imported note even when it is
not yet eligible for the first message.
