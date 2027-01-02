# Settings

This document has moved. See [configuration.md](configuration.md) for the unified `settings.json` schema and [Obsidian Vault](obsidian-vault.md) for vault configuration.

For provider launch defaults, see [Server settings](configuration.md#server-server).
Claude Code cache lifetime and both providers' compaction thresholds inherit
provider settings until configured.

For the on-demand memory ranking diagnostic, see [Memory explain](memory.md#on-demand-relevance-explain). The `memory.explain_enabled` setting defaults to `true`, with `CAO_MEMORY_EXPLAIN_ENABLED` taking precedence.

`memory.parser.lenient` defaults to `true`; see [Native topic visibility](memory.md#native-topic-visibility). Set it to `false` to restore legacy parsing that skips topics without canonical entry headings.

`memory.recall.v2_fields` defaults to `false`; set it to `true` to add `fact_date`, `edited_at`, `match`, `status`, and `earlier_entries` to recall results. `CAO_MEMORY_RECALL_V2_FIELDS` overrides the file value.

`memory.lifecycle.enabled` defaults to `false`; see [Supersedes lifecycle](memory.md#supersedes-lifecycle-opt-in). `CAO_MEMORY_LIFECYCLE_ENABLED` overrides the nested file value.

`memory.injection.clear_on_empty` and `memory.injection.v1_fixes` default to `true`. Set either key to `false` with `cao config set` to disable that injection-hygiene behavior. `memory.injection.write_project_files` defaults to `false`; set it to `true` to opt into legacy provider memory writes under the terminal working directory.

`memory.injection.mode` defaults to `v1`; set it to `v2` for task-ranked first-message notes. `memory.injection.budget_chars` is a JSON map with accepted keys `claude_code`, `codex`, `kiro_cli`, and `default` (defaults: Claude Code and Codex 3,000; Kiro CLI 2,000; other providers use `default` at 2,400); each value must be 151–20,000. `cao config get` returns the full effective map, including defaults for providers omitted from the saved map. `memory.injection.pinned_rules` is a JSON list of up to six operator-authored one-line rules (300 characters each), default `[]`. `memory.injection.lessons` defaults to `false`; set it to `true` to include up to five agent feedback lines. `memory.learning_enabled=true` also turns lessons on. For maps and lists, pass a JSON value to `cao config set`. These four v2 settings are read from the settings file, not environment overrides.

When upgrading from `v1` to `v2`, the provider memory integration removes existing CAO-managed
blocks from project files, even if `memory.injection.write_project_files=true`.
Tracked files may appear changed or deleted in `git status`; v2 does not write
new project-file blocks.

`memory.ranking.default_sort` defaults to `recency`; set it to `bm25` to opt query recall into BM25-first results. No-query listings remain recency ordered.

`memory.dream.retention_days` defaults to `7` (integer from 0 to 365,000). It retains
isolated staging runs for the [dream dry run](memory.md#dream-dry-run).

`memory.relationships.content_links` defaults to `false`; set it to `true` to
opt into future store and repair operations producing relationships from
authored memory links. `CAO_MEMORY_RELATIONSHIPS_CONTENT_LINKS` overrides the
file value. Disabling does not purge existing edges, and `memory_related`
continues to show any existing human, compiler, or content-link edges; see
[Typed relationships](memory.md#typed-relationships).

`memory.supersede.auto` defaults to `false`; set it to `true` to report
same-key replacements in append mode with version-pinned undo hints. Env override:
`CAO_MEMORY_SUPERSEDE_AUTO`. See
[Automatic supersede and undo](memory.md#automatic-supersede-and-undo).

`memory.state.replace` defaults to `false`. Set it to `true` to show only the
newest text of a native `state` note and to get an undo call with each save that
changes the text. The older texts stay in the note's file. Restart MCP to expose
`memory_restore`. See [memory_store](memory.md#memory_store).

`memory.entities.enabled` defaults to `false`; set it with
`cao config set memory.entities.enabled true` (or `CAO_MEMORY_ENTITIES_ENABLED`).
Edit the structured `memory.entities.aliases` mapping in `settings.json` and run
`cao memory repair --apply` after changing it. See [memory_map](memory.md#memory_map-opt-in).

`memory.non_accessing_inspection` defaults to `true`; see [Operator inspection](memory.md#non-accessing-operator-inspection). `CAO_MEMORY_NON_ACCESSING_INSPECTION` overrides the file value.
