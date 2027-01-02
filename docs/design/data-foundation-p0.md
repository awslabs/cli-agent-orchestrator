# Data Foundation P0 (item 0): durable lineage, event store, per-agent tokens

Status: PR1 ships `spawn_edges` lineage and the `terminal.created` parent. The durable event store part of this design (sections 3.2, 5, the `events` rows of 6, 8 and 9, and test 6 of 10) is **superseded by #1658**, which merged the `cao_events` journal (see [event-store.md](../event-store.md)). See 12.0. The Claude Code half of PR2 is built (section 13, #2119); the rest of PR2 and PR3 are design only.
Branch: `feat/data-foundation`. Sections 2-11 were written against `origin/main` 9dea5495: their `file:line` citations are to that commit and are not refreshed to later heads (use the symbol names). Section 12 lists where PR1 differs from this design and why; a passage of sections 4-10 that PR1 does not ship is marked **Superseded** with a pointer to its 12.1 or 12.1b row.
Source of the ask: *CAO Product Direction: Multi-Layer Teams*, section 7, item 0, and section 8 ("These three pull requests start the work").

Paths are relative to `src/cli_agent_orchestrator/` unless they start with `test/`, `examples/` or `docs/`.

## 1. Done when (from the direction doc)

> A team run survives a server restart. Every agent has a parent link. Tool calls and tokens are stored per agent.

This design meets each clause like this:

| Clause | Met by | PR |
|---|---|---|
| Team run survives a server restart | Existing terminal reattach and workflow journal (section 6), plus durable `spawn_edges` that a restart no longer erases. **Superseded** for `events`: the durable event history is #1658's `cao_events` journal (12.0) | PR1 (`spawn_edges`), #1658 (events) |
| Every agent has a parent link | One `spawn_edges` row per launch, with a parent or an explicit root reason (sections 3 and 4). A structural test enforces it for every creation path (section 10) | PR1 |
| Tool calls and tokens stored per agent | `agent_usage` rows from the Claude Code and Codex transcripts, keyed to the launch (section 7) | PR2 |

## 2. Decisions taken as given (not reopened)

1. Lineage goes in a new `spawn_edges` table keyed on `launch_records.id`. `launch_records` and `terminals.caller_id` stay unchanged. `caller_id` (`clients/database.py:219`) drives callback routing, and its NULL is load-bearing. (**Superseded** for `cao launch` from a CAO terminal, which now sets `caller_id`: see 12.1.)
2. `spawn_edges`, `events` and `agent_usage` each get a configurable retention window.
3. Cross-node parent links (remote handoff/assign, k8s elastic assign) are out of P0. Section 11 lists the follow-up.
4. CAO's SQLite is the source of truth. OTel (`telemetry/`) is a second output with the same names. No custom dashboards in P0.
5. There is a single write point inside `terminal_service.create_terminal`. The parent fallback order is `caller_id` -> `delegating_terminal_id` -> workflow run -> `CAO_TERMINAL_ID` of the launching shell -> explicit root.

## 3. Schema

The migration style follows the existing one. Each table is declared as an ORM model so `Base.metadata.create_all` builds it on a fresh database. Each also gets an idempotent `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS` migrator that never raises. The migrator is appended LAST in `init_db()` (`clients/database.py:1373-1423`), with an issue-number comment, in the shape of `_migrate_add_handoff_results` (`clients/database.py:1449`). All three tables are new, with no shared columns, so registry order is immaterial. Timestamps are naive UTC written by `_utcnow`, as in `launch_records`.

### 3.1 `spawn_edges` (PR1)

| Column | Type | Null | Meaning |
|---|---|---|---|
| `id` | INTEGER PK AUTOINCREMENT | no | surrogate |
| `launch_id` | INTEGER | no, UNIQUE | `launch_records.id` of the child launch. UNIQUE is what makes the rule "one launch, one edge" a DB fact |
| `parent_launch_id` | INTEGER | yes | `launch_records.id` of the parent's newest OPEN launch (`ended_at IS NULL`) at create time. NULL for a root, an unresolved parent, or a parent whose launches have all ended (see 12.1) |
| `terminal_id` | TEXT | no | child terminal id (8 hex; reusable, so not unique) |
| `parent_terminal_id` | TEXT | yes | parent terminal id; NULL for a root |
| `primitive` | TEXT | no | one of `SPAWN_PRIMITIVES` (section 4.2) |
| `run_id` | TEXT | yes | `CAO_WORKFLOW_RUN_ID` from the launch env; joins `workflow_run` |
| `parent_source` | TEXT | no | which fallback step resolved the parent: `caller` \| `delegating` \| `workflow_run` \| `shell_env` \| `root` |
| `root_reason` | TEXT | yes | set only when `parent_source='root'`: `operator` \| `scheduled_flow` \| `remote_inbound` \| `unknown` |
| `session_name` | TEXT | no | copied for tree queries without a join |
| `trace_id` | TEXT | no | 32 hex; inherited from the parent edge, new for a root (section 8) |
| `span_id` | TEXT | no | 16 hex; new per launch |
| `parent_span_id` | TEXT | yes | the parent edge's `span_id` |
| `created_at` | DATETIME | no | |

Indexes:
- `ux_spawn_edges_launch_id` (UNIQUE `launch_id`)
- `ix_spawn_edges_terminal_id`
- `ix_spawn_edges_parent_terminal_id`
- `ix_spawn_edges_run_id`
- `ix_spawn_edges_created_at` (used by retention)

Migration: `_migrate_add_spawn_edges()`.

`parent_source`, `root_reason`, `session_name` and the three trace columns are additions to the column list in decision 1. They are additive: without `parent_source` a NULL parent cannot be told apart from "not resolved". Without the trace columns, OTel export would have to invent ids that SQLite does not hold.

### 3.2 `events` (PR1)

**Superseded: moved to #1658.** PR1 has no `events` table (see 12.0).

This table is a durable mirror of the `EventLog` row (`services/event_log_service.py:64-71`).

| Column | Type | Null | Meaning |
|---|---|---|---|
| `seq` | INTEGER PK AUTOINCREMENT | no | monotonic and never reused (`sqlite_autoincrement`), so order survives restart and pruning |
| `id` | TEXT | no, UNIQUE | the existing uuid4 event id, unchanged; it is the SSE `id:` and the Last-Event-ID cursor |
| `kind` | TEXT | no | `services/event_primitives.py:23` vocabulary |
| `terminal_id` | TEXT | yes | |
| `session_name` | TEXT | yes | |
| `ts` | TEXT | no | the row's own ISO-8601 `timestamp`, stored verbatim |
| `detail_json` | TEXT | no | the metadata-only `detail` dict. The no-message-bodies contract is the writer's existing one (`event_log_service.py:69`) |
| `trace_id` / `span_id` | TEXT | yes | copied from the terminal's `spawn_edges` row when known |
| `created_at` | DATETIME | no | used by retention |

Indexes: `ux_events_id`, `ix_events_terminal_seq (terminal_id, seq)`, `ix_events_created_at`.
Migration: `_migrate_add_events()`.

### 3.3 `agent_usage` (PR2)

There is one row per provider model request, and the content is free: counts, names and ids only. It never stores prompts, tool arguments or output.

| Column | Type | Null | Meaning |
|---|---|---|---|
| `id` | INTEGER PK AUTOINCREMENT | no | |
| `launch_id` | INTEGER | no | `launch_records.id` |
| `terminal_id` | TEXT | no | |
| `provider` | TEXT | no | `claude_code` \| `codex` |
| `provider_session_id` | TEXT | yes | Claude `sessionId` / Codex session id |
| `request_key` | TEXT | no | the dedupe key: Claude `message.id` (else `requestId`); Codex `<rollout file>:<line no>` |
| `model` | TEXT | yes | |
| `input_tokens`, `output_tokens` | INTEGER | no | |
| `cache_read_input_tokens`, `cache_creation_input_tokens`, `reasoning_output_tokens` | INTEGER | yes | |
| `tool_call_count` | INTEGER | no | tool-use blocks or calls in this request |
| `tool_names_json` | TEXT | yes | JSON list of tool names only |
| `cost_usd` | REAL | yes | from the price table (section 7.4); NULL when the model is unpriced |
| `source_path` | TEXT | no | the transcript file read |
| `source_offset` | INTEGER | no | byte offset after this line, which makes the read resumable |
| `observed_at` | DATETIME | no | the transcript line's timestamp |
| `created_at` | DATETIME | no | **Superseded** (section 13): when the row was stored; retention uses the launch's `ended_at` |

Indexes:
- `ux_agent_usage_launch_request (launch_id, request_key)`: UNIQUE, so a re-read is idempotent (`INSERT OR IGNORE`)
- `ix_agent_usage_terminal_id`
- **Superseded** (section 13): `ix_agent_usage_created_at`. Not built

Migration: `_migrate_add_agent_usage()`.

Tool calls are stored here per request (count and names), not as a fourth table. That is enough for item 2's "tool calls ... per agent". A per-call table with timings can come later without a schema break.

## 4. Lineage write path (PR1)

### 4.1 The single write point

`create_terminal` (`services/terminal_service.py:2075`) already writes the one launch row through `_record_launch_best_effort` (`terminal_service.py:423`, call at `:3803-3814`), which calls `create_launch_record` (`clients/database.py:601`). Idempotent replays return earlier, before any allocation (`terminal_service.py:2438-2485`). So "one launch record per real launch" already holds, and the edge rides on it:

- `create_launch_record` gains one keyword, `spawn_edge: SpawnEdgeInput | None`. Inside the same `SessionLocal()` transaction, after `db.flush()` yields `record.id`, it inserts the `spawn_edges` row with `launch_id = record.id`, then commits both rows. **Superseded** (see 12.1, edge-savepoint row): the edge insert runs in a savepoint. A failed edge insert rolls back only the edge and logs a warning. The launch record still commits. No second write point and no second transaction are needed.
- **Superseded** (12.1, `parent_launch_id` and resolver-placement rows). `_record_launch_best_effort` passes `spawn_edge=_resolve_spawn_parent(...)`. The resolver is a pure function plus one read of the parent's newest `launch_records` row. It never raises: on any error it returns a root edge with `root_reason='unknown'` and logs a warning. That keeps the issue #1082 rule that recording never fails a launch (`clients/database.py:615-617`).
- The `delegating_terminal_id` that is dropped today (docstring `terminal_service.py:2142-2146`, used only for the ceiling at `:2830` and the fingerprint at `:1750`) is passed through to the resolver. It still never reaches `terminals.caller_id`.

### 4.2 Parent resolution (fallback order, decision 5)

```
_resolve_spawn_parent(caller_id, delegating_terminal_id, env_vars,
                      launched_from_terminal_id, spawn_primitive, caller_ceiling)
  1. caller_id                          -> parent_source='caller'
  2. delegating_terminal_id             -> 'delegating'
  3. env CAO_WORKFLOW_RUN_ID (run only) -> 'workflow_run'  (parent_terminal_id = NULL, run_id set)
  4. launched_from_terminal_id          -> 'shell_env'     (only if it names a local terminal row)
  5. explicit root                      -> 'root', root_reason from primitive:
        operator_launch/operator_add -> 'operator'; scheduled_flow -> 'scheduled_flow';
        caller_ceiling set (cross-node inbound) -> 'remote_inbound'; else 'unknown'
```

**Superseded** for the root-reason order in step 5: PR1 checks `caller_ceiling` first (12.1, root-reason row).

- `run_id` is filled from `CAO_WORKFLOW_RUN_ID` in every case where it is present, not only step 3. So a workflow step with a delegating terminal records both its parent and its run.
- **Superseded** (12.1, `parent_launch_id` row: newest OPEN launch). `parent_launch_id`: the newest `launch_records.id` for `parent_terminal_id` (`ORDER BY id DESC LIMIT 1`), so a reused terminal id resolves to the launch that was alive.

**Step 4 needs a new field (surprise).** `create_terminal` runs in `cao-server`, which cannot see the launching shell's env. Today `cao launch` never reads `CAO_TERMINAL_ID`: it sends only the `--env` pairs (`cli/commands/launch.py:260, 518`). `session_service.create_session` has no caller parameter (`services/session_service.py:76-99`). PR1 adds:

- `launched_from_terminal_id` (optional) on the `POST /sessions` body and on `session_service.create_session`. It is forwarded to `create_terminal`.
- `cao launch` and `ops_mcp_server` `_launch_session_impl` (`ops_mcp_server/server.py:295`) set it from `os.environ.get("CAO_TERMINAL_ID")`.
- **Superseded** (12.1, orchestration-fallback row: not set there). Out-of-CAO handoff/assign helpers that fall back to `POST /sessions` (`utils/orchestration.py:1362`) set it too.

The field is lineage only. It is never a ceiling key, never written to `caller_id`, and never grants authority. It is ignored unless it names an existing local terminal row, so a forged value at worst mislabels a parent; it does not route a callback or widen tools. `test/test_launch_path_invariant.py:53` `CEILING_KEYS` must not include it.

### 4.3 Primitive

**Superseded** in part (12.1, `spawn_primitive` row: in-process callers pass it explicitly, the HTTP create routes derive it from the request shape). `create_terminal` gains a keyword-only `spawn_primitive: str`. Each caller passes its primitive explicitly, because the same entry point serves several primitives (`/terminals/run-step` serves both handoff and script steps). Inference is not reliable there.

`SPAWN_PRIMITIVES` (a tuple in `clients/database.py`, beside `LAUNCH_TARGET_KINDS`) holds: `operator_launch`, `operator_add`, `handoff`, `assign`, `workflow_step`, `scheduled_flow`, `sidecar`, `remote_handoff`, `remote_assign`, `unknown`. An unknown value fails closed to `unknown` with a warning, as `target_kind` does (`terminal_service.py:438-444`). The structural test (section 10, PR1) fails if any site leaves it unset.

### 4.4 Every creation path -> exactly one row

All terminal rows are inserted by `db.create_terminal` (`clients/database.py:2865`, model insert `:2933`), called only from `terminal_service.py:3491`. So every path below goes through `create_terminal`, and through the one `create_launch_record` call at `:3803`.

Legend for the "Verified" column:
- **R**: the call line itself was read at 9dea5495.
- **T**: traced from the entry point to the call through the cited file:line chain at 9dea5495; the call line was not re-read.

Section 12.2 names the test that drives each path on the PR1 head.

| # | Path | Entry | Reaches `create_terminal` at | Parent resolved by | Row (`primitive`, parent) | Verified |
|---|---|---|---|---|---|---|
| 1 | `cao launch` | `cli/commands/launch.py:227` -> `POST /sessions` (`api/main.py:4888`) | `services/session_service.py:154` | step 1 (`caller_id` from a CAO terminal), else 4 (`launched_from_terminal_id`), else 5 | `operator_launch`; shell terminal or root `operator` (**Superseded** for a launch from a CAO terminal: see 12.1) | R (`session_service.py:154`), T (CLI) |
| 1b | Memory sidecar (`cao launch --memory`) | `api/main.py:5092` | `api/main.py:5148` (`delegating_terminal_id=result.id`) | step 2 | `sidecar`; parent = primary terminal | R |
| 1c | TUI / Web UI "new session" | `web/src/api.ts:1222`, `tui/src/server.rs:1141` -> `POST /sessions` | `session_service.py:154` | step 5 (the UI has no shell id) | `operator_launch`; root `operator` | T |
| 2 | Web UI "Add Agent" | `web/src/api.ts:1283` -> `api/main.py:5673` | `api/main.py:5762` (no caller keys, comment `:5759-5761`) | step 5 | `operator_add`; root `operator` | R |
| 3a | handoff, blocking (MCP) | `mcp_server/server.py:294` -> `utils/orchestration.py:2247` -> `POST /terminals/run-step` | `api/main.py:6942` -> `services/agent_step.py:719` (`caller_id=`) | step 1 (from `CAO_TERMINAL_ID`, `orchestration.py:246`); step 4 if none. **Superseded** (12.1, orchestration-fallback row): without an env id there is no shell id to send, so step 5 (root) | `handoff`; parent = supervisor | R (`agent_step.py:719`), T |
| 3b | handoff no-wait / `cao agent handoff` | `orchestration.py:2102`, `cli/commands/agent.py:252` | `api/main.py:5575` (`caller_id=`), or `session_service.py:154` without an env id | step 1; else step 4/5. **Superseded** (12.1, orchestration-fallback row): without an env id there is no shell id to send, so step 5 (root) | `handoff`; supervisor or root | R (`main.py:5575`), T |
| 3c | handoff `target_host` (remote) | `orchestration.py:2412-2429` | remote node's `agent_step.py:719` with `caller_id=None`, `caller_ceiling` set | step 5 | on the remote node: `remote_handoff`; root `remote_inbound` (follow-up, section 11) | T |
| 4a | assign (MCP, `cao agent assign`) | `mcp_server/server.py:636` -> `orchestration.py:2968` -> `_create_terminal` (`:1058`) | `api/main.py:5575`; `session_service.py:154` without an env id | step 1; else 4/5. **Superseded** (12.1, orchestration-fallback row): without an env id there is no shell id to send, so step 5 (root) | `assign`; supervisor | R (`main.py:5575`), T |
| 4b | assign remote / `assign_elastic` | `orchestration.py:2750`, `mcp_server/server.py:794` | remote `session_service.py:154` | step 5 | remote node: `remote_assign`; root `remote_inbound` | T |
| 5 | send_message | `mcp_server/server.py:947` -> `orchestration.py:3149` | **never creates a terminal** (inbox post only, `:1638-1712`) | n/a | no row. Correct: it is not a creation | T |
| 6a | YAML workflow step (run, reprompt, replay) | `services/workflow_service.py:1066, 973, 2563` | `agent_step.py:719` (`delegating_terminal_id=record.caller_id`, env `CAO_WORKFLOW_RUN_ID`) | step 2 if the run had a caller; else step 3 | `workflow_step`; parent = agent that started the run, or the run itself; `run_id` set | R (`agent_step.py:719`), T |
| 6b | Script workflow step | `cao_workflow/__init__.py:137` -> `POST /terminals/run-step` | `api/main.py:6942` -> `agent_step.py:719` (`delegating_terminal_id` from `script_runner.py:182-199`) | step 2 or 3 | `workflow_step`; `run_id` set | R (`script_runner.py:182-199`), T |
| 6c | Starting a workflow | `mcp_server/server.py:2729`, `cli/commands/workflow.py:59` | not a creation; supplies `RunRecord.caller_id` (`workflow_service.py:225-234`) | — | — (its steps are 6a/6b) | T |
| 7 | Scheduled flow | `api/main.py:286` scheduler, `cli/commands/schedule.py:115` -> `flow_service.execute_flow` | `services/flow_service.py:686` (no caller keys) | step 5 | `scheduled_flow`; root `scheduled_flow` | R |
| 8 | Ops MCP `launch_session` | `ops_mcp_server/server.py:513` -> `:295` -> `POST /sessions` (`:361`) | `session_service.py:154` | step 4 if the ops process has `CAO_TERMINAL_ID` (normally not, `:966`); else 5 | `operator_launch`; root `operator` | T |
| 9 | Memory services | `services/memory_gateway.py:268-282` (post-create hooks) | **never creates a terminal** (only the sidecar, row 1b) | n/a | no row | T |

No path bypasses `create_terminal`. The grep found no create in `services/elastic_worker_gateway.py`, `services/remote/`, `services/ephemeral_service.py`, `services/promotion_service.py` or `cli/commands/fleet.py`. An idempotent replay (`idempotency_key` hit) writes no launch row and so no edge: the first create already did.

## 5. Event store write path (PR1)

**Superseded: moved to #1658.** PR1 ships none of this section. The durable event history is the `cao_events` journal of #1658 (see 12.0 and 12.1b).

### 5.1 Where it hooks

There is no separate event bus feeding the event log:
- `services/event_bus.py` carries `terminal.*` output/status/delivery topics only, with no ids (`event_bus.py:62-86, 183`), and never reaches the log.
- `services/sse_bus.py` assigns no ids; the SSE id is the row's own `id` (`sse_bus.py:71-73, 89`).
- All four writers call `EventLog.append` directly:
  - `plugins/builtin/event_log_publisher.py:83`
  - `api/main.py:3376`
  - `api/main.py:3313`
  - `services/agui/base.py:72-78`
- Every reader reads the ring:
  - `history` / `after_id`, `event_log_service.py:76, 150`
  - AG-UI Last-Event-ID replay, `api/main.py:2742, 2755, 3024-3027`
  - the MCP App ticker, `mcp_server/app_tools.py:250`

So the durable write hooks in at exactly one place: **`EventLog.append`, `services/event_log_service.py:72-74`.**

1. Build the row as today, with the uuid id and ISO timestamp (`:64-71`). The ids, the shape and the dotted sub-frame regex (`api/main.py:2611`) are untouched.
2. **Superseded** (see 12.1b, event-writer and UI-props rows). Inside the existing lock: `_buf.append(event)` keeps the full event in the ring. The disk write gets `disk_projection(event)`, not the event. `disk_projection` strips agent UI props (`ui.props`) before the write, so UI props never reach the `events` table. The projection goes to the FIFO writer. The bounded `queue.Queue` (10k) is not shipped.
3. **Superseded** (12.1b, event-writer row: one FIFO writer thread, one row per write through `SessionLocal`). One daemon writer thread drains the queue in batches (up to 200 rows or 250 ms), with its own short-lived `sqlite3` connection per batch (WAL, as `services/workflow_journal.py:259-326` does), and runs `INSERT OR IGNORE`. A full queue drops the row from disk only, increments a dropped counter and logs once per minute. The ring and live SSE never wait on disk.

This matters because `append` runs on the event loop: plugin hooks and routes are async. A synchronous insert there would block the loop. `InProcessUiEmitter` can call from another thread, so connections are never shared across threads.

### 5.2 Replay keeps working unchanged

- **Superseded** (12.1b, ring refill row: only the cao-server lifespan refills, through `EventLog.attach_store()`). **At startup**, when `get_event_log()` first builds the singleton (`event_log_service.py:223-231`), it refills `_buf` from `SELECT ... FROM events WHERE created_at >= now-24h ORDER BY seq DESC LIMIT 500`, reversed. After a restart, a client's Last-Event-ID (a uuid) is found by `after_id` exactly as before. A cursor older than the refill gets "everything", which is today's documented not-found behaviour (`:150-178`).
- **No reader changes in P0.** History older than the ring (beyond 500 rows / 24h) is a read API for item 2 (`GET /events/history?before_seq=`), not part of this PR.
- **Gate (owner's ruling, 2026-12-11).** `EventLogPublisher._emit` used to return early unless `agui_surface_enabled()`. The durable store has its **own** setting, separate from `agui_surface_enabled`, and it is **off by default**:
  - `data_foundation.events.enabled`, default `false`; env var `CAO_EVENT_STORE_ENABLED`; `cao config set data_foundation.events.enabled true`. It is read through `ConfigService` like every other CAO setting (CLI override > `CAO_*` env > `settings.json` > default).
  - **Off** (the default): behaviour and what is kept on disk are unchanged from today. `EventLog.append` writes nothing to disk, the ring starts empty after a restart, and the publisher still no-ops unless AG-UI is on. The `events` table is created by the migration but stays empty.
  - **On**: `EventLog.append` mirrors every row to `events` (all four writers, not only the publisher), the publisher records lifecycle events even with AG-UI off, and the first `get_event_log()` of a process refills the ring from disk. **Superseded** for the refill: see 12.1b, ring refill row.
  - `get_bus().publish` stays gated on `agui_surface_enabled()` alone: the store never turns on a live surface.

  The privacy default holds: no fleet metadata is retained unless an operator opts in. The rows are metadata-only and owner-only (`0o600`, `_restrict_db_file_permissions`).
- **`spawn_edges` are not behind this setting (decision).** Lineage rows are written on every launch, whatever `data_foundation.events.enabled` says. Reasons:
  1. They are the same kind of data as `launch_records`, which is already written on every launch: content-free ids, labels and timings, kept in the same owner-only DB.
  2. "Every agent has a parent link" must hold by default. A gated write leaves holes that can never be filled later: `delegating_terminal_id` and the shell parent are not stored anywhere else.
  3. The cost is one row per launch in the transaction that already writes the launch record; events are many rows per launch on a hot path, which is why they are the part that is opt-in.
  Their retention is still configurable (section 9).
- **Superseded** (12.1b, ring refill row: the MCP server reads `GET /events/history` over HTTP and never touches SQLite). **Known risk (unconfirmed):** the MCP App tools may run in the MCP server's own process, with an empty `EventLog` singleton (`plugins/builtin/mcp_apps.py:44-75`). If so, its ticker history is empty today. The durable table would let it read history from SQLite. P0 does not change that reader; the risk is noted for item 1.

## 6. Restart behaviour

No second journal is designed. Here is what is reused and what P0 adds:

| Concern | After restart today | P0 |
|---|---|---|
| Live terminals | `reattach_surviving_terminals` (`terminal_service.py:4840-4906`, run once at `api/main.py:1994`) re-attaches FIFO/pipe-pane for every row whose pane is alive; status re-seeds from the viewport (`status_monitor.py:1907-1960`) | reused as is |
| Workflow runs | journaled in SQLite (`workflow_run`, `workflow_run_step`, run events; `clients/database.py:1387-1392`, `services/workflow_journal.py:1500, 1670`). The registry rebuilds on read (`workflow_service.py:1920-1962`); a crashed RUNNING run resumes via `POST /workflows/runs/{id}/resume` (`api/main.py:10308` -> `workflow_service.py:2237`) | reused; `spawn_edges.run_id` joins it, so a resumed run's new steps hang under the same run |
| Parent links | `terminals.caller_id` survives; `delegating_terminal_id` and the shell parent were never stored | `spawn_edges` is durable; the tree is a query, nothing to rebuild |
| Event history | lost (in-memory ring) | `events` table plus ring refill (section 5.2) |
| Token reads | none | the reader resumes per launch from `MAX(source_offset)` (section 7.3) |
| Callback env `CAO_CALLBACK_TERMINAL_ID` | lost (process-local, `terminal_service.py:6247-6249`) | not fixed in P0; part of the cross-node follow-up (section 11) |

"A team run survives a server restart" therefore means: the terminals reattach (existing), the tree and event history are intact (new), and workflow runs resume through the existing journal and route.

**Teardown.** It is unchanged. `finalize_launch_records` (`clients/database.py:644`, called from the deletes at `database.py:3986-4074`) stamps `ended_at` on the launch. Edges are never removed by teardown, only by retention (section 9). The token reader does one final read for a launch when it is finalized.

## 7. Token reader (PR2)

### 7.1 Per provider

| Provider | Transcript | Join to the CAO launch | Usage fields | Native OTel export |
|---|---|---|---|---|
| Claude Code | `~/.claude/projects/<slug>/<session-id>.jsonl`. The exact slug rule is **unconfirmed**, so the reader globs `~/.claude/projects/*/<session-id>.jsonl` | CAO passes `--session-id <cao-generated>` on a fresh launch, explicitly for this join (`providers/claude_code.py:597-603, 727-733`), and stores it in `launch_records.provider_session_id` (`clients/database.py:557`, written `terminal_service.py:3811`). A resume uses `resume_session_id` (same column) | assistant lines carry `message.model` and `message.usage.{input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens}`. Keys were checked against a local transcript; the docs do not specify the format. One API response can span several lines (`apiBlockIndex`), so the reader dedupes on `message.id`. That this is sufficient is **unconfirmed**; the PR2 fixture must prove it. Tool calls come from `message.content[].type == "tool_use"` (`name` only) | yes: `CLAUDE_CODE_ENABLE_TELEMETRY=1`; metrics `claude_code.token.usage` (by `type`), `claude_code.cost.usage` (USD); event `claude_code.api_request` with `cost_usd` ([docs](https://code.claude.com/docs/en/monitoring-usage)) |
| Codex | rollout JSONL; path `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` is **unconfirmed** (not in the current docs; only `~/.codex/history.jsonl` is named) | CAO cannot pass a session id to Codex (`providers/manager.py:100-107` rejects it). The reader matches the rollout whose first `session_meta` line has `cwd ==` the terminal's working directory and a start time within the launch window; both fields are **unconfirmed** | `EventMsg::TokenCount` (`"token_count"`), with `info.last_token_usage.{input_tokens, cached_input_tokens, output_tokens, reasoning_output_tokens, total_tokens}` ([protocol.rs](https://raw.githubusercontent.com/openai/codex/main/codex-rs/protocol/src/protocol.rs)). The reader uses `last_token_usage` per event, never `total_token_usage`, so nothing is double-counted. Tool calls: function-call response items (name only; exact item type **unconfirmed**) | yes: `[otel]` in `config.toml`; metric `turn.token_usage`; no cost metric documented ([docs](https://learn.chatgpt.com/docs/config-file/config-advanced)) |
| Gemini CLI | not read in P0 | — | — | yes: `gemini_cli.token.usage`, `gen_ai.client.token.usage` ([telemetry.md](https://raw.githubusercontent.com/google-gemini/gemini-cli/main/docs/cli/telemetry.md)) |
| Kiro CLI, Copilot CLI | not read in P0 | — | — | none found in [kiro.dev/docs/cli](https://kiro.dev/docs/cli/) or the [Copilot CLI docs](https://docs.github.com/en/copilot/how-tos/copilot-cli/use-copilot-cli) (**unconfirmed** absence) |

Other providers get no `agent_usage` rows in P0, and the UI shows "—", not 0. Qwen (`providers/qwen_cli.py:257`) and Kimi (`providers/kimi_transcript.py`) have local logs worth a later reader; whether they carry usage is **unconfirmed**.

### 7.2 Shape

**Superseded** in part (section 13): there is no `UsageReader` protocol yet, since Claude Code is the only reader.

- `services/usage_reader/` holds `base.py`, a `UsageReader` protocol: `locate(launch) -> Path | None` and `read(path, offset) -> Iterator[UsageRow]`. It also holds `claude_code.py` and `codex.py`. There is no plugin registry; a dict keyed by provider is enough for two.
- Each reader opens the file read-only, seeks to `offset` and parses whole lines only. A partial last line is left for the next pass. A malformed line is skipped and counted, never raised.

### 7.3 Scheduling and restart

- There is one background task in the API lifespan, next to the existing startup tasks (`api/main.py:1966-1994`). Every `data_foundation.usage.poll_seconds` (default 30) it lists open launches (`ended_at IS NULL`) of supported providers.
- For each launch it reads from `MAX(source_offset)` for that launch, then does `INSERT OR IGNORE` on `(launch_id, request_key)`. Because of this, a restart, a crash mid-batch or a double read cannot double-count.
- **Superseded** (section 13): on teardown finalize, one last read for that launch runs on a worker thread.

### 7.4 Cost

- `cost_usd` = tokens x the per-model price from `data_foundation.usage.prices` (settings, a USD-per-Mtok table keyed by model id; empty by default, so cost is NULL until the operator sets prices).
- Shortcut: a static price table goes stale. Upgrade to provider-reported cost when CAO ingests the native OTel `cost_usd` / `claude_code.cost.usage` (P1, item "budget").
- The web UI cost column (direction doc section 8, PR 2) reads `SUM(cost_usd)` per terminal and shows "—" for NULL.

## 8. OTel mapping (second output)

SQLite is written first. OTel is emitted from the same values only when `init_telemetry` has installed a provider (`telemetry/otel.py:95-110`; otherwise a no-op). The names come from `telemetry/semconv.py`, which defines them today with no callers.

| SQLite | OTel | Name |
|---|---|---|
| `spawn_edges` row | span `invoke_agent {agent_profile}`, start = `created_at`, ended at launch finalize. The span context is built from the stored `trace_id`/`span_id`/`parent_span_id`, not from the ambient context, so the export matches SQLite exactly | `gen_ai.operation.name=invoke_agent` (`semconv.py:28`), `gen_ai.agent.id`=terminal_id (`:15`), `gen_ai.system`=provider (`:18`), `gen_ai.request.model` (`:19`), `cao.orchestration.type`=primitive (`:34`), `cao.tier`=depth (`:33`) |
| `spawn_edges.trace_id/span_id/parent_span_id` | W3C trace context | `trace_id`, `span_id`, `parent_span_id` (the same ids). `telemetry/context.py` `inject_traceparent` stays for inbox propagation |
| `events` row | span event on the terminal's `invoke_agent` span | event name = `kind`; attributes = flat `detail` keys under `cao.event.*` |
| `agent_usage` row | `chat {model}` child span (`spans.py:68`), plus histogram `gen_ai.client.token.usage` with `gen_ai.token.type` = input / output / cache_read / cache_creation | `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens` (`semconv.py:22-25`), `gen_ai.conversation.id` = provider_session_id (`:16`) |
| `agent_usage.tool_names_json` | `execute_tool {name}` spans (`spans.py:54`), zero-duration (no timings in P0) | `gen_ai.operation.name=execute_tool` |

The trace ids are generated by CAO at edge creation (16 or 8 random bytes, hex), whether or not OTel is on. A root launch opens a new trace; a child inherits its parent edge's `trace_id`. When the provider CLI exports its own OTel (Claude, Codex, Gemini), P0 does not merge it. A follow-up can pass `OTEL_RESOURCE_ATTRIBUTES=gen_ai.agent.id=<terminal_id>` in the launch env so a collector can join the two. No dashboards ship in P0.

## 9. Retention config

The settings live in a new top-level `data_foundation` block of the unified config (`services/config_service.py`: `DataFoundationConfig`, `_OWNED_DEFAULTS`, `ENV_REGISTRY`), so `cao config get/set/list` and the env vars work as for `terminal.*` and `apps.*`. `cao config set` refuses a bad value before anything is written (bool for `enabled`; int >= 0 for the windows, `0` = keep forever); an invalid value already on disk or in env reads as the default. The `usage.*` keys arrive with PR2.

| Key | Default | Table |
|---|---|---|
| **Superseded, moved to #1658** (12.0): `data_foundation.events.enabled` (env `CAO_EVENT_STORE_ENABLED`). Not shipped; use #1658's `events.enabled` | n/a (superseded) | n/a |
| **Superseded, moved to #1658** (12.0): `data_foundation.events.retention_days` (env `CAO_EVENT_STORE_RETENTION_DAYS`). Not shipped; use #1658's `events.retention_days` | n/a (superseded) | n/a |
| `data_foundation.spawn_edges.retention_days` (env `CAO_SPAWN_EDGES_RETENTION_DAYS`) | `90` | `spawn_edges` |
| `data_foundation.usage.retention_days` (PR2, not in PR1) | `90` | `agent_usage` |
| `data_foundation.usage.poll_seconds` (PR2, not in PR1) | `30` | reader cadence |
| `data_foundation.usage.prices` (PR2, not in PR1) | `{}` | cost |

Sweeps:
- **Startup.** **Superseded** in part: PR1 has one delete, for `spawn_edges` (12.0). The three deletes go in `cleanup_old_data` (`services/cleanup_service.py:83`, run at startup `api/main.py:1966`), as `DELETE ... WHERE created_at < cutoff`, each in its own try so one failure does not skip the rest. This matches the decision-record purge there (`cleanup_service.py:170-180`).
- **Superseded** (12.1b, hourly prune row: a lifespan task prunes; the writer never does). **Hourly.** The `events` writer thread also prunes expired rows hourly, since `cleanup_old_data` runs only at startup and events grow continuously.
- **Live terminals.** An edge whose launch is still open (`launch_records.ended_at IS NULL`) is never swept, whatever its age. A long-lived supervisor keeps its link.
- **Kept parents.** An ended launch's edge is also never swept while a kept edge names that launch as `parent_launch_id`. Added by item 1 (#1667); see 12.1, retention row.

`launch_records` stays never-deleted (`clients/database.py:533-543`). **Superseded** in part (12.1, retention row): a swept edge still leaves the launch row intact, but a sweep no longer removes a launch's edge while a kept edge names that launch as its parent. `parent_launch_id` can still point to a launch with no edge when the launch was recorded before `spawn_edges` existed, its edge insert failed, or its edge was swept before item 1. Readers treat that as "parent known, edge missing".

## 10. PR split and test plan

The test conventions are those of `test/` and `docs/feature-map/`, run with `uv run pytest -m "not e2e and not integration"`. Each PR updates its feature-map entry (`AGENTS.md` update rule).

### PR1: lineage + event store

Scope:
- the `spawn_edges` model and migrator. **Superseded** for `events`: moved to #1658 (12.0)
- `SPAWN_PRIMITIVES`
- the `create_launch_record(spawn_edge=...)` atomic insert
- `_resolve_spawn_parent`
- `spawn_primitive` and `launched_from_terminal_id` plumbing on every path in 4.4
- `EventLog` persistence, ring refill and the gate split. **Superseded**: moved to #1658 (12.0); not in PR1
- retention keys and sweeps (`spawn_edges` only; `events` retention is #1658's)
- a read route `GET /terminals/{id}/lineage` (ancestors + children, JSON) so item 1 has something to call. **Superseded**: not in PR1 (12.1, lineage route row)

Tests:
1. **Superseded** for the location (12.1, structural-test row: `TestStructural` in `test/api/test_spawn_edges_paths.py`). **Structural invariant.** This extends `test/test_launch_path_invariant.py`, which already AST-enumerates every launch site (`LAUNCH_FUNCTIONS`, `:52`). Every in-process `create_terminal` / `run_agent_step` / `create_session` call must pass `spawn_primitive=` with a member of `SPAWN_PRIMITIVES`, or forward a parameter of that name. A new path fails until it declares one.
2. **Behavioural, one per row of 4.4.** For each path, drive it with the existing fakes and assert exactly one `spawn_edges` row with the expected `primitive`, `parent_source`, `parent_terminal_id`/`root_reason` and `run_id`. Paths 5 and 9 assert zero rows.
3. **Fallback order.** A table-driven unit test of `_resolve_spawn_parent` over all 5 steps, including: `caller_id` beats `delegating`; `launched_from_terminal_id` naming no local row falls to root; `caller_ceiling` gives `remote_inbound`; a resolver exception gives a root `unknown` and the launch still succeeds.
4. **Edge failure.** If the edge insert fails, the launch record still commits and no edge row is written. `create_terminal` still returns a terminal, and the warning is logged. An idempotent replay writes no second row.
5. **`caller_id` unchanged.** For paths 1b, 6a and 6b, `terminals.caller_id` stays NULL. The existing callback-routing tests pass unmodified.
6. **Events.** `append` -> row on disk with the same `id`, in order. Restart (new singleton) refills the ring, and an AG-UI replay with a pre-restart Last-Event-ID returns exactly the later rows (existing AG-UI replay tests reused). A full queue drops disk writes only. With AG-UI off and `events.enabled` true, rows persist and nothing is published to `SseBus`.
7. **Migrations.** Run on a fresh DB and on a DB copied from `main`; a second run does nothing.
8. **Retention.** Rows older than the window are deleted; a live launch's edge is kept; `0` keeps all.

### PR2: token reader

Scope:
- the `agent_usage` model and migrator
- `services/usage_reader/` for Claude Code and Codex
- the lifespan poll task and the final read on finalize
- the price table
- the cost column in the web UI terminal list
- OTel `chat` spans and the token histogram

Tests:
1. Fixture transcripts under `test/fixtures/usage/`, scrubbed real samples: Claude (multi-line response, tool_use, a resume) and Codex (`token_count` events).
   - Assert the exact token sums.
   - Assert that dedupe across `apiBlockIndex` lines works.
   - Assert that `last_token_usage` is used and not `total`.
2. Resume: read half, "restart", read again, and assert no double-count (`INSERT OR IGNORE` plus offset).
3. Partial last line and a malformed line: skipped, counted, no raise.
4. Locator:
   - Claude glob by session id.
   - Codex cwd + time-window match.
   - Two concurrent Codex sessions in one cwd pick the right one, or none (ambiguous gives none plus a warning, never a wrong join).
5. Unsupported provider gives no rows, and the UI shows "—".
6. OTel: with an in-memory exporter, attribute names match `semconv.py`; with telemetry off, no exporter calls.

### PR3: task record on assign, behind a flag

Scope (direction doc section 8, third PR):
- a `task_records` table keyed on `launch_id`, with `expected_output`, `done_check` and `worker_status`
- optional `expected_output` / `done_check` params on `assign`
- a worker status update route

All of it is behind `assign.task_record.enabled` (default false). With the flag off, the `assign` schema and behaviour are byte-identical. The detail design is a separate doc; it depends on PR1's `launch_id` keying only.

Tests:
- Flag off: `assign` tool schema and request payload unchanged (snapshot).
- Flag on: one `task_records` row per assign launch, joined to its `spawn_edges` row.
- Status updates are refused for a terminal that does not own the record.

## 11. Out of P0: cross-node parent links (follow-up)

What crosses nodes today:
- Remote handoff/assign deliberately send no `caller_id` or `session_name`, only `caller_ceiling` (`utils/orchestration.py:2413-2429`).
- The parent reaches the worker node only as `CAO_CALLBACK_URL` / `CAO_CALLBACK_TERMINAL_ID` session env (`utils/orchestration.py:326-332`, `constants.py:539-545`). That env is process-local and lost on restart (`terminal_service.py:6238-6257`).
- The EKS broker ([`examples/deploy/eks/broker.py`](../../examples/deploy/eks/broker.py)):
  - keeps leases in memory (`:1274-1288`);
  - records the parent as the pod annotation `cao.aws/callback-terminal-id` (`:225, 471`);
  - rewrites `sender_id` to the worker id on callbacks (`:1112-1130`).

In P0, the worker node writes a root edge with `primitive` = `remote_handoff`/`remote_assign` and `root_reason='remote_inbound'`. The supervisor node writes no edge for a remote child, because no local terminal is created.

The follow-up needs:
1. A `remote_parent_ref` on the inbound create (supervisor node id + terminal id + launch id). It is lineage only, like `launched_from_terminal_id`, and is stored durably on the worker's edge instead of only in session env.
2. A supervisor-side record of each remote child: `(parent_launch_id, target_host, remote terminal_id / worker_id)`. Assign returns the remote id, so this can be a `spawn_edges` row with `terminal_id` = remote id and a new `node` column.
3. A stable node identity in `/health`, so `(node, terminal_id)` is a global key.
4. Trace propagation: send the parent edge's `traceparent` on the remote create, so the worker's `trace_id` matches.
5. Broker leases must not be the system of record; they die with the broker or the Deployment.

## 12. PR1 as built

### 12.0 The event store moved to #1658

#1658 merged a durable, metadata-only event journal: the `cao_events` table, `GET /journal`, and the `events.*` settings. It covers the need that the `events` table of this design was for. So PR1 does not ship its own event store:

- There is no `events` table, `EventSink`, ring refill, or `data_foundation.events.*` setting.
- The AG-UI ring (`event_log_service`) and `cao_fetch_history` work as on `main`.
- PR1 adds the resolved parent to #1658's `terminal.created` payload as an optional `parent` object: `version` (1), `terminal_id`, `launch_id`, `run_id`, `primitive` and `source` (the `parent_source` step). The values are the same as the launch's `spawn_edges` row.
- The rows about the `events` table, the writer, the refill, UI props, event trace ids and the hourly prune are in 12.1b. That code was removed before merge.

### 12.1 Where PR1 differs from the design above

| Design said | PR1 does | Why |
|---|---|---|
| New `spawn_primitive` field sent by clients | The HTTP create routes derive it from the request shape they already validate: `delegation_kind="handoff"` -> `handoff`, an ASSIGN first message -> `assign`, else the route default (`operator_launch` for `POST /sessions`, `operator_add` for the operator in-session form, `unknown` otherwise); run-step -> `workflow_step` for a script step, else `handoff` | No new client-asserted field; every in-process call still passes `spawn_primitive=` explicitly (structural test) |
| `remote_handoff` / `remote_assign` set by callers | `create_terminal` maps `handoff`/`assign` to `remote_*` whenever `caller_ceiling` is set | One place, and `caller_ceiling` is exactly the cross-node inbound marker |
| Root reason: operator first, then `caller_ceiling` | `caller_ceiling` is checked first | A remote operator-shaped create has no local operator |
| `cao launch` from a CAO terminal records that terminal as lineage only (`shell_env`), with a NULL `caller_id` (decision 1, path 1) | `POST /sessions` takes an optional `caller_id`, and `cao launch` sends its `CAO_TERMINAL_ID` there as well as in `launched_from_terminal_id`, so the edge's parent source is `caller` | The launching terminal must be able to `send_message` to what it launched, and the launch must be bounded by that terminal's delegation ceiling ([#1830](https://github.com/awslabs/cli-agent-orchestrator/pull/1830)) |
| `utils/orchestration.py` `POST /sessions` fallback sets `launched_from_terminal_id` | Not set there | That branch runs only when `CAO_TERMINAL_ID` is unset, so it has nothing to send |
| Workflow-run steps without a caller: new trace each | Steps of one run share the run's first edge `trace_id` | One run reads as one trace |
| `GET /terminals/{id}/lineage` read route | Not in PR1. Item 1 (#1667) adds it later, as `services/lineage_service.py` over batched `spawn_edges` reads (see [API](../api.md#terminal-lineage)) | Not needed by the acceptance bar |
| Retention deletes every ended edge past the window (section 10, test 8) | Item 1 (#1667) keeps an ended launch's edge while a kept edge names that launch as `parent_launch_id`. Leaves go first, in one sweep | A pruned parent hid its live children from a walk down, so a subtree action could miss a live agent (review of #2145) |
| `parent_launch_id` = the parent's newest `launch_records.id` (sections 3.1, 4.2) | The parent's newest launch that has not ended (`get_spawn_parent_info`); NULL when all its launches have ended | A reused id whose new launch failed to record would otherwise name the previous incarnation's launch and trace (Copilot on PR #1654) |
| `_record_launch_best_effort` resolves the parent with one read of the parent's newest launch row (section 4.1) | `_create_terminal_unguarded` resolves the edge once, before it emits `terminal.created`, and passes it to `_record_launch_best_effort`. The resolver reads the parent's newest open launch and that launch's edge, and for a `workflow_run` parent the run's first edge | The same parent goes to the `terminal.created` event and the `spawn_edges` row |
| The edge and the launch record commit together or not at all (section 4.1) | `create_launch_record` writes the edge in a savepoint (`db.begin_nested()`). A failed edge insert rolls back only the edge and logs a warning; the launch record still commits | A launch record is data CAO kept before this PR. A lineage failure must not lose it (PR #1654 review) |
| The launch record and its edge are written after the provider has started, best effort (section 4.1) | A later change (`launch_uid`) writes both in `database.create_terminal`, in the transaction of the terminal row and before the provider starts. The edge keeps its savepoint. If the launch record cannot be written, the launch fails | Every launch, also one that fails to start, has one id that never repeats |
| Structural invariant extends `test/test_launch_path_invariant.py` | `TestStructural` in `test/api/test_spawn_edges_paths.py` enumerates every in-process launch call under `src/`, requires `spawn_primitive=` on each, and pins the set of sites | Kept beside the path-by-path behavioural tests it guards; `test_launch_path_invariant.py` is unchanged |

### 12.1b Removed before merge (event store, moved to #1658)

These rows describe event-store code that an earlier head of PR1 had. It was removed when the `cao_events` journal of #1658 merged (12.0). None of these names exist in the code now.

| Design said | An earlier head did | Why |
|---|---|---|
| Event writer: batches of up to 200 rows / 250 ms on its own `sqlite3` connection | One FIFO writer thread (`services/data_foundation.py` `EventSink`, a single-worker executor) writes each row through `SessionLocal`, bounded at 10k pending rows; a full backlog drops the disk write only | Same non-blocking, order-keeping property with far less code; it reuses the `StatusMonitor` status-event writer pattern and the test DB isolation (tests patch `SessionLocal`). Shortcut: per-row commits; batch when event rates make it measurable |
| The first `get_event_log()` of a process refills the ring, and every `append` with the store on persists | Only the cao-server lifespan calls `EventLog.attach_store()`, which refills the ring and turns on persistence for that process. Any other process keeps a plain in-memory ring and never reads or writes `events`; the MCP server's `cao_fetch_history` reads `GET /events/history` over HTTP and no MCP module imports `event_log_service` or `data_foundation` (`test_mcp_server_never_imports_the_event_store`). The refill read goes through `services/data_foundation.py`; `event_log_service` never imports `clients.database` | PR #1654 review: a refill inside `get_event_log()` let the MCP process read SQLite directly, against the HTTP-only boundary (`test_http_only_boundary.py`), and serve a frozen snapshot |
| Every row stored verbatim (metadata only by the writers' contract) | `data_foundation.disk_projection` stores an agent UI intent (`detail.ui`) as `{"component": ..., "props_stored": false}`, plus a refusal record's positive-integer `more_refused`; the live ring and stream keep the props | PR #1654 review: `/agui/v1/emit_ui` and `InProcessUiEmitter` carry agent-authored props (approval text, choice prompts) |
| `events.trace_id/span_id` from the terminal's newest edge | `EventLog.append` stamps each disk row with the trace ids of the terminal's current launch incarnation, captured when the event happens (`data_foundation.note_launch_trace`, set by `create_terminal` at id allocation and after the launch record write: `(None, None)` until, or when, no edge was written). The writer only falls back to the newest edge created at or before the event (skipping one whose launch had ended while a row with that id is live) for an id this process never launched | Copilot on PR #1654: a terminal id reused while a row waits in the writer queue, an unrecorded reuse, or a teardown event behind a reuse would otherwise get another incarnation's trace |
| (not in the design) | `EventSink.shutdown`, called in the lifespan after plugin teardown and before the server lock is released, stops new rows, drains for up to 5 s, cancels the rest and waits for the running write to commit; the closed sink stays in place, so an event appended after shutdown is dropped rather than opening a new writer after the lock is released (`attach_store` reopens it); a retention window past the calendar's start saturates instead of raising | Copilot on PR #1654 |
| The writer thread prunes hourly | `event_store_prune_daemon`, a cao-server lifespan task, prunes every hour whatever the setting; the writer never prunes | Copilot on PR #1654: a write-triggered prune never runs on an idle server or after the store is turned off |

### 12.2 Creation paths and their tests

Every path below is driven from its real entry point; the launch kwargs it produces are replayed through the real `terminal_service.create_terminal` (tmux/provider mocked, real SQLite), and the test asserts exactly one `spawn_edges` row (`test/api/test_spawn_edges_paths.py`). `TestStructural` additionally enumerates every in-process launch call under `src/`, requires `spawn_primitive=` on each, and pins the set of sites, so a new path or a create inside send_message / memory services fails the suite.

| # | Path | Test | Row |
|---|---|---|---|
| 1 | `cao launch` (CLI sends `CAO_TERMINAL_ID` as `launched_from_terminal_id` and `caller_id`; route) | `test_1_cao_launch_cli_sends_its_shell_terminal_id`, `test_1_cao_launch_with_caller_id_records_the_creator`, `test_1_cao_launch_from_a_cao_terminal_records_the_shell_parent`, `test_1_unknown_shell_id_falls_to_root` | `operator_launch`; `caller` parent from a CAO terminal (`shell_env` for a create that sends only `launched_from_terminal_id`), or root `operator` |
| 1b | memory sidecar | `test_1b_memory_sidecar_hangs_under_the_primary` | `sidecar`, `delegating` = primary; `caller_id` NULL |
| 1c | TUI / Web new session | `test_1c_ui_new_session_is_an_operator_root` | `operator_launch`, root `operator` |
| 2 | Web "Add Agent" | `test_2_add_agent_is_an_operator_add_root` | `operator_add`, root `operator` |
| 3a | blocking handoff (run-step) | `test_3a_blocking_handoff_hangs_under_the_supervisor` | `handoff`, `caller` |
| 3b | handoff create in session | `test_3b_handoff_create_in_session_hangs_under_the_supervisor` | `handoff`, `caller` |
| 3c | remote handoff inbound | `test_3c_remote_handoff_inbound_is_a_remote_root` | `remote_handoff`, root `remote_inbound` |
| 4a | assign | `test_4a_assign_hangs_under_the_supervisor` | `assign`, `caller` |
| 4b | remote assign inbound | `test_4b_remote_assign_inbound_is_a_remote_root` | `remote_assign`, root `remote_inbound` |
| 5 | send_message | `test_5_send_message_creates_no_terminal` + structural site set | no row |
| 6a | YAML step (run / reprompt / replay) | `test_6a_yaml_step_with_a_caller_hangs_under_it_and_its_run`, `test_6a_operator_started_run_hangs_under_the_run`; the three `workflow_service` call sites are pinned by `TestStructural.test_fixed_primitive_sites_pass_their_literal` (each must pass the literal `workflow_step`) rather than driven through a whole run | `workflow_step`, `delegating` or `workflow_run`; `run_id` set |
| 6b | script step (run-step) | `test_6b_script_step_is_a_workflow_step` | `workflow_step`, `delegating`, `run_id` set |
| 7 | scheduled flow | `test_7_scheduled_flow_is_a_flow_root` | `scheduled_flow`, root `scheduled_flow` |
| 8 | ops MCP `launch_session` | `test_8_ops_mcp_launch_sends_the_shell_id_when_it_has_one` (+ route as path 1) | `operator_launch` |
| 9 | memory services | structural site set (no launch call outside the sidecar) | no row |

`TestResolution` covers the fallback order, a forged/unknown shell id, an unknown primitive (fails closed to `unknown`), a resolver error (root `unknown`, launch succeeds), an edge-insert failure (launch record kept, no edge row, launch succeeds, warning logged) and a reused terminal id (two launches, two edges). `TestTerminalCreatedParent` checks the `terminal.created` parent for a create that sends only `launched_from_terminal_id`, such as the ops MCP `launch_session`, and for a workflow step (both with a NULL `caller_id`; `cao launch` from a CAO terminal also sends `caller_id` and records `caller`), for a root, and the payload schema. `test/services/test_spawn_edges_store.py` covers the retention setting, retention (ended edges pruned, a live launch's edge kept, an ended parent's edge kept while a kept child names it, an ended chain pruned in one sweep, `0` keeps all, the startup sweep, a huge window) and the migration (a database from before PR1, run twice, UNIQUE `launch_id`).

### 12.3 Sample rows

Rows from `TestTeamSample.test_team_rows` (a supervisor, one handoff worker and one assign worker). Reproduce with `CAO_DUMP_DATA_FOUNDATION_SAMPLE=1 uv run pytest test/api/test_spawn_edges_paths.py -k team -s`.

`spawn_edges`:

| id | launch_id | parent_launch_id | terminal_id | parent_terminal_id | primitive | parent_source | root_reason | session_name | trace_id | span_id | parent_span_id |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 1 | NULL | 00000001 | NULL | operator_launch | root | operator | cao-s1 | 50239f5c…24a4cd | 0ec7d353d9cf7f75 | NULL |
| 2 | 2 | 1 | 00000002 | 00000001 | handoff | caller | NULL | cao-s1 | 50239f5c…24a4cd | 17393ea4fb24641a | 0ec7d353d9cf7f75 |
| 3 | 3 | 1 | 00000003 | 00000001 | assign | caller | NULL | cao-s1 | 50239f5c…24a4cd | 3435440261fe063b | 0ec7d353d9cf7f75 |

(`run_id` is NULL for all three; `created_at` omitted.)

The `terminal.created` event of row 2 then has `"parent": {"version": 1, "terminal_id": "00000001", "launch_id": 1, "run_id": null, "primitive": "handoff", "source": "caller"}`.

## 13. PR2 as built, Claude Code only (#2119)

Codex, the price table, the cost column and the OTel output are not built. `cost_usd` exists and stays NULL. Counts below are from 76 local transcripts (920 responses, Claude Code 2.1.325 to 2.1.358).

| Design said | Built | Why |
|---|---|---|
| The slug rule and dedupe on `message.id` are unconfirmed | The reader still matches on the session id, whatever the folder. `message.id` is enough for tokens | No session id was in two folders. All 646 multi-line responses repeated identical usage |
| `INSERT OR IGNORE` on `(launch_id, request_key)` | A later line of a stored request adds its tool calls to the row; `source_offset` stops a line from counting twice | A response's tool calls are spread over its lines. The first lines held 220 of 1,125 |
| Read a launch from `MAX(source_offset)`, else from the start | Also only lines inside the launch's own time window. While two launches of a session run, the later one owns the lines; the earlier one owns them again once it ends | A resumed launch shares the transcript, so it would claim the earlier launch's usage |
| Shutdown not mentioned | Cancelling the poller stops the pass before its next file and waits for it | The pass must not write after the server lock is released |
| One transcript per launch | Also `<session-id>/subagents/**/*.jsonl`, with one offset per file | Subagents write their own files. A request copied into a second file counts once, and the main transcript wins |
| Retention deletes rows by `created_at` | By the launch's `ended_at`, all rows of a launch together | The rows hold the read position. Deleting some while the launch is still read would bring them back |
| A `UsageReader` protocol with `locate` and `read` | Plain functions in `claude_code.py` | There is one reader so far; Codex can bring the protocol if it needs one |
| Index `ix_agent_usage_created_at` | Not built | Only retention would have used it |
| A final read hooked into teardown | Each pass also covers launches that ended since the last one; after a server start, all that ended inside the retention window | The transcript outlives the terminal, so teardown stays unchanged and a crash loses nothing |
| `<synthetic>` messages not mentioned | Skipped | They are Claude Code's own messages, not model requests |

Known gaps: when two launches of one session run at the same time, usage is credited by time, not by which of them made the request. `/clear` starts a new session id that CAO does not know, so usage after it is not read. A launch resumed by session name instead of id may record no usage. Tokens listed only under `usage.iterations[]`, such as advisor-model calls, are not counted.
