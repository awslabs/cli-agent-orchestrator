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
`session`, `terminal`, `message`, `assignment`, `needs_you`, and `act` (store markers have no
subject).

Core version-one kinds: `session.created`, `session.ended`, `terminal.created`,
`terminal.ended`, `message.queued`, `message.delivered`, `message.failed`,
`message.read`, `assignment.opened`, `assignment.closed`, `needs_you.opened`,
`needs_you.closed`, `act.asked`, `act.ended`, `store.gap`, `store.pruned`.
The `terminal.created` payload always includes `caller_id`, including null for a
root. It can also include `parent`, the launch's resolved lineage parent (the same
values as its `spawn_edges` row): `version` (this object's schema version, now `1`),
`terminal_id`, `launch_id`, `run_id`, `primitive`, and `source` (the `parent_source`
step that decided it: `caller`, `delegating`, `workflow_run`, `shell_env` or `root`).
`terminal_id` is null for a root and for a `workflow_run` parent; then `run_id`
names the parent run. `launch_id` is null when `terminal_id` is null, or when the
parent terminal has no open launch. `run_id` is null when the launch is not part
of a workflow run. `parent.launch_uid` is the `launch_uid` of the launch that
`launch_id` names. `parent` is optional and additive, so `kind_version` stays 1.
It names a parent even when `caller_id` is null, for example for the ops MCP
`launch_session` run from a CAO terminal (`shell_env`) or an operator-started
workflow step (`workflow_run`). `cao launch` from a CAO terminal records
`caller_id`, so its source is `caller`.

`terminal.created` and `terminal.ended` also carry `launch_uid`, the random ID of
the launch that started or ended. Use it to pair the two events, because a later
agent can reuse a terminal ID. `terminal.ended` names the launch of the terminal
row that was deleted, never a later launch with the same terminal ID.
`launch_uid` is null when CAO does not know it, for example for a terminal from
before launches had an ID. Events written before this field existed do not have
the key, and neither does their `parent`.

An assignment's opened and closed events use the same edge id.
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
for one plan. The payload holds metadata only, never a prompt, answer, plan title, workflow name
or other free text:

- `needs_you.opened`: `kind` (today always `plan_approval`), `item_id` (the plan id), `raised_at`
  (the row's stored raise time), and `source`: `refusal` when a refused start opened it, or
  `backfill` when a database start-up step opened it for an older plan request. A backfilled
  `raised_at` is the first refusal, which can be much earlier than the event's `ts`.
- `needs_you.closed`: `kind`, `item_id`, `closed_at` (the approval time), `outcome` (`approved`)
  and `closed_via` (`approve`). Approving a plan does not write the record, so the row, and this
  event, are written at the next refusal or the next database start-up step. That step runs at
  server start and in commands such as `cao init`, `cao task` and `cao schedule`. `closed_at` is
  the real approval time and the event's `ts` is when the row was closed. The process that closes
  the row uses its own `events.enabled` to decide whether to write an event, so a command run
  with events off can close a row with no `needs_you.closed` event.

Rows that existed before recording was on get no `needs_you.opened`; their later close is still
recorded. The events do not name who answered.

### Outward action events

`act.asked` is written when [`cao act propose`](act.md#propose-a-pull-request) saves a proposal, and
`act.ended` when a proposal ends, in the same transaction as the row in `act_actions`. If that
write fails, the proposal is not saved. With `events.enabled` off, only the row is written.
`subject_type` is `act` and `subject_id` is the id of the proposal. The payload has `action_id`,
`kind` (today always `open_pr`), `state` (`asked` or `ended`), `outcome` (`rejected` or `expired`,
only on `act.ended`) and `launch_id`, the launch that asked, if CAO knows it. It never has the
title, the text, the repository or the reason. A proposal that ran out of time gets its `act.ended`
when the next `propose`, `status` or `reject` runs, so the event's `ts` can be later.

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
needs-you journal rolls back its record rows; the plan request upsert stays.

## Extensions

Payloads are schema-checked and capped at 4096 bytes; extensions require an
in-process namespace registration and cannot claim `audit.*`, which is reserved
for a later audit implementation.
Default-on event recording is outside [AG-UI's byte-identical-when-disabled
promise](agui.md): when AG-UI is disabled its routes and changes to existing
API responses are absent; that promise applies only to AG-UI. In-process
`cli_agent_orchestrator.services.event_store.append(..., conn=connection)` joins
the caller's open SQLite transaction and raises on failure.
