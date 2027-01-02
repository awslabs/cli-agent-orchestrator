# Durable event store

CAO records committed lifecycle facts in its existing SQLite database, independently
of the live event bus, the MCP Apps event ring, and the workflow execution journal.
State tables remain authoritative for current state; this is a historical timeline.

## Event records

`cao_events.seq` is an AUTOINCREMENT, global, ascending cursor; `ts` is a UTC
display timestamp, not an ordering key. Events also carry a UUID, versioned kind,
subject, optional server-known actor, correlation and trace fields, and a JSON
payload. Reserved tenant and owner columns remain null in this version.

Each returned event contains `seq`, `id` (UUID), `ts` (UTC timestamp), `kind`,
`kind_version`, `subject_type`, `subject_id`, `actor_type`, `actor_id`,
`correlation_id`, `traceparent`, `payload` (JSON object), `tenant_id`, and
`owner_id`. Nullable fields may be null. Core `subject_type` values are
`session`, `terminal`, `message`, `assignment`, and `needs_you` (store markers have no
subject).

Core version-one kinds: `session.created`, `session.ended`, `terminal.created`,
`terminal.ended`, `message.queued`, `message.delivered`, `message.failed`,
`message.read`, `assignment.opened`, `assignment.closed`, `needs_you.opened`,
`needs_you.closed`, `store.gap`, `store.pruned`.
The `terminal.created` payload always includes `caller_id`, including null for a
root. It can also include `parent`, the launch's resolved lineage parent (the same
values as its `spawn_edges` row): `version` (this object's schema version, now `1`),
`terminal_id`, `launch_id`, `run_id`, `primitive`, and `source` (the `parent_source`
step that decided it: `caller`, `delegating`, `workflow_run`, `shell_env` or `root`).
`terminal_id` is null for a root and for a `workflow_run` parent; then `run_id`
names the parent run. `launch_id` is null when `terminal_id` is null, or when the
parent terminal has no open launch. `run_id` is null when the launch is not part
of a workflow run. `parent` is optional and additive, so `kind_version` stays 1.
It names a parent even when `caller_id` is null, for example for the ops MCP
`launch_session` run from a CAO terminal (`shell_env`) or an operator-started
workflow step (`workflow_run`). `cao launch` from a CAO terminal records
`caller_id`, so its source is `caller`. An assignment's opened and closed events use the same edge id.
`message.delivered` records successful dispatch, not the earlier inbox claim;
redelivery can produce multiple delivered events for one inbox id. A failure
records the attempt count, never the error text. A delivered event's `attempts`
includes its successful attempt, while the inbox row counts failed attempts
only. A message that the backlog [takes back](backlog.md#waking-an-idle-conductor)
before it is typed has no later message event; the backlog's own `wake_delivered` says
`withdrawn`. `message.failed` is emitted for each failed delivery attempt, with
`final=false` when it will be retried and `final=true` when it will not; a
`message.delivered` can follow a non-final failure. An orphaned pending message
whose receiver is gone emits a final failure with `error_kind="orphaned_receiver"`.
`message.read` records a message that its receiver marked as read, so it was
never typed and has no `message.delivered`. Its payload is `inbox_id`.
`orchestration_type="send_message"` labels every POST to the terminal inbox
route, including worker-failure notices, not only user-initiated messages. The
event store neither captures AG-UI `emit_ui` props nor copies any
message/prompt/output body.

### Needs-you events

`needs_you.opened` and `needs_you.closed` copy the lifecycle of a `needs_you_record` row, the
record of an item that waited for a person ([#1768](https://github.com/awslabs/cli-agent-orchestrator/issues/1768)).
They are written only while `events.enabled` is true, on the same connection and in the same
transaction as the row change, so the row change and its event commit or roll back together. With
recording off, nothing is written to `cao_events` and the table behaves exactly as without
events. The table stays the state: nothing reads these events back, pruning them leaves the table
alone, and an open item is still found by reading the table.

Both events use `subject_type` `needs_you`, with `subject_id` the record's row id as a string and
`correlation_id` the item's id, so `GET /journal?correlation_id=<plan id>` returns every record
for one plan, and `GET /journal?correlation_id=<terminal id>` returns every wait of that terminal.
The payload holds metadata only,
never a prompt, answer, plan title, workflow name or other free text:

- `needs_you.opened`: `kind` (`plan_approval` or `worker_question`), `item_id` (the plan id or the
  terminal id), `raised_at` (the row's stored raise time), and `source`: `refusal` when a refused
  start opened it, `backfill` when a database start-up step opened it for an older plan request,
  or `status` when a terminal started waiting for an answer. A backfilled `raised_at` is the first
  refusal, which can be much earlier than the event's `ts`.
- `needs_you.closed`: `kind`, `item_id`, `closed_at`, `outcome` and `closed_via`, as in the table
  below.

| `kind` | `outcome` | `closed_via` | When |
|---|---|---|---|
| `plan_approval` | `approved` | `approve` | The plan was approved; `closed_at` is the approval time. |
| `worker_question` | `answered` | `answer` | The wait ended after CAO typed into the terminal during it: the web UI's answer buttons, `answer_user_prompt`, an AG-UI approval, `/input`, `/key`, or an inbox message. Text counts. A key counts unless it only moves the cursor (`Up`, `Down`, `Left`, `Right`, `Tab`, `BTab`), clears the line (`C-u`) or interrupts (`C-c`, `C-d`; `C-C` and `C-D` are the same keys). Input that CAO held back or refused, such as an inbox message that waits while a person types, is not a send. A send that failed after it may have typed counts; one that failed with nothing typed does not. One exception: for a provider that is marked `processing` as soon as input is sent (`assume_processing_on_dispatch`, Vibe), CAO records `processing` before it types, so the row closes as `answer` even if the send then proves nothing was typed. |
| `worker_question` | `answered` | `terminal` | The wait ended and CAO had typed no such input. Usually someone typed in the terminal, or in the web UI's live terminal. A provider that accepts its own start-up dialog while it starts (a trust or consent prompt) reads the same. So does a `C-c` or `C-d` that CAO sends (`/key`, the interrupt tool) and that ends the wait: it is not an answer, but the row says `answered` and `terminal`. |
| `worker_question` | `ended` | `error` | The terminal went to `error`. Not an answer. |
| `worker_question` | `ended` | `delete` | The terminal was deleted. Not an answer. A row still open when the server stopped, or whose close failed, is closed at the next database start-up step, and `closed_at` is then that step's time, which can be long after the delete. |

For a question, `raised_at` and `closed_at` are when CAO saw the status change, so an answer typed
in the terminal is dated a little late. The exception is a `delete` close made by the start-up step
(see the table), which carries that step's time. A status of `unknown` proves nothing and leaves the row
open.
One row is one unbroken wait: if an answer leads straight to another question, with no other status
in between, both are in one row. A dialog that the terminal's status does not report, and that only
the native-status pane check finds, opens no row. Every backend reaches the record the same way,
through the status row it writes: tmux, Herdr and Herdr app.

For a plan, `closed_at` can be much earlier than the event. Approving a plan does not write the
record, so the row, and this event, are written at the next refusal or the next database start-up
step. That step runs at server start and in commands such as `cao init`, `cao task` and
`cao schedule`. `closed_at` is the real approval time and the event's `ts` is when the row was
closed. The process that closes the row uses its own `events.enabled` to decide whether to write an
event, so a command run with events off can close a row with no `needs_you.closed` event.

Rows that existed before recording was on get no `needs_you.opened`; their later close is still
recorded. The events do not name who answered.

## HTTP API

`GET /journal?after=0&limit=100&kind=terminal.*` returns ascending `events`,
`next_after`, and `truncated`. `after` is exclusive and `truncated` is true when
retention removed rows before the first retained sequence; `after=0` is never
truncated. Filter by exact kind or namespace prefix, `subject_type`,
`subject_id`, `correlation_id`, `since`, or `until` (ISO timestamps normalized
to UTC, with invalid inputs rejected). `since` is exclusive (`ts > since`);
`until` is inclusive (`ts <= until`). Maximum page size is 500. Auth-enabled
servers require read, write or admin scope; there is no HTTP write endpoint.

## Settings and retention

`events.enabled` defaults to true; `events.retention_days` defaults to 30 and
`events.retention_max_rows` to 1000000. Environment overrides are
`CAO_EVENTS_ENABLED`, `CAO_EVENTS_RETENTION_DAYS`, and
`CAO_EVENTS_RETENTION_MAX_ROWS`. Disabling recording also stops retention;
re-enable it to resume pruning. The startup and daily sweeps delete old rows
and append one `store.pruned` event describing the removed sequence range.
When the row cap prunes, that marker counts as an additional retained row.

## Failure handling

Writes have a separate SQLite busy timeout and follow the underlying state
commit. A failed append or a validation rejection does not undo the operation:
it increments a pending gap count, even while recording is disabled, and the
next successful append records `store.gap`. A process that
stops before that append cannot persist its pending count; an outbox would be
needed for stronger guarantees.

Events written in the caller's own transaction (`append_transactional`) are the
exception: a failed event write rolls back the state change it belongs to. The
backlog history mirror rolls back its history row and the surrounding write. The
needs-you journal rolls back its record rows; the plan request upsert and the terminal's status row
stay.

## Extensions

Payloads are schema-checked and capped at 4096 bytes; extensions require an
in-process namespace registration and cannot claim `audit.*`, which is reserved
for a later audit implementation.
Default-on event recording is outside [AG-UI's byte-identical-when-disabled
promise](agui.md): when AG-UI is disabled its routes and changes to existing
API responses are absent; that promise applies only to AG-UI. In-process
`cli_agent_orchestrator.services.event_store.append(..., conn=connection)` joins
the caller's open SQLite transaction and raises on failure.
