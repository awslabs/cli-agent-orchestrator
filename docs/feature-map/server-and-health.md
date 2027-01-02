# server-and-health

Code citations in this entry were checked against commit `5a417bb55c4c32a1c7cc0255d20d274252603283`.

Everything else in CAO goes through one local HTTP server. If it's down, on the wrong
home, or on the wrong backend, every later check fails in confusing ways, so check it
first.

## What exists

- **`cao-server`**: the FastAPI server (`src/cli_agent_orchestrator/api/main.py`). It
  listens on `127.0.0.1:9889` by default (`CAO_API_HOST`, `CAO_API_PORT`;
  `constants.py:519-520`).
- **The CAO home**: `~/.aws/cli-agent-orchestrator`, or `CAO_HOME_DIR` if set
  (`constants.py:153-158`). It holds the database (`db/`), the logs (`logs/`, with one
  file per terminal under `logs/terminal/`), `settings.json` and the server lock.
- **The server lock**: `server.lock` in the CAO home. One `cao-server` per home
  (`utils/server_lock.py:57`).
- **`cao init`**: creates the database, repairs memory and seeds the built-in skills
  (`cli/commands/init.py:213-225`).
- **`cao info`**: prints the database path and, inside a CAO session, that session's
  terminal count (`cli/commands/info.py:33-78`).
- **`GET /health`**: the server's version, active terminal backend and a few
  binary probes (`api/main.py:2350-2405`).
- **Lineage** (Data Foundation P0, [design](../design/data-foundation-p0.md)): every
  launch writes one `spawn_edges` row (parent or explicit root, primitive, trace ids)
  next to its `launch_records` row, both in the transaction that writes the terminal row,
  before the agent CLI starts. Each launch has a random `launch_uid` that never repeats; a
  launch that fails to start keeps its record with `end_reason` `launch_failed`. One that a
  server stop or a cancelled create cut off stays open with `start_confirmed_at` `null`. The
  server does not start when it can't complete the columns for this
  (`database.LaunchSchemaError`). The `terminal.created` event in `cao_events` carries the
  same parent as an optional `parent` object. `GET /terminals/{terminal_id}/lineage` walks these rows from one agent, up to who started it and down to whom it started.
  Its nodes are launches, never terminal ids, because a later agent can reuse an id
  ([api.md](../api.md#terminal-lineage); issue #1667). `truncated` is `true` when `depth`
  or the 1000-node cap left a node out, so a caller that acts on a whole branch refuses
  that result. Drive: launch a team, then
  `curl -s 'localhost:9889/terminals/<terminal-id>/lineage'` and expect
  `{"root": "launch:<n>", "nodes": […], "truncated": false}`, or
  `sqlite3 <home>/db/cli-agent-orchestrator.db "select primitive, parent_source,
  parent_terminal_id from spawn_edges order by id"`, or
  `curl -s 'localhost:9889/journal?kind=terminal.created'`. Tests:
  `test/services/test_lineage_service.py`, `test/api/test_lineage_route.py`.
- **`GET /journal`**: ordered, retained lifecycle metadata from `cao_events`;
  unlike `/events/history`, it works without the MCP Apps surface. A failed
  inbox delivery records each attempt (`final=false` for a retry); removing
  a terminal row records `terminal.ended`. Disabling events also pauses
  retention until recording is re-enabled.
- **`GET /needs-you`**: one read-only list of what is waiting for a person, oldest first
  (issue #1669, first step). Metadata only, with three kinds of item that are always on and two
  optional ones: a `worker_question` is a
  terminal whose cached status (the status monitor's last reading; on Herdr and Herdr app, the
  newest status row of its current launch) is `waiting_user_answer`, timed from
  `launch_status_events`; a
  `plan_approval` is a script plan that was refused and has no row in
  `workflow_plan_approval`. The plan half rests on the `workflow_plan_request` table. Only the
  403 refusal, a plan with an identifier and no approval, is recorded. It is recorded at each of
  the three places the approval gate refuses (the async start, the blocking start and the
  resume), through `ensure_plan_approved_recorded` in `services/approval_gate.py`. The two 503
  refusals (no readable plan identifier, approval store unreadable) record nothing. If the write
  fails, the 403 is returned as before. The table is not an approval and not a run. Nothing is
  deleted. An `unconfirmed_messages` is a terminal whose inbox messages
  [may not have arrived](../inbox-delivery.md#messages-typed-together). With
  `backlog.wake.needs_you_feed` on (off by default), `backlog_item` and `backlog_workplace` list
  what [waits for a person in the backlog](../backlog.md#what-needs-you), for a request that the
  backlog's own read routes accept. The needs-you record
  doesn't have them. Tests: `test/api/test_backlog_needs_you_feed.py`.
- **The needs-you record** (issue #1768): the `needs_you_record` table keeps when each refused
  plan and each wait for an answer from a worker was raised, when it closed and how, with no
  prompt or answer text. A refusal opens a `plan_approval` row; the next refusal or server start
  closes rows whose plan is approved. A terminal that starts waiting for an answer opens a
  `worker_question` row; it closes as `answered` when the wait ends (`closed_via` `answer` if CAO
  typed into the terminal during it, else `terminal`), or as `ended` on an error or a delete. With
  events enabled, the same transaction appends `needs_you.opened` or `needs_you.closed` to
  `cao_events` ([event-store.md](../event-store.md#needs-you-events)); with events disabled, the
  table is written the same way and `cao_events` is not touched. The table is the state; the
  events are a copy that retention can prune. Drive: refuse a script plan, or answer a waiting
  agent, then
  `curl -s 'localhost:9889/journal?kind=needs_you.*'` and
  `sqlite3 <home>/db/cli-agent-orchestrator.db "select id, kind, subject_id, raised_at, closed_at,
  outcome, closed_via from needs_you_record order by id"`. Tests:
  `test/services/test_needs_you_record.py`, `test/services/test_needs_you_journal.py`,
  `test/services/test_needs_you_questions.py`.
- Settings and env vars: [configuration.md](../configuration.md). API reference:
  [api.md](../api.md).
- Opt-in task records add `/tasks`, task-local history, and gated MCP tools;
  [tasks.md](../tasks.md) describes their lifecycle and completion checks.
  With events enabled, each task history entry mirrors to `cao_events` in the same
  transaction; with events disabled, tasks still write without a mirror.
  `task.assigned` joins `spawn_edges.launch_id` by its `worker_launch_id`, not a reused terminal id.
  Task creation accepts only existing directories inside the caller terminal's directory.
  Task ids are validated and encoded before they reach a URL in the MCP task tools;
  `cao task` validates ids before using the local task store.

- Opt-in [manual backlog](../backlog.md) adds workplace-scoped requests,
  checked projections, and server-managed refresh. Startup requires both
  `backlog.enabled` and `tasks.enabled`. A local operator can file
  [GitHub facts](../backlog.md#github-checks) to complete pull-request and CI
  checks and clear waits on a pull request or issue. Fix-CI items wait while
  CI is running or while failures are shared across the repository. Inspect
  freshness and wanted PRs and issues at `GET /backlog/workplaces/{workplace}/github`.
  `GET /backlog/workplaces` lists the workplaces, and
  [`GET /backlog/workplaces/{workplace}/overview`](../api.md#backlog-overview) shows one at a
  glance. With wakes active, run `cao backlog needs-you --workplace SLUG` to see cancelled
  prerequisites and workplaces with open work that lack a live conductor. In the server host's
  operator shell, run `cao backlog answer --workplace SLUG` to review each user hold, confirm
  its release and check the outcome.
  Tests: `test/api/test_backlog_overview.py`, `test/api/test_backlog_waits_end.py`,
  and `test/api/test_backlog_answer.py`.

## How a user reaches it

- `cao-server` (flags: `--host`, `--port`, `--terminal tmux|herdr|herdr-app`,
  `--agents-dir`, `--decision <point>=off|shadow|on`).
- `cao init`, `cao info`, `cao --version`.
- `cao backlog status` and the operator commands in the backlog walkthrough.
- `curl http://localhost:${CAO_API_PORT:-9889}/health`.
- `curl "http://localhost:${CAO_API_PORT:-9889}/journal?limit=1"`.
- `curl "http://localhost:${CAO_API_PORT:-9889}/needs-you"`.
- The web UI's server card reads `version` from `/health`.

## How to drive it

```bash
cao --version
```
```
cao, version 2.5.5
```

```bash
cao init
```
```
memory_repair mode=apply total=0 repaired=0 unchanged=0 skipped=0 failed=0
CLI Agent Orchestrator initialized successfully. Seeded 17 builtin skills.
```

Export the scratch variables and run `cao init` as in [the scratch setup](README.md#conventions),
then start the server in its own terminal with `cao-server --port 19889`:

```bash
curl -s "http://localhost:${CAO_API_PORT:-9889}/health" | python3 -m json.tool
```
```json
{
    "status": "ok",
    "service": "cli-agent-orchestrator",
    "version": "2.5.5",
    "terminal_backend": "tmux",
    "features": ["delegation_ceiling"],
    "provider_init_timeout": 60,
    "instance_label": null,
    "components": {
        "cao": "ok",
        "herdr": "ok",
        "herdr-core": "unavailable",
        "claude": "unavailable"
    }
}
```

Expect `status: ok` and the backend you meant. The `version` should match
`cao --version`.

```bash
cao info
```
```
Database path: <scratch-home>/db/cli-agent-orchestrator.db
Not currently in a CAO session.
```

Check the one-server-per-home rule by starting a second server on another port:

```bash
cao-server --port 19890
```
```
cao: another server (PID <server-pid>, port 19889, started <timestamp>) already owns
     <scratch-home>
     Stop it, or run this instance with a different CAO_HOME_DIR and --port.
     Two servers on one data directory corrupt inbox delivery and terminal state.
…
ERROR:    Application startup failed. Exiting.
```

```bash
curl -s "http://localhost:${CAO_API_PORT:-9889}/needs-you"
```
```json
{"items":[]}
```

An empty list is the normal answer. To see a plan item, run a script workflow while approval is
enforced (the default); the refusal records its plan, and `/needs-you` then lists it. Approving a
plan is a decision about that exact script, so do not approve one just to clear the list:

```json
{"items":[{"kind":"plan_approval","id":"plan-v2:<digest>","waiting_since":"<first refusal>",
  "workflow_name":"my-script","last_requested_at":"<latest refusal>"}]}
```

A `worker_question` item needs a terminal that is waiting on a prompt, such as a permission
dialog; its `waiting_since` is roughly when that wait began. The empty list and a sample plan item
above were checked in process against a scratch home (`TestClient`, no server started), not
against a live `cao-server`.

Tests: `test/api/`, `test/utils/test_server_lock.py`, `test/api/test_server_lock_lifespan.py`,
`test/services/test_needs_you.py`, `test/services/test_plan_requests.py`,
`test/api/test_needs_you_route.py`.
For task id handling, run `uv run pytest --no-cov -q test/mcp_server/test_task_tools.py
test/cli/commands/test_task.py`.
For mirrored task events and their launch-id join, run
`uv run pytest --no-cov -q test/services/test_task_event_mirror.py`.
For the backlog activation, checked walkthrough, and refresh fence, run
`uv run pytest --no-cov -q test/api/test_backlog.py test/services/test_backlog.py`.
The test suite points `CAO_API_PORT` at 1 and rejects loopback connections to
port 9889 at the socket boundary;
`test/test_default_port_isolation.py` drives this guard without contacting a live server.

## What usually lies

- **`components.claude: "ok"` doesn't mean Claude Code works.** Each component is
  `shutil.which()` on the server's own `PATH`, nothing more: no login, no version
  check (`api/main.py:2357-2358`, `api/main.py:2397-2404`). `claude` is the only provider probed
  there. For every provider, use `GET /agents/providers` (see
  [providers](providers.md)).
- **`components.herdr: "ok"` doesn't mean a herdr server is running.** It only means the
  `herdr` binary is on `PATH`. What decides the backend is `terminal_backend`
  (`api/main.py:2362-2367`).
- **A second server is refused even on a different port.** The lock is per CAO home, not
  per port (`utils/server_lock.py:57`; `api/main.py:1812-1825`). For a scratch server,
  set both `CAO_HOME_DIR` and `--port`.
- **The refused server exits with status 3, not 1.** The lock code raises
  `SystemExit(1)` (`utils/server_lock.py:223-226`), but it runs inside uvicorn's startup,
  and uvicorn reports a failed startup as exit status 3. A script that checks for `1`
  misses it. Seen on 2026-11-20 on CAO 2.5.5.
- **Inside a CAO agent pane, `cao-server` and `cao` point at the parent server.** CAO
  passes its own `CAO_API_HOST`, `CAO_API_PORT` and `CAO_HOME_DIR` to every pane
  (`utils/mcp_resolution.py:43-59`), and the tmux allowlist lets any `CAO_*` variable
  through ([tmux.md](../tmux.md#forwarding-env-vars-to-spawned-agents)). So a test or
  scratch server started from an agent pane uses the parent's home, unless you set these
  variables yourself.
- **`cao info` is not a health check.** It calls the server only when the current tmux
  session (or `CAO_SESSION_NAME`) starts with `cao-`. Anywhere else it prints "Not
  currently in a CAO session." whether a server is running or not
  (`cli/commands/info.py:43-78`).
- **`cao-server --host ::` can't be reached by its own agents.** The server listens
  IPv6-only, and the address CAO passes to agents can't express an IPv6 host. Use
  `0.0.0.0`; agents are then pointed at `127.0.0.1` (`api/main.py:12776-12790`).
  Checked live on 2026-10-26.
- **`/needs-you` is empty but a pane is waiting on a prompt (tmux).** The list reads the status
  monitor's last applied (cached) reading and never re-detects
  (`services/needs_you.py`, `terminal_service.live_status_of_row`, whose docstring says a stuck
  `processing` "keeps its last reading until something calls `get_status`"). So a terminal whose
  cached status is stale is missing: right after a server restart until the monitor reads its pane,
  and, when the cache holds a stale `processing`, possibly for much longer. Waiting does not
  necessarily fix it on a quiet pane. Open the terminal, which asks the monitor. Unverified on a
  live server.
- **A blocked Herdr pane is missing, or listed after it was answered.** On Herdr and Herdr app
  the status is the newest `launch_status_events` row of the terminal's current launch
  (`database.get_latest_status`), because nothing feeds the status monitor's cache there. A pane
  Herdr cannot identify, a state CAO does not map, and a status event CAO did not hear (or whose
  write failed) all leave the previous row in force. Wait for the pane's next status event. After
  a `cao-server` restart Herdr rewrites each managed pane's status; Herdr app does not, so a pane
  answered while the server was down stays listed until its next event. tmux does not read these
  rows at all, on purpose. Every limit is in
  [api.md](../api.md#events-and-ag-ui) under `GET /needs-you`. Not run against a live Herdr;
  pinned by `test/services/test_needs_you_herdr.py`.
- **`waiting_since` is `null`.** The newest recorded status is not `waiting_user_answer`, so the
  current wait is not recorded yet; the terminal is still listed (`database.get_waiting_since`).
  It fills in once the row is written. It is also `null` on tmux when the only waiting row was
  lost with the launch window (see "later than the prompt appeared" below).
- **`waiting_since` is earlier than the prompt appeared.** It is approximate: a lost status write,
  or an answer followed at once by a new question
  can make a new question inherit an older time. The wait is computed from that
  time, so the computed wait is too long: read it as "at most this long". There is no fix.
  Details in [api.md](../api.md#events-and-ag-ui). Pinned by
  `test_a_lost_status_write_makes_the_time_too_early_and_this_is_known` and
  `test_an_answer_followed_at_once_by_a_new_question_is_one_run`.
- **`waiting_since` is later than the prompt appeared (or `null`).** After a restart
  the monitor starts with nothing cached and lets an initial `unknown` through
  (`services/status_monitor.py`, `_apply_detection_locked`), which breaks the run of waiting rows,
  so the time starts again at the later row. The computed wait is too short: read it
  as "at least this long". Pinned by
  `test_a_restart_that_first_writes_unknown_starts_the_wait_again`.
- **A plan item stays after you edited or deleted the script.** An edited plan has a new
  `plan_id`, and the old request stays listed; so does the request of a deleted workflow. Nothing
  prunes or dismisses a request yet. Ignore it. Dismissing a request is planned for a later
  change. Approve a plan only if you mean that its exact script may run.
- **The plan items vanished but the requests are still there.** Plan items are listed only while
  workflow approval is required. With `workflow.require_approval` off, no plan item is listed;
  the stored requests show again when it is turned back on (`services/needs_you.py`).
- **`needs_you.closed` appears long after the approval.** Approving a plan writes no record row, so
  the row is closed, and its event written, at the next refusal of any plan or the next database
  start-up step. That runs at server start and in commands such as `cao init`, `cao task` and `cao
  schedule`, and each process uses its own `events.enabled`, so a command run with events off can
  close a row with no event. Read the payload's `closed_at` for the approval time, not the event's
  `ts`. Likewise a `needs_you.opened` with `source` `backfill` carries the first refusal in
  `raised_at` (`services/needs_you_record.py`, `services/plan_requests.py`,
  [event-store.md](../event-store.md#needs-you-events)).
- **`closed_via` `terminal` doesn't prove that a person typed.** It means that the wait ended and
  CAO had typed no answer through `terminal_service.dispatch_input` or `send_special_key`, the two
  functions that note a send (`services/needs_you_record.py` `note_send`). A prompt that timed
  out, or a status misread for a moment, reads the same. So does an answer sent through CAO just
  before a server restart, because the note of the send is in memory. So does a start-up dialog
  that a provider answers by itself in `initialize` (Claude Code, Codex, Copilot, Kimi, Kiro,
  Qwen, Antigravity): it types through the backend directly, so it is not noted, and that row says
  `terminal` although CAO answered. Input that CAO holds or refuses (the inbox waiting while a
  person types, a pane-check hold, a bare shell, another agent in a Kiro pane) types nothing and
  leaves no note. A send that
  failed after it may have typed keeps its note; only a failure that proves nothing was typed
  (`InputNotSentError`, `TerminalNotFoundError`) drops it. One exception: a provider with
  `assume_processing_on_dispatch` (Vibe) is marked `processing` before it types, which closes the row
  as `answer`, and a failure that then proves nothing was typed does not reopen it.
  A `C-c` or `C-d` (also `C-C`, `C-D`) that
  CAO sends through `/key` or the interrupt tool is never noted, so if it ends the wait the row
  reads `answered` and `terminal`, not `ended`.
- **A `delete` close can be late.** A `worker_question` row that was still open when the server
  stopped, or whose close failed, is closed at the next database start-up step, and its `closed_at`
  is that step's time. A wait time computed from it can be too long
  (`clients/database.py` `_migrate_needs_you_record`).
- **A prompt answered in the pane closes its row when work resumes, for some providers.** A
  provider with `waiting_release_on_processing` (Kiro) leaves `waiting_user_answer` at the first
  settled `processing` after the dialog, so the row closes then as `answered` and `terminal`. For
  the others the status holds until the turn ends, and so does the row
  (`services/status_monitor.py` `_apply_detection_locked`).
- **A dialog that status doesn't report has no `worker_question` row.** Only a status of
  `waiting_user_answer` opens a row. A dialog that the native-status pane check finds while the
  status reads something else (`services/terminal_service.py` `_check_pane_for_unreported_dialog`)
  holds machine input, and the row stays unwritten.
- **An open `worker_question` row isn't in `/needs-you`.** The record keeps a question open through
  `unknown`; the list shows only what reads `waiting_user_answer` now. It closes at the next status
  that shows the wait ended (`services/needs_you_record.py` `record_question_status`). On Herdr app
  that can take a while: an agent answered while the event stream was down is not read again until
  its status next changes (`services/herdr_app_inbox_service.py` `load_snapshot`).
- **Two questions, one `worker_question` row.** A row is one unbroken wait. If an answer leads
  straight to the next question, no other status is recorded in between, so the second question has
  the first one's `raised_at` (`clients/database.py` `get_waiting_since` has the same limit).
- **No `needs_you.*` event for an item doesn't mean nothing waited.** Rows written while events were
  disabled get no `needs_you.opened`, and pruned events are gone; read `needs_you_record`
  (`services/event_store.py` `sweep`, [event-store.md](../event-store.md#needs-you-events)).
- **A refused script start shows up in `/needs-you` but not in `GET /workflows/runs`.** A refused start still writes no run row. The item is a plan-level record,
  not a run (`services/plan_requests.py`).
