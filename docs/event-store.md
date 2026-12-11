# Durable event store

CAO records committed lifecycle facts in its existing SQLite database, independently
of the live event bus, the MCP Apps event ring, and the workflow execution journal.
State tables remain authoritative for current state; this is a historical timeline.

`cao_events.seq` is an AUTOINCREMENT, global, ascending cursor; `ts` is a UTC
display timestamp, not an ordering key. Events also carry a UUID, versioned kind,
subject, optional server-known actor, correlation and trace fields, and a JSON
payload. Reserved tenant and owner columns remain null in this version.

Core version-one kinds: `session.created`, `session.ended`, `terminal.created`,
`terminal.ended`, `message.queued`, `message.delivered`, `message.failed`,
`assignment.opened`, `assignment.closed`, `store.gap`, `store.pruned`.
The `terminal.created` payload always includes `caller_id`, including null for a
root. An assignment's opened and closed events use the same edge id.
`message.delivered` records successful dispatch, not the earlier inbox claim;
redelivery can produce multiple delivered events for one inbox id. A failure
records the attempt count, never the error text. A delivered event's `attempts`
includes its successful attempt, while the inbox row counts failed attempts
only. `message.failed` is emitted for each failed delivery attempt, with
`final=false` when it will be retried and `final=true` when it will not; a
`message.delivered` can follow a non-final failure. An orphaned pending message
whose receiver is gone emits a final failure with `error_kind="orphaned_receiver"`.
`orchestration_type="send_message"` labels every POST to the terminal inbox
route, including worker-failure notices, not only user-initiated messages. The
event store neither captures AG-UI `emit_ui` props nor copies any
message/prompt/output body.

`GET /journal?after=0&limit=100&kind=terminal.*` returns ascending `events`,
`next_after`, and `truncated`. `after` is exclusive and `truncated` is true when
retention removed rows before the first retained sequence; `after=0` is never
truncated. Filter by exact kind or namespace prefix, `subject_type`,
`subject_id`, `correlation_id`, `since`, or `until` (ISO timestamps normalized
to UTC, with invalid inputs rejected). Maximum page size is 500. Auth-enabled
servers require read, write or admin scope; there is no HTTP write endpoint.

`events.enabled` defaults to true; `events.retention_days` defaults to 30 and
`events.retention_max_rows` to 1000000. Environment overrides are
`CAO_EVENTS_ENABLED`, `CAO_EVENTS_RETENTION_DAYS`, and
`CAO_EVENTS_RETENTION_MAX_ROWS`. Disabling recording also stops retention;
re-enable it to resume pruning. The startup and daily sweeps delete old rows
and append one `store.pruned` event describing the removed sequence range.
When the row cap prunes, that marker counts as an additional retained row.
Writes have a separate SQLite busy timeout and follow the underlying state
commit. A failed append or a validation rejection does not undo the operation:
it increments a pending gap count, even while recording is disabled, and the
next successful append records `store.gap`. A process that
stops before that append cannot persist its pending count; an outbox would be
needed for stronger guarantees. Payloads are schema-checked and capped at
4096 bytes; extensions require an in-process namespace registration and
cannot claim `audit.*`, which is reserved for a later audit implementation.
Default-on event recording is outside AG-UI's byte-identical-when-disabled
promise; that promise applies only to AG-UI. `append(..., conn=connection)`
joins the caller's open SQLite transaction and raises on failure.
