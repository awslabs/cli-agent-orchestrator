# Configuration

CAO stores user configuration in a single file, `~/.aws/cli-agent-orchestrator/settings.json`. This consolidates what used to be two separate files (`settings.json` and `config.json`) into one unified schema, resolved through one precedence chain:

```
CLI flag  >  CAO_* environment variable  >  settings.json  >  built-in default
```

`ConfigService` (`services/config_service.py`) is the single reader/writer behind this precedence chain. `agents`, `skills`, `server`, `memory`, `terminal`, `apps`, `act`, `telemetry`, and `data_foundation` are fully wired: setting any of their keys in `settings.json` (or the mapped `CAO_*` env var) has a real runtime effect. `network` and `auth` are schema-only for now — see the "env-var only" callouts in those sections below and in the env-var reference.

> `.env` file handling (`utils/env.py`, forwarded provider env vars) is a separate, out-of-scope surface — unaffected by this doc.

## Data directory (`CAO_HOME_DIR`)

All CAO state lives under a single base directory, `~/.aws/cli-agent-orchestrator` by default: the SQLite DB, logs, FIFOs, memory, the `agent-store` / `agent-context` profile dirs, skills, workflow scratch, and `settings.json` itself.

Set the `CAO_HOME_DIR` environment variable to relocate that entire tree:

```bash
export CAO_HOME_DIR="$HOME/.cli-agent-orchestrator"
```

Every derived path resolves from this value, so one override moves everything — with two exceptions noted below. `CAO_HOME_DIR` is read once, when CAO's `constants` module is first imported (the same convention as `CAO_AGENTS_DIR`), so export it **before** starting `cao-server`, the MCP servers, or any `cao` command. All CAO processes must resolve the same location. Exactly one `cao-server` may run per `CAO_HOME_DIR`: the server holds an exclusive `flock` on `server.lock` inside it for its lifetime, and a second server started against the same directory, even on a different port, refuses to start and names the process that owns it (#406, #709); run a second server only with its own `CAO_HOME_DIR` and `--port`. Empty or whitespace-only values are treated as unset, and tilde (`~`) is expanded.

**When to use it.** Some environments restrict or sandbox access to `~/.aws` at the OS level to protect AWS credentials. Because CAO otherwise stores its data there, including the agent profiles it reads during a `handoff`, a locked-down `~/.aws` can leave CAO unable to read its own data (a handoff then fails with `Permission denied`). Relocating `CAO_HOME_DIR` outside `~/.aws` keeps CAO working while leaving those credential protections in place. When only the *client* side is locked down (an agent CLI that sandboxes its MCP servers, while `cao-server` runs normally), `assign` and `handoff` fetch the agent profiles they need from `cao-server` automatically, so no relocation is needed for that case.

**Security note.** When relocating outside `~/.aws`, choose a dedicated directory that is not world-readable or shared with other users. CAO creates its base directory and log/FIFO subdirectories with owner-only permissions (mode `0700`), and applies a best-effort `chmod` to an existing base directory, but the chosen parent path should also be private since terminal logs can capture secrets and tokens.

**Exceptions.** Two categories of provider-specific config directories do **not** follow `CAO_HOME_DIR`:

- `~/.aws/opencode` (OpenCode provider config, managed via `OPENCODE_CONFIG_DIR` in `constants.py`) — OpenCode is told its config location at launch via env vars; a follow-up can repoint this.
- Provider-native agent directories (`~/.kiro/agents`, `~/.copilot/agents`) — intentionally separate since each provider manages its own agent install path independently of CAO's data tree.

## settings.json schema

Event history is enabled by default. Set `events.enabled` to `false` to disable
new writes, or tune `events.retention_days` (default `30`) and
`events.retention_max_rows` (default `1000000`). The respective environment
overrides are `CAO_EVENTS_ENABLED`, `CAO_EVENTS_RETENTION_DAYS`, and
`CAO_EVENTS_RETENTION_MAX_ROWS`. Disabling events also stops retention sweeps;
re-enable events to resume pruning previously recorded rows. See [event-store.md](event-store.md).

```json
{
  "agents": {
    "dirs": {
      "kiro_cli": "~/.kiro/agents",
      "claude_code": "~/.aws/cli-agent-orchestrator/agent-store",
      "codex": "~/.aws/cli-agent-orchestrator/agent-store",
      "cao_installed": "~/.aws/cli-agent-orchestrator/agent-context"
    },
    "extra_dirs": [],
    "disabled_dirs": [],
    "roles": {}
  },
  "skills": {
    "extra_dirs": []
  },
  "server": {
    "mcp_request_timeout": 30,
    "event_bus_max_queue_size": 1024,
    "provider_init_timeout": 60,
    "startup_prompt_handler_timeout": 20,
    "state_buffer_max": 32768
  },
  "memory": {
    "enabled": true,
    "compile_mode": "llm",
    "flush_threshold": 0.85,
    "explain_enabled": true,
    "recall": {"v2_fields": false},
    "non_accessing_inspection": true,
    "lifecycle": {"enabled": false},
    "relationships": {"content_links": false},
    "supersede": {"auto": false},
    "compile_timeout_s": 120.0
  },
  "terminal": {
    "backend": "tmux",
    "herdr_session": "cao",
    "herdr_auto_start": true,
    "herdr_app_session": "cao",
    "keep_finished": {
      "enabled": false,
      "idle_window_minutes": 60,
      "max_per_session": 5,
      "on_cap": "teardown_oldest"
    },
    "idle_timeout": {
      "enabled": false,
      "idle_minutes": 60
    }
  },
  "apps": {
    "enabled": false,
    "static_dir": null
  },
  "network": {
    "allowed_hosts": [],
    "cors_origins": [],
    "ws_allowed_clients": []
  },
  "auth": {
    "jwks_uri": "",
    "audience": "",
    "issuer": ""
  },
  "events": {
    "enabled": true,
    "retention_days": 30,
    "retention_max_rows": 1000000
  },
  "logging": {
    "level": "INFO"
  },
  "tasks": {
    "enabled": false
  },
  "backlog": {
    "enabled": false,
    "max_heavy": 2,
    "attempts": {
      "enabled": false,
      "external_ttl_seconds": 900,
      "reservation_seconds": 900
    }
  },
  "ephemeral": {
    "enabled": false,
    "allow_runtime_in_workflows": false,
    "allowed_providers": ["claude_code"]
  },
  "decisions": {
    "points": {
      "model.route": {"state": "off", "decider": "fixed_table"},
      "effort.route": {"state": "off", "decider": "fixed_table"}
    },
    "on_timeout_ms": 1000,
    "confidence_threshold": 0.7,
    "retention_days": 90
  },
  "model_tiers": {},
  "kiro": {
    "v3_allow_unverified_versions": false
  },
  "act": {
    "enabled": false
  },
  "telemetry": {
    "enabled": false
  },
  "data_foundation": {
    "spawn_edges": {"retention_days": 90},
    "usage": {"retention_days": 90, "poll_seconds": 30}
  }
}
```

Every top-level key is optional — omit any section/key you don't want to override; `ConfigService` fills in built-in defaults.
The `events`, `ephemeral`, `decisions`, `model_tiers`, `kiro` and `tasks` blocks are read outside `ConfigService`, and so is the `backlog` block. See
[Ephemeral agents (`ephemeral`)](#ephemeral-agents-ephemeral) below for every `ephemeral` key,
[Launch decisions](decisions.md#settings) for `decisions` and `model_tiers`,
[Kiro v3 (`kiro`)](#kiro-v3-kiro) for `kiro`,
[Tasks (`tasks`)](#tasks-tasks) for `tasks`, and
[Backlog (`backlog`)](#backlog-backlog) for `backlog`.

## `cao config` CLI

```bash
cao config get terminal.backend       # resolved value (env/file/default applied)
cao config set terminal.backend herdr # persist to settings.json
cao config list                       # every known key, resolved
cao config path                       # absolute path to settings.json
```

## Sections

### Agents (`agents`)

CAO discovers agent profiles by scanning multiple directories, in this order (first match wins):

1. **Local store** — `~/.aws/cli-agent-orchestrator/agent-store/`
2. **Provider-specific directories** — `agents.dirs`, keyed by provider
3. **Extra custom directories** — `agents.extra_dirs`
4. **Built-in store** — bundled with the CAO package

| Key | Provider | Default Path |
|-----|----------|-------------|
| `kiro_cli` | Kiro CLI | `~/.kiro/agents` |
| `claude_code` | Claude Code | `~/.aws/cli-agent-orchestrator/agent-store` |
| `codex` | Codex | `~/.aws/cli-agent-orchestrator/agent-store` |
| `cao_installed` | CAO Installed | `~/.aws/cli-agent-orchestrator/agent-context` |

Override via REST API, Web UI Settings page, `cao config set agents.dirs.<provider> <path>`, or editing `settings.json` directly. Only specified providers are updated; others keep their defaults.

`agents.disabled_dirs` lists configured directories (defaults or extras) the user has toggled **off**: a disabled directory stays listed in Settings but is skipped when scanning for and loading agent profiles, so its profiles leave the active set without removing the path (GH #280/#281). Only paths that match a configured directory are accepted; entries are validated with the same path normalization the scanner uses (`~`, trailing slashes, and symlinks all match). Manage it via the Web UI Settings toggles, `cao config set agents.disabled_dirs '[...]'`, or `settings.json`.

`agents.roles` defines custom [role](../CODEBASE.md) → `allowedTools` bundles, layered on top of the built-in `supervisor` / `reviewer` / `developer` / `workflow_scout` roles.

### Ephemeral agents (`ephemeral`)

Creation and creator-owned launches are opt-in. `assign` and `handoff` launch
creator-owned ephemeral names from the creator terminal.
Only JSON `true` enables the tool. An agent sees it only once its CAO MCP connection
restarts: reconnect it (in Claude Code, `/mcp`, then reconnect the CAO server) or restart the
agent's terminal.

| Setting | Default | Description |
|---------|---------|-------------|
| `enabled` | `false` | Enable ephemeral creation, claims and owner-only HTTP launch. |
| `allow_runtime_in_workflows` | `false` | Allow create from a recorded active YAML or script workflow step. Detection is advisory; a delegated child is not matched. Invalid non-boolean values refuse creates, claims and launches with `policy_config_error:allow_runtime_in_workflows`. |
| `workflow_tool_ceiling` | `["fs_read", "fs_list"]` | Upper bound for declared ephemeral agents in script steps, intersected with the run owner's recorded delegation ceiling and, when present, the request's `caller_id` allowlist. Excess requested tools are refused. Invalid values refuse ephemeral creates, claims and launches (including terminal callers) with `policy_config_error:workflow_tool_ceiling`; only the five supported tool atoms are valid. |
| `allowed_providers` | `["claude_code"]` | Providers permitted for creation; re-checked at every claim. Codex and Kiro (`kiro_cli`) are operator opt-ins. |
| `max_brief_bytes` | `8192` | Maximum UTF-8 bytes after brief normalization. |
| `pending_ttl_seconds` | `900` | Checked at claim; expired names are collected when touched or swept. |
| `claim_lease_seconds` | `60` | Lease from claim to terminal creation. With `model_tier`, `effort` or `provider` set to `"auto"` it must be at least `n * decisions.on_timeout_ms / 1000 + 30`, where `n` counts the fields set to `"auto"`, `provider` included. |
| `max_depth` | `1` | Only integer 1 is supported; ephemeral callers cannot create ephemerals. |
| `min_tier` | `null` | Optional minimum model tier; must not exceed `max_tier` and needs a `default_tier` at or above it. |
| `max_tier` | `null` | Maximum model tier; a ceiling requires a default at or below it and mappings for every permitted tier, from the floor up, and allowed provider. |
| `default_tier` | `null` | Model tier used when the spec omits `model_tier`, resolved once at creation and required to be mapped for every allowed provider. |
| `min_effort` | `null` | Optional minimum reasoning effort; must not exceed `max_effort` and needs a `default_effort` at or above it. |
| `max_effort` | `null` | Maximum reasoning effort; a ceiling requires a default at or below it. |
| `default_effort` | `null` | Reasoning effort used when the spec omits `effort`, resolved once at creation. |
| `provider_route` | `{"equivalent": []}` | Disjoint sets of providers a decider may choose between for a `provider: "auto"` spec. Each set names two or more supported providers that `provider.route` can route to (not `kiro_cli` yet) and must not mix an advisory provider with a hard or sandboxed one; anything else refuses every create and claim with `policy_config_error:provider_route`. With today's providers no set validates. Provisional (#1099). |
| `child_may_delegate` | `false` | Permit the existing ephemeral delegation/workflow tools; never permits ephemeral creation by an ephemeral caller. |
| `max_live_per_session` | `0` | Opt-in cap on the pending, claimed and launched names one session may hold. `0` means no cap; for example, `32` suits a fleet-style supervisor. Collected and expired pending names don't count. |
| `launch_grace_seconds` | `600` | How long periodic sweeps wait after a bind before collecting a launched name with no terminal row. The startup sweep doesn't wait. Rowless live files must also be this old before any sweep deletes them. |
| `sweep_interval_seconds` | `300` | Seconds between periodic sweeps, at most one day. |
| `retention_days` | `14` | Days a collected name's archive and registry row are kept, counted only once its terminal and live files are gone. |

See [Ephemeral agents](ephemeral-agents.md) for status, policy limits, model tier and effort policy,
and lifecycle cleanup; `ephemeral.enabled` defaults to false, and turning it on is the operator's decision.

### Kiro v3 (`kiro`)

Operator-only, read straight from `settings.json` (no environment override). Provisional (#1167).

| Setting | Default | Description |
|---------|---------|-------------|
| `v3_allow_unverified_versions` | `false` | Only JSON `true` lets a Kiro v3 launch run on a kiro-cli version still *pending operator verification*, so an operator can run the live checklist on it. By itself it never admits an unlisted version, and every other v3 check still applies. Each admitted launch logs a warning and carries a `launch_notes` entry. Keep it off otherwise. |

Only `kiro.v3_admission: "observed"` enables [observed admission](kiro-cli.md#observed-admission-operator-only) for eligible unlisted versions on the sealed-home helper path; installed-agent launches and every other setting value keep strict admission.

See [Kiro v3 (preview)](kiro-cli.md#pending-versions-operator-only).

### Skills (`skills`)

Skills (loaded on demand via the `load_skill` MCP tool) are discovered from, in order:

1. **Global skill store** — `~/.aws/cli-agent-orchestrator/skills/`
2. **Extra custom directories** — `skills.extra_dirs`

`skills.extra_dirs` lets you keep a project's skills in the project repo (e.g. `<repo>/.cao/skills`) and register the directory instead of copying/symlinking each skill into the global store.

### Server (`server`)

Timeouts and buffer sizes used by the CAO runtime. All values have safe defaults — only override if you experience timeouts or queue overflows.

| Setting | Default | Description |
|---------|---------|--------------|
| `mcp_request_timeout` | `30` | Seconds to wait for HTTP calls between the MCP server process and the CAO API. Does not apply to a create the server answers only after provider init (`cao launch` without `--headless`, `cao agent handoff`, the `launch_agent` app gesture, `cao-ops` `launch_session` without a message); those waits are sized from `provider_init_timeout` instead. |
| `event_bus_max_queue_size` | `1024` | Max events buffered per subscriber queue in the internal event bus. |
| `provider_init_timeout` | `60` | Seconds to wait for a CLI agent to reach IDLE. On Kiro v3 it also sizes the wait for MCP servers to finish loading before the first task — see [How long CAO waits for MCP servers](kiro-cli.md#how-long-cao-waits-for-mcp-servers). Also the hard outer cap on total time a startup-prompt handler (Claude Code, Kimi, Antigravity, Codex) may run; Codex fails initialisation if a trust or update dialog (or a startup modal still mid-redraw after a short ride-out) is on screen when the cap is reached or after the readiness wait. Overridable per-profile via `provider_init_timeout` in the agent profile — see [Agent Profile Format](agent-profile.md#optional-fields). Client processes also read this value to size how long they wait for a synchronous create, so set it where the client runs too (not only in `cao-server`'s environment) when the two differ, for example a client pointed at another host through `CAO_API_HOST`; `GET /health` reports the value the server is using. When a launch fails this way, CAO keeps any other agents already running in its session ([When a launch fails while it starts](terminal-lifecycle.md#when-a-launch-fails-while-it-starts)). |
| `startup_prompt_handler_timeout` | `20` | Idle gap, in seconds, between consecutive startup prompts (e.g. workspace trust / bypass dialogs, Kimi's upgrade dialog, Antigravity's trust/survey dialogs, Codex's trust and update dialogs). The handler polls and resets this timer each time it answers a prompt; it only starts counting once the FIRST prompt has been handled, so a first dialog arriving later than this value (e.g. a cold/containerized start) is still caught — before any prompt is seen, only `provider_init_timeout` bounds the wait. Once at least one prompt has been handled, the handler exits after this many seconds pass with no further prompt. |
| `state_buffer_max` | `32768` | Bytes of raw terminal output `StatusMonitor` keeps per terminal for raw-path status detection and `GET /terminals/{id}/output` (`mode=full`). Not unbounded scrollback — a long, chatty session is truncated to this trailing window; raise it if a still-pending prompt is getting evicted before it's read back. |

The following file settings apply to new launches of the named provider.
A profile can override each one. To clear a CAO default, find the settings
file with `cao config path` and remove the key from the `server` object.

| Setting | Default | Description |
|---------|---------|-------------|
| `claude_prompt_cache_ttl` | `null` | Main-conversation cache lifetime. Accepts `5m` or `1h`. Requires Claude Code 2.1.242 or later. |
| `claude_auto_compact_tokens` | `null` | Auto-compaction window, at least 100,000 tokens. Claude Code bounds it by the model's context window. Requires Claude Code 2.1.221 or later. |
| `codex_auto_compact_tokens` | `null` | Positive integer token threshold for Codex automatic compaction. |

CAO checks the Claude Code version in the launch pane when either Claude
setting applies. With fish, the probe requires version 3.4.0 or later for
quoted `$(...)` command substitution. [fish 3.4 release notes](https://fishshell.com/docs/3.4/relnotes.html)

CAO names conflicting environment switches in the pane if they disable
caching, force a shorter cache, or disable auto-compaction.
For these options, the corresponding variables in a Claude Code settings
file’s `env` block take precedence over the values CAO passes. See
[Cache lifetime and compaction](agent-profile.md#cache-lifetime-and-compaction)
for profile fields and when to choose a longer cache.

### Memory (`memory`)

| Setting | Default | Description |
|---------|---------|--------------|
| `enabled` | `true` | Master switch for the memory subsystem. |
| `role_family.enabled` | `false` | Opt into local [role-family agent scopes](memory.md#memory-scopes) for ephemeral helpers. |
| `briefing.enabled` | `false` | Opt into [worker briefing packs](memory.md#briefing-a-worker) for local assign and handoff. Nested under `memory.briefing`; no environment override. |
| `receipt.enabled` | `false` | Opt into [worker write receipts](memory.md#worker-write-receipts). Nested under `memory.receipt`; no environment override. |
| `usage_receipt.enabled` | `false` | Opt into [usage receipts](memory.md#usage-receipts): what `memory_recall` returns to agents and which notes they open with `memory_get`. Only a literal `true` turns it on. Nested under `memory.usage_receipt`; no environment override. |
| `store_scope_feedback.enabled` | `false` | Opt into a one-line scope reach description on successful MCP stores and an advisory two-call move (store in project, then forget global only after success) for newly created repository-specific global notes. Set with `cao config set memory.store_scope_feedback.enabled true`. |
| `store_similar.enabled` | `false` | List up to three [similar existing notes](memory.md#memory_store) in the reply to a new note. Nested under `memory.store_similar`; no environment override. |
| `compile_mode` | `"llm"` | `llm` or `append`. `append` skips the LLM wiki-compiler entirely. |
| `parser.lenient` | `true` | Parse header-valid native topics without canonical entry headings. Set to `false` to restore legacy parsing. |
| `recall.v2_fields` | `false` | Add `fact_date`, `edited_at`, `match`, `status`, and `earlier_entries` to recall results. Env override: `CAO_MEMORY_RECALL_V2_FIELDS`. |
| `lifecycle.enabled` | `false` | Opt-in active supersedes exclusion for injection plus recall demotion/labels. Nested under `memory.lifecycle`; env override `CAO_MEMORY_LIFECYCLE_ENABLED`. Read/validation errors leave it off. |
| `injection.clear_on_empty` | `true` | Replace an existing managed provider block with an empty stamped block after a successful retrieval selects no memories. |
| `injection.v1_fixes` | `true` | Enable project-alias traversal, per-scope clipping, and skip-oversized injection hygiene fixes. |
| `injection.write_project_files` | `false` | Opt into legacy provider memory writes under the terminal working directory. By default, CAO delivers memory through the first-message or provider start-prompt route and cleans up its old project-file blocks. |
| `injection.mode` | `v1` | Opt into task-ranked first-message notes with `v2`. |
| `injection.budget_chars` | Provider defaults | JSON map accepting `claude_code`, `codex`, `kiro_cli`, and `default` (Claude Code/Codex 3,000; Kiro CLI 2,000; other providers use `default` at 2,400). Values must be 151–20,000. `cao config get` returns the full effective map, including defaults for omitted providers. |
| `injection.pinned_rules` | `[]` | JSON list of up to six operator-authored one-line rules (at most 300 characters each). |
| `injection.lessons` | `false` | Include up to five agent feedback lines in v2; `memory.learning_enabled=true` also turns lessons on. |
| `ranking.default_sort` | `"recency"` | Default query recall ranking: `recency` preserves hybrid recall, while `bm25` opts into BM25-first results. No-query listings remain recency ordered. Nested under `memory.ranking`. |
| `dream.retention_days` | `7` | Retain only dream-owned staging runs this many days; integer from 0 to 365,000. Live memory files are never swept. |
| `relationships.content_links` | `false` | Opt into parsing same-scope `[[wikilinks]]` and authored `## See Also` links into active `content_link` relationships during store and repair. Env override: `CAO_MEMORY_RELATIONSHIPS_CONTENT_LINKS`. Missing/cross-scope targets remain unlinked and lint-visible. Disabling affects future production only: `memory_related` still shows existing human, compiler, and content-link edges. |
| `supersede.auto` | `false` | Opt into version-pinned same-key replacement reports in append mode; links never supersede. Env override: `CAO_MEMORY_SUPERSEDE_AUTO`. See [Automatic supersede and undo](memory.md#automatic-supersede-and-undo). |
| `entities.enabled` | `false` | Opt into a native-note entity map and the `memory_map` MCP tool. Env override: `CAO_MEMORY_ENTITIES_ENABLED`. Restart the MCP server after changing this switch. See [Entity map](memory.md#memory_map-opt-in). |
| `entities.aliases` | `{}` | Same-kind entity-ID aliases (for example, `{"host:workstation": "host:machine"}`); edit in `settings.json` and run `cao memory repair --apply` after changing aliases. |
| `non_accessing_inspection` | `true` | CLI list/show and HTTP GET memory views skip access counters when on. MCP recall still counts; internal recall defaults to counting but accepts `record_access=false`. Env override: `CAO_MEMORY_NON_ACCESSING_INSPECTION`; read errors leave non-accessing inspection on. |
| `explain_enabled` | `true` | On-demand `cao memory list --query Q --explain` diagnostic. Env override: `CAO_MEMORY_EXPLAIN_ENABLED` (env > file > default). Does not alter recall defaults or gate `sort_by="relevance"`. |
| `flush_threshold` | `0.85` | Context-usage fraction that triggers a memory flush. |
| `compile_timeout_s` | `120.0` | Wall-clock timeout for the wiki compile call. |
| `vault` | `{}` | Validated Obsidian vault source configuration. `CAO_MEMORY_VAULT_ENABLED=false` can disable it but cannot enable an absent or file-disabled configuration. |
| `learning_enabled` | `false` | Opt-in switch for workflow self-learning (outcome capture via `report_outcome` / `/outcomes`). Requires `enabled=true` — a disabled memory subsystem forces learning off. Env override: `CAO_MEMORY_LEARNING_ENABLED`. See [Self-Learning](self-learning.md). |
| `instruction_promotion_enabled` | `false` | Opt-in switch for promoting reinforced lessons into agent profile files (`cao memory promote --apply`). Requires `learning_enabled=true` (promotion ⊂ learning ⊂ memory). Env override: `CAO_MEMORY_INSTRUCTION_PROMOTION_ENABLED`. ⚠️ Promoted lesson text is agent-generated: review every promote diff as an untrusted-instruction change before applying — see [Self-Learning](self-learning.md#phase-2--instruction-promotion). |
| `workflow_journal_capture_output` | `false` | ⚠️ **Security-relevant opt-in, but narrower than it sounds — read the note below this table.** Governs exactly two surfaces: the **event log's** output digest, and the **diagnostics bundle's** output excerpts. Turning it ON adds step output text to those two. It does **not** control the `workflow_run_step` projection, which retains output unconditionally either way. Retained text is size-capped (below) and cleaned through the shared `audit_log` sanitizer — transport hygiene (control-character stripping, size limiting), **not** secret redaction: a credential in a step's output is retained verbatim. |
| `workflow_journal_output_cap_bytes` | `8192` | Per-output byte cap applied when `workflow_journal_capture_output` is on; anything longer is truncated with the shared `[…truncated]` marker. Deliberately above `audit_log`'s 4 KiB per-field cap because a worker step's output is materially larger than a single audit field. Must be `>= 1`. |
| `workflow_journal_retention_days` | `30` | Age bound for the startup retention sweep: a run whose `started_at` is older than this many days is pruned (run row, steps, events, gates, and seq high-water, in one cascade). A run that waits at a gate is never pruned. **`0` DISABLES the age bound** (unlimited) — it does not mean "expire everything". Must be `>= 0`. |
| `workflow_journal_retention_count` | `100` | Run-count bound for the same sweep: runs beyond the most-recent N are pruned. Pruning is the **union** of the two bounds — whichever matches a run first removes it. **`0` DISABLES the count bound** (unlimited) — it does not mean "keep zero runs"; both bounds at `0` makes the sweep a no-op. To remove a specific run, use `DELETE /workflows/runs/{id}` instead. Must be `>= 0`. |

> #### ⚠️ Step output is retained regardless of `workflow_journal_capture_output`
>
> Turning that flag **off does not stop the journal from storing step output.** The
> `workflow_run_step` projection persists each step's full `output_json` and `error`
> text on every state transition, unconditionally, because the resume path and
> `{{steps.<id>.output.<field>}}` templating read them back — gating them would
> break both. Each settled step also stores its final answer in `result_json`, for
> both script and YAML steps, after secret redaction and capped at 32 KiB; the web
> UI's Output tab reads it. The flag governs only the event-log output digest and the
> diagnostics bundle's excerpts.
>
> That retained text is served, in full, by `GET /workflows/runs/{run_id}`. Its only
> protection is a scope requirement (`cao:read`/`cao:write`/`cao:admin`), and that
> requirement is **inert unless you enable authentication**: with no IdP and no
> `CAO_AUTH_LOCAL_TOKEN` configured — the default — the dependency returns the full
> scope set and enforces nothing. A default local CAO server therefore serves step
> output and error text to anything that can reach its port.
>
> Practical consequences:
>
> - Treat a step's output and error text as **retained and readable**, not as gated
>   by a setting. A credential echoed by a step is stored verbatim and returned
>   verbatim; the `audit_log` sanitizer caps size and strips control characters, it
>   does not detect secrets.
> - To limit exposure, enable auth (so the scope gate becomes real), keep the
>   retention bounds tight, and delete runs you no longer need with
>   `DELETE /workflows/runs/{run_id}`.
> - An earlier revision of this table claimed the journal stored "execution metadata
>   only … never prompt text or step output" when the flag was off. That was wrong in
>   the security-relevant direction and is corrected above.

#### Obsidian vault

`memory.vault` is an optional configuration for one managed Obsidian vault,
built by `cao memory vault init`, set as one whole object with
`cao config set memory.vault '<json object>'`, or edited directly in
`settings.json` (subkeys are not settable). It defines the vault
root, mappings from vault-relative folders to memory scopes, and the
CAO-owned managed folder. The environment variable
`CAO_MEMORY_VAULT_ENABLED` can only disable that configuration; it cannot
configure a root, folder mapping, or scope.

See [Obsidian Vault](obsidian-vault.md) for the complete configuration example,
limits, secret-gate behavior, safety model, and maintenance commands.

### Terminal backend (`terminal`)

CAO's default backend is [tmux](tmux.md). [herdr](https://herdr.dev/) is an experimental, opt-in alternative — a terminal-native agent runtime that exposes real-time status events instead of requiring CAO to poll and pattern-match terminal output.

```json
{
  "terminal": {
    "backend": "herdr",
    "herdr_session": "my-session",
    "herdr_auto_start": true
  }
}
```

- `backend`: `"tmux"` (default), `"herdr"` [EXPERIMENTAL], or `"herdr-app"` [EXPERIMENTAL] (see [Herdr app backend](herdr-app.md)).
- `herdr_session`: the herdr session name to connect to (default `"cao"`).
- `herdr_auto_start`: start a missing herdr server (default `true`). Set it to
  `false` when systemd owns herdr; CAO then fails immediately if the configured
  session is unavailable.
- `herdr_app_session`: the herdr-core (`hc`) session the `herdr-app` backend uses (default `"cao"`; env `CAO_HERDR_APP_SESSION`).
- `spawn_mode`: `"window"` (default) or `"pane"` — where a terminal created by
  `assign` / `handoff` lands. See [Watching a fleet in one window](#watching-a-fleet-in-one-window).
- `pane_window`: the window `spawn_mode: "pane"` shares (default `"cao-agents"`).
  The first pane terminal in a session creates it; nothing has to exist first.
- `pane_layout`: how that window is re-arranged after each spawn — `"tiled"`
  (default), `"even-vertical"`, `"even-horizontal"`, or `"none"`. See
  [Choosing a layout](#choosing-a-layout).
- `keep_finished`: keep finished child agents open so you can see what they did,
  for workshops and debugging. Off by default; turn it on with
  `cao config set terminal.keep_finished.enabled true`. Its four keys (`enabled`,
  `idle_window_minutes`, `max_per_session`, `on_cap`), the reaper that cleans kept
  agents up, and what stays unchanged are in
  [Keep finished agents](terminal-lifecycle.md#keep-finished-agents-for-workshops-and-debugging).
  A bad value is refused by `cao config set`, and logged and treated as off when it
  is already in the file. It has no environment variable.
- `idle_timeout`: close child agents that have been idle for `idle_minutes` (1 to
  10080, default 60). Off by default; turn it on with
  `cao config set terminal.idle_timeout.enabled true`. Root terminals, busy agents,
  agents waiting for another agent's reply, agents with pending inbox messages and kept
  agents are never closed. See
  [Close idle agents](terminal-lifecycle.md#close-idle-agents). Bad values are refused
  and treated as off the same way as `keep_finished`. It has no environment variable.

Select a backend for a single run without touching `settings.json`:

```bash
cao-server --terminal herdr
```

`--terminal` (CLI flag) beats `CAO_TERMINAL_BACKEND` (env var) beats `terminal.backend` (file) beats the `"tmux"` default — the standard precedence chain. See [herdr.md](herdr.md) for herdr-specific setup, viewing/attaching, and troubleshooting.

#### Watching a fleet in one window

By default each terminal gets a tmux window of its own, so watching several
agents means cycling through windows and a drifting agent is easy to miss.
`spawn_mode: "pane"` puts every terminal into one window as a pane instead, so
the whole fleet is visible at once and an agent can be interrupted where it
sits. Panes are re-tiled after each spawn, so the window stays readable as the
fleet grows.

```json
{
  "terminal": {
    "spawn_mode": "pane",
    "pane_window": "cao-agents",
    "pane_layout": "tiled"
  }
}
```

#### Choosing a layout

`pane_layout` names the arrangement, not the split. There is no separate
split-direction setting because `select-layout` overrides the direction a pane
was split in: split sideways, lay out `even-vertical`, and the panes are stacked
regardless. The split still follows the layout's axis, because tmux refuses a
split for want of room along the axis being *split* rather than the one the
layout settles on.

| `pane_layout` | Arrangement | Use when |
|---|---|---|
| `tiled` (default) | grid, re-balanced each spawn | watching a fleet — it holds the most panes |
| `even-vertical` | full-width rows | output is wide; reading long lines matters more than agent count |
| `even-horizontal` | full-height columns | following a few agents' scrollback side by side |
| `none` | tmux's own behaviour — each split halves the last pane | you arrange the window yourself |

The layout also decides how many agents fit before the window is full, and the
one that does not fit becomes a window of its own with a warning. `tiled` holds
by far the most, because it grows in both directions; `even-vertical` and
`even-horizontal` are bounded by the rows or columns a pane needs along one
axis; `none` is the lowest of all, since each split halves the pane it came from.

That ceiling is lower than it looks on a small terminal and it is not a fixed
number -- it moves with the window size, the tmux version, and anything in
`tmux.conf` that costs a row, such as the status line or pane borders. Measure
it for a given setup rather than trusting a figure:

```bash
# -L keeps this off the server your own sessions live on; the name is unique to
# this run, nothing past the && happens unless this run created the session, and
# the cleanup names that session rather than tearing the server down.
s="cao-cap-$$"
tmux -L cao-cap new-session -d -s "$s" -x 80 -y 24 && {
  while tmux -L cao-cap split-window -v -t "$s" 2>/dev/null; do
    tmux -L cao-cap select-layout -t "$s" even-vertical >/dev/null
  done
  tmux -L cao-cap list-panes -t "$s" | wc -l
  tmux -L cao-cap kill-session -t "$s"
}
```

`tiled` is the default because a fleet is what pane mode is for; the others trade
capacity for a shape that suits fewer agents.

A terminal that shares a window cannot be identified by that window's name, so
each pane carries its terminal name in the `@cao_terminal` pane option and
every lookup resolves through it. Set that option only at pane scope — pane
options inherit from window options, and a value set globally would make every
pane answer to the same name.

That name is also what the window shows. The first pane terminal turns on
`pane-border-status` for `pane_window` and formats the border with the mark, so
every pane is captioned with the terminal running in it. The caption reads the
mark rather than the pane title because a program in the pane can set its own
title: an agent whose TUI does that turns a title-based caption into whatever
the agent wants, while the mark is out of its reach.

Both options are set on `pane_window` alone, and only when that window carries
no `pane-border-status` of its own -- so a window you arranged yourself keeps
its borders, `pane-border-status off` stays off, and a window CAO opened before
this existed is captioned on the next spawn into it rather than never. A pane
you split by hand carries no mark and is captioned with its index. The captions
cost one row per pane, which counts against the capacity above.

`pane_window` does not have to exist: the first pane-mode terminal in a session
creates it and takes its first pane, and the ones after it split that window.

A window only holds so many panes before tmux refuses for want of space. That
terminal is created as a window of its own instead, and a warning says so — the
spawn is not failed. Other failures, such as a name already taken or a refused
working directory, are reported rather than worked around.

The name is a label, not an authenticated identity: anything that can reach the
tmux socket can set the same mark. Agents are not isolated from each other here,
so this is in line with the rest of the backend rather than a new exposure.

#### Browser terminals in pane mode

A web terminal (the Workspace tab, or the Agents tab overlay) on a pane-mode
agent shows the **whole** `pane_window`, every agent's pane tiled, with that
agent's pane selected. Two web terminals on agents of the same window therefore
show the same tiled window, not one agent each; window mode gives each terminal
its own window.

**Keys** reach only the agent the terminal belongs to. tmux keeps one active
pane per window, not per client, so cao-server selects the terminal's pane
before every input it forwards and holds that window until tmux has read the
input, so a paste in one terminal and a key in another cannot interleave. Input
that ends in Escape, Alt+[, Alt+] or Alt+Shift+P holds the window a little
longer: tmux keeps these as a partial key until its `escape-time` runs out (10
ms by default since tmux 3.5, 500 ms before), in case more of an escape sequence
follows, and only then delivers them to the pane that is active. (Alt+Shift+P is
a partial key only in the first seconds after a terminal attaches, while tmux
waits for the answer to one of its own terminal queries; it holds the window
every time, which costs only the short wait below.) So after such a key, other
web terminals on the same window wait before their next key, and a terminal
opened on that window in that time selects its pane only afterwards. The wait
lasts until `escape-time` has run out after the sending terminal's last such
key, counted as at least 500 ms. So with an `escape-time` of 500 ms or less
(tmux's defaults) it is about half a second after a single such key; with a
longer `escape-time` it is that long. It is also longer while that terminal
keeps sending such keys (Escape held down, for example). The sender's next key
does not end the wait early: cao-server cannot tell whether that key completes
the escape sequence or extends it, and tmux's timer keeps running from the first
byte. The terminal that sent the key does not wait. Input whose pane cannot be
selected is dropped rather than sent to whichever pane is active, and a terminal
whose pane cannot be found is not attached.

**The mouse** works as it does in tmux: a click or the wheel acts on the pane
under the pointer, even another agent's tile. A click makes that pane the
active one; your next key goes to your own agent again. The wheel goes to the
program in the pane under the pointer if that program uses the mouse or (since
tmux 3.6) is in the alternate screen, as full-screen agent CLIs usually are.
Otherwise it puts that pane into copy mode, where it reads keys as copy-mode
commands, so an agent scrolled that way does not see what is typed to it until
copy mode ends: press `q` in that agent's terminal (or scroll back to the
bottom).

One case is outside cao-server's reach: selecting another pane by hand, from a
real terminal attached to the same window, in the instant between cao-server's
selection and tmux reading the input. Work in a different window, or in window
mode, if you drive pane-mode agents from a real terminal while typing to them
from the browser.

### MCP Apps (`apps`)

Default-off. See [../src/cli_agent_orchestrator/ext_apps/apps.py](../src/cli_agent_orchestrator/ext_apps/apps.py) for the `ui://cao/*` MCP App resource surface this gates.

| Setting | Default | Description |
|---------|---------|--------------|
| `enabled` | `false` | Enables the MCP Apps surface (dashboard/agent/event-stream views + app tools + topology widget). |
| `static_dir` | `null` | Override for the built `apps_static/` directory (packaged/dev-tree locations are tried automatically otherwise). |

### Outward actions (`act`)

| Setting | Default | Description |
|---------|---------|--------------|
| `enabled` | `false` | Turns on [`cao act`](act.md), which measures a push or a pull request and saves proposals for a person. It sends nothing. Only `true` or `false`. There is no environment variable for it. |

### Claude Code's own telemetry (`telemetry`)

`telemetry.enabled` (default `false`, no environment variable) keeps the metadata of the log records of
the Claude Code agents that CAO launches in a local file. cao-server then starts
`cao-telemetry-receiver` within about a minute. See [telemetry](telemetry.md).

### Data Foundation (`data_foundation`)

Lineage and token usage ([design](design/data-foundation-p0.md)). Lifecycle events are the `events` block above ([event-store.md](event-store.md)).

| Setting | Default | Description |
|---------|---------|--------------|
| `spawn_edges.retention_days` | `90` | Days, counted from when a launch started, that its lineage row is kept once the launch has ended. `0` keeps them forever. A live launch keeps its row whatever its age, so a launch that ran longer than the window loses its row at the first prune after it ends. An ended launch also keeps its row while a kept row names it as the parent, so the chain above a live agent stays whole. Pruned at startup. |
| `usage.retention_days` | `90` | Days that usage rows are kept, counted from when their launch ended. `0` keeps them forever. A live launch keeps all its rows. Pruned at startup and daily. A server start also reads past launches inside this window, so the first start after an upgrade fills in their usage where the transcripts still exist. |
| `usage.poll_seconds` | `30` | Seconds between reads of the transcripts. `0` turns reading off. |

`spawn_edges` rows are written on every launch. No setting turns them off. They hold ids, the spawn primitive, the parent or root reason and trace ids, never message content.

`agent_usage` holds one row per model request of a Claude Code launch: the model, the token counts, the tool names and how far the transcript was read. `cao-server` reads them from the session's transcript, and its subagents' transcripts, under `~/.claude/projects` (or `CLAUDE_CONFIG_DIR/projects`, as set for the server). It never stores prompts, tool arguments or output. A missing optional count is `NULL`, not `0`, and a launch of any other provider has no rows. `cost_usd` is always `NULL` for now.

### Network (`network`) — env-var only

> **`network.*` keys in `settings.json` are schema-only and have no runtime effect yet.** `constants.py` builds `CORS_ORIGINS` / `ALLOWED_HOSTS` / `WS_ALLOWED_CLIENTS` as module-level lists at import time, and Starlette's CORS/TrustedHost middleware are instantiated once at server startup holding a reference to those exact list objects (`add_local_cors_origins` depends on this reference semantics). Only the `CAO_ALLOWED_HOSTS` / `CAO_CORS_ORIGINS` / `CAO_WS_ALLOWED_CLIENTS` / `CAO_WS_ALLOWED_ORIGINS` / `CAO_FORWARDED_ALLOW_IPS` env vars are read — directly in `constants.py`, not through `ConfigService`. Routing these through the unified config would require either a live-invalidation path for the middleware's list references or restructuring how the middleware is wired; both are out of scope for this PR.

`cao-server` is a local-only service by default. These env vars **extend** (not replace) the loopback-only built-in defaults, so loopback access is preserved even when set.

| Env var | Extends | Use case |
|---|---|---|
| `CAO_ALLOWED_HOSTS` | `ALLOWED_HOSTS` (Host header allowlist for `TrustedHostMiddleware`) | Fronting cao-server with a reverse proxy at a non-localhost hostname. |
| `CAO_CORS_ORIGINS` | `CORS_ORIGINS` (browser origins permitted by CORS) | Serving the web UI from a non-default port or origin. |
| `CAO_WS_ALLOWED_CLIENTS` | `WS_ALLOWED_CLIENTS` (client IPs permitted to attach to the PTY WebSocket) | Running `cao-server` inside Docker (host browser arrives via a bridge IP). |
| `CAO_WS_ALLOWED_ORIGINS` | `WS_ALLOWED_ORIGINS` (extra browser `Origin`s permitted to attach to the PTY WebSocket) | Serving the terminal viewer from a page whose origin **differs** from the cao-server host (a separate reverse-proxy hostname or dashboard). |

> **Security note:** an accepted WebSocket PTY connection grants full
> read/write access to a running agent terminal. When authentication is enabled
> by `CAO_AUTH_JWKS_URI` or `AUTH0_DOMAIN`, attachment requires a valid bearer
> token granting `cao:write` or `cao:admin`. These are existing CAO scopes;
> `cao:read` alone is not sufficient. With neither variable set, no token is
> required. Only add client IPs you actually trust to `CAO_WS_ALLOWED_CLIENTS`,
> and do not expose the endpoint to untrusted networks. Authentication does
> not replace the client-IP or Origin checks, and widening either allowlist
> does not bypass authentication. See the [Auth settings](#auth-auth--env-var-only)
> and [PTY WebSocket contract](api.md#pty-websocket) for configuration, token
> transports, and refusal outcomes.
>
> The endpoint also enforces an **Origin** check to block cross-site WebSocket hijacking (CWE-1385): a browser page that is not same-origin with the cao-server host (and not in `CAO_WS_ALLOWED_ORIGINS`) is refused. Same-origin viewers — including the bundled UI, imported-app deployments (`uvicorn cli_agent_orchestrator.api.main:app`), and dynamic reverse-proxy / Codespaces hostnames — pass this Origin check without extra Origin configuration, because the check accepts any `Origin` whose authority equals the request `Host` (itself validated by `TrustedHostMiddleware`). Passing that check does not bypass the token requirement when authentication is enabled. `CAO_WS_ALLOWED_ORIGINS` is only for *genuinely cross-origin* viewers; a literal `*` disables the Origin check. Note that `CAO_CORS_ORIGINS="*"` does **not** disable it — PTY access is more sensitive than ordinary CORS reads, so the escape hatch is the dedicated `CAO_WS_ALLOWED_ORIGINS="*"`.

### Auth (`auth`) — env-var only

> **`auth.*` keys in `settings.json` are schema-only and have no runtime effect yet.** `security/auth.py` is the actual authentication *enforcement* boundary (not a UX gate) and is deliberately kept on direct `os.getenv` reads in this PR, to avoid changing security-critical resolution behavior. Only the env vars below are honored.

Default-off auth core; see [security/auth.py](../src/cli_agent_orchestrator/security/auth.py). Auth activates in one of two opt-in modes:

- **IdP mode** — `CAO_AUTH_JWKS_URI` (or `AUTH0_DOMAIN`) is set. Bearer tokens are RS256 JWTs verified against the IdP's JWKS (signature, issuer, audience, expiry); scopes come from the token's claims.
- **Local-token mode** — no IdP, but `CAO_AUTH_LOCAL_TOKEN` is set. Every request to a scope-gated route, the PTY WebSocket handshake and the AG-UI stream must present that value as a bearer (`Authorization: Bearer <token>`, or the documented query parameter where a header cannot be set); the value is compared after trimming surrounding whitespace, and a blank value leaves auth off. A match grants the full scope set; a missing or different token is refused with HTTP 401 (close code 4401 on the WebSocket). The one other credential is the run token of a workflow script, which `POST /terminals/run-step` alone accepts (see the note on workflow scripts below). The comparison is constant-time. This is the single-operator control for a workstation shared with other local users or agents: one exported variable both switches enforcement on and is the credential CAO's own clients (the MCP servers and orchestration helpers) forward, so nothing else needs configuring. Two things follow from that design. It is **all-or-nothing**: a shared secret carries no claims, so a match grants every scope and there is no read-only local token; use an IdP when you need `cao:read` without `cao:write`. And the credential is **inherited by every agent pane**: the server copies its `CAO_*` environment into each new tmux pane so the in-pane `cao-mcp-server` can authenticate its own calls, which means any agent process can read `CAO_AUTH_LOCAL_TOKEN`. That grants an agent no API access it did not already have (the default posture is unauthenticated), but it does turn the token into something a compromised agent can exfiltrate. Rotate it if an agent pane is ever exposed to untrusted input you would not want holding a write credential.

> **Default posture.** With none of the three variables set, the API performs no authentication or authorization at all: every scope dependency returns the full scope set and never inspects the request. The server binds to loopback by default, so the trust boundary is *the host*, not *the user* — any other process or local account on the machine can reach every endpoint, including keystroke injection into agent terminals. That is intentional for a single-user workstation and it is why the local-token mode exists for anything else. A few routes stay open in every mode because they carry no session or terminal state: `/health`, the API documentation (`/docs`, `/redoc`, `/openapi.json`), the OAuth discovery document, the agent-profile schema and template metadata and their validate/preview endpoints, and the static topology-widget assets.
>
> **Clients.** Every CAO client presents the bearer in either mode. The `cao agent` subcommands, the MCP servers and the workflow orchestration helpers forward `CAO_AUTH_LOCAL_TOKEN` on their internal calls; the `cao` CLI's own HTTP calls (`cao launch`, `cao session`, `cao terminal`, `cao workflow`, `cao info`, `cao shutdown` and the polling behind them) go through `utils/api_http.py`, which attaches `CAO_AUTH_LOCAL_TOKEN` from the CLI's environment to requests aimed at this node's `API_BASE_URL` and to nothing else, and turns a `401` with no token configured into an error that names the variable. Export the same `CAO_AUTH_LOCAL_TOKEN` the server was started with (local-token mode), or a machine token from the IdP with the scopes the command needs, in the shell that runs `cao`. The bundled Web UI takes its token from the URL fragment (`http://127.0.0.1:9889/#token=<token>`; the fragment is moved into `sessionStorage` and stripped from the address bar before anything renders, so it never reaches the server as part of a URL) or from the **Server Access Token** field on the Settings page; it is held for that browser tab only, sent as `Authorization: Bearer` on every request, as `?token=` on the terminal WebSocket handshake and as `?access_token=` on the workflow event stream (both query parameters are redacted from the access log). With no token set, every client sends exactly what it sent before.

> **Workflow scripts.** A script that `cao workflow run` starts is the one client that does not present `CAO_AUTH_LOCAL_TOKEN`. The server starts the script with an environment it builds itself, and no `CAO_AUTH_*` variable is in it: the operator's token usually grants `cao:admin`, and the server must not hand a script a credential that can approve a workflow plan. When authentication is on, in either mode, the server gives each script run a **run token** in `CAO_WORKFLOW_RUN_TOKEN`, and the `cao_workflow` package sends it. The server accepts a run token on `POST /terminals/run-step` only, and only for the run and generation it was issued for. The token is kept in the server's memory and stops working when the script exits, when the run is cancelled or resumed, and when the server restarts. See [Servers with API authentication](workflow-scripts-authoring-guide.md#servers-with-api-authentication).
>
> **This is not a sandbox.** The run token limits what the server *gives* a script, not what a script can *take*. A script runs as the same OS user as `cao-server`, so it can read the server's own environment, `CAO_AUTH_LOCAL_TOKEN` included (from `/proc/<pid>/environ` on Linux, or with `ps` on macOS), and it can write CAO's files under `CAO_HOME_DIR` directly. Treat a script you approve as code that runs with your rights. A server whose environment holds no `CAO_AUTH_LOCAL_TOKEN` (an identity provider with no local token set) has no operator token there to read.

| Env var | Description |
|---------|--------------|
| `CAO_AUTH_JWKS_URI` | Generic IdP JWKS endpoint (IdP mode). |
| `CAO_AUTH_AUDIENCE` | Expected token audience (IdP mode). |
| `CAO_AUTH_ISSUER` | Issuer advertised by the RFC 9728 PRM endpoint (IdP mode). |
| `CAO_AUTH_LOCAL_TOKEN` | Alone: the shared-secret bearer that activates local-token mode. With an IdP: the machine JWT CAO's own clients forward on internal calls. Generate with `openssl rand -hex 32`; treat it as a write credential. |

### Logging (`logging`)

| Setting | Default | Description |
|---------|---------|--------------|
| `level` | `"INFO"` | Log level for the CAO server log file. |

### Tasks (`tasks`)

`settings.json` can contain `{"tasks": {"enabled": true}}` to turn on
task routes and MCP tools. The default is false; a missing, malformed, or
unreadable setting fails closed. Restart the MCP server after changing it.
The default resolved config output is unchanged; this option is read from
the settings file directly. See [task records](tasks.md).

### Backlog (`backlog`)

Set `"backlog": {"enabled": true}` alongside `"tasks": {"enabled": true}` in
`settings.json`, then restart the server. Backlog defaults to off. With tasks
off, backlog status reports `tasks_required` and the other routes and
refresh loop stay disabled. The server creates the additive backlog schema
only when both flags are on. Disabling backlog leaves earlier data in place.

The flag is read directly from the settings file. The default config output
stays the same. `events.enabled` controls the optional journal mirror
independently. See [manual backlog](backlog.md).

`backlog.attempts.enabled` (default off) turns on
[external attempts](backlog.md#external-attempts). Only the exact value `true`
turns it on, and it takes effect only when the backlog is effective.
`backlog.attempts.external_ttl_seconds` (default 900, an integer from 60 to
86400) sets how long an observation keeps an attempt active. An out-of-range
or non-integer value turns attempts off, and status reports
`invalid_settings`. `backlog.attempts.reservation_seconds` (default 900, an
integer from 60 to 3600) is how long a started attempt waits for its task to be
assigned. `backlog.max_heavy` (default 2, an integer from 0 to 16) caps live
heavy attempts per workplace. Out-of-range values for either behave the same
way. `backlog.mcp.enabled` (default off; only the exact value `true`) lets
agents file backlog requests with `caller_id` and registers the four backlog MCP
tools, and it takes effect only while attempts are effective in a local
installation ([agents and MCP](backlog.md#agents-and-mcp)). The
`backlog.wake` block (default off) turns on [wakes](backlog.md#wakes), as a dry run or for real;
it needs effective attempts, and `"mode": "on"` also needs `backlog.mcp.enabled`. In `on`, `backlog.wake.message` (default
`false`) also [sends an idle conductor a message](backlog.md#waking-an-idle-conductor). With a mode of `dry_run` or `on`, a bad value in it,
an unknown mode, or a `wake` value that isn't an object reports
`"wake": "invalid_settings"` and behaves as off. None of these
settings appears in the config output. Restart the server, and the MCP server,
after a change.

## Environment variable reference

### Wired through ConfigService

Every `CAO_*` variable below maps 1:1 to a `settings.json` key and is resolved through the standard precedence chain — the env var beats the file, and both lose to an explicit CLI flag where one exists. Setting either the env var or the `settings.json` key has a real runtime effect.

| Env var | Config path | Type |
|---|---|---|
| `CAO_TERMINAL_BACKEND` | `terminal.backend` | str |
| `CAO_HERDR_SESSION` | `terminal.herdr_session` | str |
| `CAO_HERDR_AUTO_START` | `terminal.herdr_auto_start` | bool |
| `CAO_TERMINAL_SPAWN_MODE` | `terminal.spawn_mode` | str |
| `CAO_TERMINAL_PANE_WINDOW` | `terminal.pane_window` | str |
| `CAO_TERMINAL_PANE_LAYOUT` | `terminal.pane_layout` | str |
| `CAO_MCP_APPS_ENABLED` | `apps.enabled` | bool |
| `CAO_MCP_APPS_STATIC_DIR` | `apps.static_dir` | str |
| `CAO_SPAWN_EDGES_RETENTION_DAYS` | `data_foundation.spawn_edges.retention_days` | int (default 90, `0` = forever) |
| `CAO_USAGE_RETENTION_DAYS` | `data_foundation.usage.retention_days` | int (default 90, `0` = forever) |
| `CAO_USAGE_POLL_SECONDS` | `data_foundation.usage.poll_seconds` | int (default 30, `0` = off) |
| `CAO_LOG_LEVEL` | `logging.level` | str |
| `CAO_MEMORY_ENABLED` | `memory.enabled` | bool |
| `CAO_MEMORY_RECALL_V2_FIELDS` | `memory.recall.v2_fields` | bool |
| `CAO_MEMORY_LIFECYCLE_ENABLED` | `memory.lifecycle.enabled` | bool |
| `CAO_MEMORY_SUPERSEDE_AUTO` | `memory.supersede.auto` | bool |
| `CAO_MEMORY_ENTITIES_ENABLED` | `memory.entities.enabled` | bool |
| `CAO_MEMORY_RELATIONSHIPS_CONTENT_LINKS` | `memory.relationships.content_links` | bool |
| `CAO_MEMORY_NON_ACCESSING_INSPECTION` | `memory.non_accessing_inspection` | bool |
| `CAO_MEMORY_EXPLAIN_ENABLED` | `memory.explain_enabled` | bool |
| `CAO_MEMORY_COMPILE_MODE` | `memory.compile_mode` | str (`llm`/`append`) |
| `CAO_MEMORY_FLUSH_THRESHOLD` | `memory.flush_threshold` | float |
| `CAO_MEMORY_VAULT_ENABLED` | `memory.vault.enabled` | bool (disable-only) |
| `CAO_MCP_REQUEST_TIMEOUT` | `server.mcp_request_timeout` | int |
| `CAO_EVENT_BUS_MAX_QUEUE_SIZE` | `server.event_bus_max_queue_size` | int |
| `CAO_PROVIDER_INIT_TIMEOUT` | `server.provider_init_timeout` | int |
| `CAO_STARTUP_PROMPT_HANDLER_TIMEOUT` | `server.startup_prompt_handler_timeout` | int |

The full table lives in `ConfigService.ENV_REGISTRY` (`services/config_service.py`) — the source of truth this doc mirrors.

### Env-var only (settings.json value not yet honored)

These map to `network.*` / `auth.*` schema paths for documentation purposes, but only the env var is actually read — see the "env-var only" notes in the [Network](#network-network--env-var-only) and [Auth](#auth-auth--env-var-only) sections above for why.

| Env var | Config path | Type |
|---|---|---|
| `CAO_AUTH_JWKS_URI` | `auth.jwks_uri` | str |
| `CAO_AUTH_AUDIENCE` | `auth.audience` | str |
| `CAO_AUTH_ISSUER` | `auth.issuer` | str |
| `CAO_ALLOWED_HOSTS` | `network.allowed_hosts` | comma-separated list |
| `CAO_CORS_ORIGINS` | `network.cors_origins` | comma-separated list |
| `CAO_WS_ALLOWED_CLIENTS` | `network.ws_allowed_clients` | comma-separated list |
| `CAO_WS_ALLOWED_ORIGINS` | `network.ws_allowed_origins` | comma-separated list |

### Launch decisions

`CAO_DECISION_MODEL_ROUTE`, `CAO_DECISION_EFFORT_ROUTE`, `CAO_DECISION_PROVIDER_ROUTE`,
`CAO_DECISION_TASK_FEATURES`, `CAO_DECISION_ON_TIMEOUT_MS` and
`CAO_DECISION_CONFIDENCE_THRESHOLD` are read by the decision settings loader, not through
`ConfigService`, and override the `decisions` block of `settings.json`. The chain above does not
apply as written: `cao-server --decision <point>=<state>` sets the matching point-state variable
(`CAO_DECISION_MODEL_ROUTE`, `CAO_DECISION_EFFORT_ROUTE`, `CAO_DECISION_PROVIDER_ROUTE` or
`CAO_DECISION_TASK_FEATURES`), so the flag and that variable are one layer, and the server keeps
the values it started with until it restarts. `decisions.match`, the local model catalog, has no
environment override. See [Launch decisions](decisions.md#settings) and
[Matching helpers to models](decisions.md#matching-helpers-to-models).

### Not yet routed through ConfigService

The event settings loader reads these overrides before the `events` block in
`settings.json`; empty values are ignored, and invalid values log a warning
and fall back to the file or built-in default.

| Env var | Config path | Type |
|---|---|---|
| `CAO_EVENTS_ENABLED` | `events.enabled` | bool (`true`/`false`/`1`/`0`) |
| `CAO_EVENTS_RETENTION_DAYS` | `events.retention_days` | positive int |
| `CAO_EVENTS_RETENTION_MAX_ROWS` | `events.retention_max_rows` | positive int |

`events.retention_max_rows` is capped at SQLite's maximum signed integer
(`2**63-1`); the retention sweep caps `events.retention_days` at 365,000.

A number of other `CAO_*` variables (runtime/process-identity vars like `CAO_TERMINAL_ID`, `CAO_SESSION_NAME`, `CAO_WORKFLOW_RUN_ID`; provider-tuning vars like `CAO_HERMES_*`, `CAO_AGENTS_DIR`, `CAO_API_HOST`/`CAO_API_PORT`, `CAO_PYTE_STATUS`, `CAO_EAGER_INBOX_DELIVERY`; and `CAO_AUTH_LOCAL_TOKEN`) are still read ad hoc via `os.getenv` at their call sites, mostly in `constants.py`, `mcp_server/server.py`, `security/auth.py`, and the `providers/*` modules. These were deliberately left out of this pass to keep the diff scoped to the two surfaces issue #357 named explicitly (`settings.json` + `config.json`); folding them into the registry is a natural follow-up but not required for config unification.

| Env var | Default | Type | Purpose |
|---|---|---|---|
| `CAO_HOME_DIR` | `~/.aws/cli-agent-orchestrator` | str (path) | Base directory for all CAO state. See [Data directory](#data-directory-cao_home_dir) above. |
| `CAO_INBOX_HOLD_WARNING_MINUTES` | `10` | float (minutes) | How long an open dialog may hold a terminal's inbox messages on the herdr backends before the server log gets one WARNING. A value that is not a positive number is ignored. It never causes a delivery. See [Inbox delivery](inbox-delivery.md). |
| `CAO_INSTANCE_LABEL` | *(none)* | str | A short name for this server, such as `Cluster Mode`. `GET /health` reports it as `instance_label`, and the web UI shows it beside the title and in the browser tab, so two open UIs (a local server and a cluster supervisor) can be told apart. Display only. `/health` is open in every auth mode, so anyone who can reach the server can read it: do not put anything private in it. |

Rendered-screen status detection adds `CAO_PYTE_STATUS` (default `true`) and `CAO_PYTE_MIDBURST_PROBE_S` (default `1.0`, the minimum interval between mid-burst PROCESSING probes; see [Event-Driven Architecture](event-driven-architecture.md#status-monitor-servicesstatus_monitorpy--publisher--consumer)), both read in `constants.py`. The pipe-pane liveness watchdog (issue #388, `services/fifo_reader.py`) adds seven more of these ad-hoc vars, read directly via `_env_int`/`_env_float` in `constants.py` rather than through `ConfigService` — they have no `settings.json` mapping like the rows in the table above (`CAO_PIPE_LIVENESS_CHECK_INTERVAL_S` reads through `_env_positive_float` and `CAO_PIPE_LIVENESS_FRAME_MATCH_MIN_FOLDED` through `_env_positive_int`, and both replace a non-positive value with the default; the rest read via `_env_int`/`_env_float`):

| Env var | Default | Type | Purpose |
|---|---|---|---|
| `CAO_PIPE_LIVENESS_CHECK_INTERVAL_S` | `4.0` | float | How often the watchdog compares live pane content against FIFO delivery, per enrolled terminal. |
| `CAO_PIPE_LIVENESS_TAIL_LINES` | `80` | int | Lines of live pane content compared each check (`capture-pane` tail size). |
| `CAO_PIPE_LIVENESS_STALL_CHECKS` | `2` | int | Consecutive diverging checks required before re-arming a stalled forwarder. |
| `CAO_PIPE_LIVENESS_MAX_REARM_FAILURES` | `5` | int | Consecutive failed re-arm attempts before the watchdog gives up on a terminal. |
| `CAO_PIPE_LIVENESS_COLD_START_GRACE_S` | `3.0` | float | Grace period after a terminal is registered before a FIFO that has never delivered a single byte is treated as a cold-start stall (harness-control#93) instead of "still booting". |
| `CAO_PIPE_LIVENESS_MAX_COLD_START_ATTEMPTS` | `5` | int | Consecutive cold-start re-arm attempts (rearm() succeeded but the pipe still never delivered) before the watchdog gives up on a terminal — a separate failure class and counter from `CAO_PIPE_LIVENESS_MAX_REARM_FAILURES`, which only counts rearm() raising. |
| `CAO_PIPE_LIVENESS_FRAME_MATCH_MIN_FOLDED` | `32` | int | Minimum folded (whitespace-stripped) length below which the whitespace-folded fallback match may not decide that the FIFO side reached the pane; an exact row match of the whole pane or of two or more non-blank rows is trusted without it. A non-positive value falls back to the default (read via `_env_positive_int`, so `0` cannot disable the floor). Guards against a short pane tail (a lone prompt row) coinciding with stale FIFO content and hiding a stall. Text that is new since the last healthy check needs no minimum: it has to be at the end of what the pipe carried since then. So if a pipe dies after such output and the lost text only matches that end, the stall stays hidden until the pane shows something different. |

The `cao fleet` / `cao worker` commands ([control planes](control-planes.md#remote-fleets)) add two more, read directly in `utils/fleet.py`. They are the only configuration those commands take, and neither has a default: without both, every leaf exits with `No fleet configured.` rather than falling back to the local server.

| Env var | Default | Type | Purpose |
|---|---|---|---|
| `CAO_ELASTIC_BROKER_URL` | *(none)* | str (URL) | Base URL of the fleet's worker broker, e.g. `http://127.0.0.1:9890` after a port-forward. |
| `CAO_ELASTIC_BROKER_TOKEN` | *(none)* | str | Shared secret sent as `X-CAO-Broker-Token`. It authorizes releasing workers and sending input to their agents, so treat it as a write credential. |

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/settings/agent-dirs` | Get current agent directories (merged with defaults) |
| `POST` | `/settings/agent-dirs` | Update agent directories |
| `GET` | `/settings/skill-dirs` | Get the global skill store path and extra skill directories |
| `POST` | `/settings/skill-dirs` | Set extra custom skill directories |
| `GET` | `/settings/memory` | Whether the memory subsystem is enabled |

See [api.md](api.md) for the full API reference.

## Migrating from the old two-file setup

Previously, `terminal_backend` / `herdr_session` lived in a separate `~/.aws/cli-agent-orchestrator/config.json`, read inline by `backends/factory.py`. On first read after upgrading, if `config.json` exists and `settings.json` has no `terminal` section yet, `ConfigService` copies `terminal_backend` → `terminal.backend` and `herdr_session` → `terminal.herdr_session` into `settings.json` and logs the move once. `config.json` is left on disk untouched but is no longer read afterward — it is deprecated.
