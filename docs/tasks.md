# Task records

Tasks are disabled by default. Set `tasks.enabled` to the JSON boolean `true` in
`settings.json` and restart the MCP server to expose task tools. When disabled,
the existing MCP descriptions and resolved configuration do not change; `/tasks`
routes return 404.

Tasks start as `draft` and carry a short title, expected output, owner, working
directory and dependencies. Approval freezes a validated check spec and SHA-256;
the state becomes `waiting` until every dependency is done, otherwise `ready`.
`assign` with `task_id` links a ready task to a worker and changes it to
`assigned`. Ending the worker terminal returns it to `ready` once. A worker may
report `working`, `blocked`, `needs_input`, or `reported_done`. The latter triggers
an independent check; the worker's report is never proof. Only a passing check
on an assigned task changes it to `done`. `fail` and `unknown` do not. `done` and
`cancelled` are final; an owner may hold or cancel any other state. A check
change after approval records a request with its hash and never edits the
frozen check. A dependency cycle, including indirect cycles, is refused.
Requests to `/hold`, `/cancel`, or `/evaluate` with a `state` override are
rejected rather than interpreted as a task transition.

The closed core check kinds are `artifact_present@1` and `person_accepted@1`.
Checks can combine leaves with `{"all": [...]}` or `{"any": [...]}`, to a
maximum depth of 3 and 16 leaves. `artifact_present@1` takes a relative `path`
inside the working directory and optional `sha256` and `min_bytes`; symlink
escapes are refused. `person_accepted@1` takes `who` and a short `ask`, and
passes only after the host command `cao task accept TASK_ID` records that local
account. With auth off this is explicitly `advisory`, not a secure human
identity assertion. Neither HTTP nor MCP accepts a task. `command_passes`,
Git and GitHub checks, scheduled rechecks, workflow-step checks, the Web UI and
needs-you queue are deferred.

The task row is current truth. `task_events` is the task's own metadata-only
history until the shared event store from #1649 lands. A row update and its
history entry commit in one transaction. `task_acceptances` records local
account, channel and trust. No prompt body, worker reply or artifact content is
stored in task history. The server resolves task actors from caller terminals
using the same shared-bearer/same-user trust model as existing delegation.
Worker-offered evidence references are stored as SHA-256 and size metadata,
not as raw worker text.

Commands: `cao task list`, `cao task show TASK_ID`, `cao task approve TASK_ID
--check '{"kind":"artifact_present@1","path":"out"}'`, `cao task accept
TASK_ID`, `cao task hold TASK_ID`, and `cao task cancel TASK_ID`. The CLI talks
to the local task store; do not expose it to untrusted OS users.
