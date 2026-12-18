# Task records

Task records track assigned work and require a completion check before marking it done.

## Walkthrough

0. Tasks are disabled by default. Set `tasks.enabled` to the JSON boolean `true` in
   `settings.json` and restart the agents' MCP servers to expose task tools. When
   disabled, the existing MCP descriptions and resolved configuration do not change;
   `/tasks` routes return 404. The CLI hides `cao task` while disabled. OpenAPI still
   describes the gated routes and optional `task_id` on terminal creation; providing
   that `task_id` while disabled returns 404. `init_db` creates the task tables even
   when the setting is off.
1. Create a draft using the supervisor's `task_create` MCP tool or `POST /tasks?caller_id=OWNER_TERMINAL_ID`, with a title, expected output, and directory within the caller terminal's directory.
2. As the owner, approve the frozen completion check with `POST /tasks/TASK_ID/approve?caller_id=OWNER_TERMINAL_ID` and a JSON `check`; a supervisor agent uses this HTTP route with its live terminal ID because there is no approval MCP tool. A separate same-user host process can instead use `cao task approve TASK_ID --check '{"kind":"artifact_present@1","path":"result.txt"}'`.
3. Once ready (and dependencies done), call `assign` with `task_id=TASK_ID` to link a worker; this requires the owner's `caller_id`. `assign` does not pass the task id to the worker, so put `TASK_ID` in the `assign` message.
4. The worker reports `working`, `blocked`, `needs_input` or `reported_done` through `task_report_status` or `POST /tasks/TASK_ID/status?caller_id=WORKER_TERMINAL_ID`. While tasks are enabled, the CAO tool gate lets every bound terminal call `task_report_status`, as it does `send_message`, so a linked worker can always report, even when its allowed tools do not include `@cao-mcp-server`. Only the task's current assignee may set the status; any other terminal gets 403. On Kiro CLI, where the installed `tools` list hides any tool it leaves out, a profile that pins `allowedTools` without `@cao-mcp-server` must also list `@cao-mcp-server/task_report_status`.
5. The owner or assignee may explicitly run `POST /tasks/TASK_ID/evaluate?caller_id=OWNER_TERMINAL_ID`; `reported_done` also evaluates automatically. The worker's report alone never proves completion.
6. If the check is `person_accepted@1`, a same-user process may use `cao task accept TASK_ID` once the current worker has reported `reported_done`; accepting records the acceptance for that report and runs the check, so the task can reach `done`. If the worker reports `reported_done` again, accept again.
7. Check `task_get` or `GET /tasks/TASK_ID` for `done`, reached only when evaluation passes on an assigned task.

## States

Tasks start as `draft` and carry a short title, expected output, owner, working
directory and dependencies. HTTP creation requires an existing directory within
the caller terminal's directory; it stores the normalised directory and uses the
same 400 response for invalid paths. Approval freezes a validated check spec and
SHA-256; the state becomes `waiting` until every dependency is done, otherwise `ready`.
`assign` with `task_id` links a ready task to a worker and changes it to
`assigned`. Deleting the worker terminal row returns it to `ready` once; a provider
crash that leaves the row in place keeps the task assigned until the row is deleted.
For an assigned task, `lookup_only=true` with an unknown idempotency key returns
404 without creating another worker.
A worker may report `working`, `blocked`, `needs_input`, or `reported_done`. The latter triggers
an independent check; the worker's report is never proof. Only a passing check
on an assigned task changes it to `done`. `fail` and `unknown` do not. `done` and
`cancelled` are final; an owner may hold or cancel any other state. A held task
can only be cancelled; it cannot be resumed. A check
change after approval records a request with its hash and never edits the
frozen check. A dependency cycle, including indirect cycles, is refused.
Requests to `/hold`, `/cancel`, or `/evaluate` with a `state` override are
rejected rather than interpreted as a task transition.

## Check kinds

The closed core check kinds are `artifact_present@1` and `person_accepted@1`.
Checks can combine leaves with `{"all": [...]}` or `{"any": [...]}`, to a
maximum depth of 3 and 16 leaves. `artifact_present@1` takes a relative `path`
inside the working directory and optional `sha256` and `min_bytes`; symlink
escapes are refused. It needs a regular file of at most 64 MiB
(`MAX_ARTIFACT_BYTES`); a directory, non-regular file, unreadable file or larger
file evaluates to `unknown`, while a missing file evaluates to `fail`.

## Baselines

At the first assignment the task records a baseline for each
`artifact_present@1` leaf: its path, whether it exists and its SHA-256, read the
same way evaluation reads it. A file that existed then and is unchanged
evaluates to `fail`, so a file from before the task never proves new work. A
file that was missing passes once present under the size and hash rules, and
a file the baseline could not hash (unreadable or too large) evaluates to
`unknown`. Reassignment keeps the first baseline.

## Acceptance

`person_accepted@1` takes `who` and a short `ask`, and
passes only after the CLI command `cao task accept TASK_ID` records that local
account for the current assignment's latest report. Acceptance is possible only while the task
is assigned and its worker's status is `reported_done`; otherwise it is refused
with `task not open for acceptance`. Accepting runs the frozen check, the same
evaluation `reported_done` triggers, so the task reaches `done` when the check
passes. An acceptance covers the report it answers. Each new `reported_done`,
even one with nothing changed, needs a new acceptance before a check that
includes `person_accepted@1` can pass; an earlier acceptance no longer counts.
Once the task returns to `ready`, an acceptance from the earlier assignment no
longer counts either. The owner or assignee can still call
`POST /tasks/{task_id}/evaluate?caller_id=ID` to rerun the check; for example,
after the worker changes the artifact, the owner can send
`POST /tasks/TASK_ID/evaluate?caller_id=OWNER_TERMINAL_ID` to recheck it.

## Trust limits

With auth off, acceptance is explicitly `advisory`, not a secure human
identity assertion. There is no HTTP route or MCP tool for acceptance, but any
process of the same OS user, including an agent, can call the CLI; `who` comes
from the OS account. CLI `approve`, `hold` and `cancel` bypass the owner rule for
any same-user process with `CAO_TERMINAL_ID` unset, and history marks them
`advisory`. CLI write commands refuse `CAO_TERMINAL_ID` as an honest-mistake guard,
not a security boundary: a process can unset it. #774 will bind actor identity.

## Deferred

`command_passes`, Git and GitHub checks, scheduled rechecks, workflow-step checks, the Web UI and
needs-you queue are deferred.

## History and storage

The task row is current truth. `task_events` is the task's own metadata-only
history. The [event store](event-store.md) is on by default; set `events.enabled`
in `settings.json` or `CAO_EVENTS_ENABLED` in the environment to control it.
When enabled, every task event is mirrored
into the durable `cao_events` table in the same transaction as the task row and
history entry. When the event store is off, task writes still succeed and do not
create `cao_events` rows. The mirror carries only bounded metadata: ids, kind,
version, state and a 512-character summary of check facts; it does not carry the
full facts. `task.assigned` carries the worker's integer `worker_launch_id`,
which joins `spawn_edges.launch_id` even when terminal ids are reused. If a
launch record could not be written or read, that field is null. `task_assignment_acceptances`
records the local account, channel, trust, the assignment (the id of that
assignment's `task.assigned` history row) and the report it answers (the id of
that report's `task.status_reported` history row); older acceptances stay for
history but no longer count.
`task_baselines` holds the first-assignment artifact baseline. No prompt body, worker reply or artifact
content is stored in task history. The server resolves task actors from caller terminals
using the same shared-bearer/same-user trust model as existing delegation. HTTP
`caller_id` is caller-supplied and checked only for a live terminal; before #774
an adversarial local caller can claim another live terminal's ID. History also
records `task.dependencies_changed`, `task.released`, `task.accepted` (with its
assignment and report ids) and `task.baseline_recorded` (paths and hashes only).
An orphaned assignment left by a failed release is retried at the next server start;
assignments with a live terminal remain assigned.
There is no retention or pruning of task records yet; `GET /tasks` and
`cao task list` return an unbounded list without pagination.
Worker-offered evidence references are stored as SHA-256 and size metadata,
not as raw worker text.

## Commands

Commands: `cao task list`, `cao task show TASK_ID`, `cao task approve TASK_ID
--check '{"kind":"artifact_present@1","path":"result.txt"}'`, `cao task accept
TASK_ID`, `cao task hold TASK_ID`, and `cao task cancel TASK_ID`. The CLI talks
to the local task store; do not expose it to untrusted OS users.
Task ids are validated and encoded before they reach a URL. The CLI uses the local
task store directly and validates ids before looking them up.

For longer-lived workplace items that reuse these check kinds, see the
[manual backlog](backlog.md).
With backlog attempts on, the bound conductor's `start` call creates and
approves a task for a backlog item; see [starting work](backlog.md#starting-work).
