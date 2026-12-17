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
  next to its `launch_records` row. The `terminal.created` event in `cao_events` carries
  the same parent as an optional `parent` object. Drive: launch a team, then
  `sqlite3 <home>/db/cli-agent-orchestrator.db "select primitive, parent_source,
  parent_terminal_id from spawn_edges order by id"`, or
  `curl -s 'localhost:9889/journal?kind=terminal.created'`.
- **`GET /journal`**: ordered, retained lifecycle metadata from `cao_events`;
  unlike `/events/history`, it works without the MCP Apps surface. A failed
  inbox delivery records each attempt (`final=false` for a retry); removing
  a terminal row records `terminal.ended`. Disabling events also pauses
  retention until recording is re-enabled.
- **`GET /needs-you`**: one read-only list of what is waiting for a person, oldest first
  (issue #1669, first step). Two kinds of item, metadata only: a `worker_question` is a
  terminal whose cached status (the status monitor's last reading; on Herdr and Herdr app, the
  newest status row of its current launch) is `waiting_user_answer`, timed from
  `launch_status_events`; a
  `plan_approval` is a script plan that was refused and has no row in
  `workflow_plan_approval`. The plan half rests on the `workflow_plan_request` table, written
  beside each of the three approval-gate refusals (`services/approval_gate.py`,
  `ensure_plan_approved_recorded`). It is not an approval and not a run. Nothing is deleted.
- Settings and env vars: [configuration.md](../configuration.md). API reference:
  [api.md](../api.md).

## How a user reaches it

- `cao-server` (flags: `--host`, `--port`, `--terminal tmux|herdr|herdr-app`,
  `--agents-dir`, `--decision <point>=off|shadow|on`).
- `cao init`, `cao info`, `cao --version`.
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
CLI Agent Orchestrator initialized successfully. Seeded 16 builtin skills.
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
  (`database.get_latest_status`), because nothing feeds the status monitor's cache there. Both
  services write a row whenever the pane's reported state changes between working, blocked, done
  and idle. A pane Herdr cannot identify (it reports `unknown`, for example a launch wrapped in
  `podman exec` or `docker exec`) gets no row and is never listed, even when
  `GET /terminals/{terminal_id}` reads `waiting_user_answer` from its screen. A move to a state CAO
  does not map (`unknown`, or `error` on Herdr app) writes no row, so the previous row stays in
  force. A status event CAO did not hear, or whose write failed, leaves the previous row in force,
  until the pane's next status event. After a `cao-server` restart Herdr writes each managed
  pane's current status again when it reconnects and can read a snapshot; Herdr app does not, so a
  pane answered while the server was down stays listed until its next event. Terminals left from
  a different backend are judged by the current one. Not run against a live Herdr; pinned by
  `test/services/test_needs_you_herdr.py`. tmux does not read these rows at all, on purpose: after
  a restart its last row can be hours old.
- **`waiting_since` is `null`.** The newest recorded status is not `waiting_user_answer`, so the
  current wait is not recorded yet; the terminal is still listed (`database.get_waiting_since`).
  It fills in once the row is written.
- **`waiting_since` is earlier than the prompt appeared.** It is approximate. If the status row
  written after an answer was lost (`record_launch_status_event` swallows a failed write), or the
  answer was followed at once by a new question so no row separates them, the next question joins
  the earlier run and takes its time. Pinned by `test_a_lost_status_write_makes_the_time_too_early_and_this_is_known`
  and `test_an_answer_followed_at_once_by_a_new_question_is_one_run`. Rows from before the
  terminal's current launch are not counted, so a reused terminal id does not inherit an old wait,
  unless the launch's own record failed to write (best effort), in which case it can. A status row
  written during provider initialization is also lost when that id was used before and the earlier
  launch was never closed: the launch record is written after initialization
  (`terminal_service.create_terminal`), and the window opens at it. That needs a 32-bit terminal
  id collision with an earlier unclosed launch. Pinned by
  `test_known_limit_a_row_written_before_the_new_launch_record_is_dropped`.
- **`waiting_since` is later than the prompt appeared, after a restart.** The monitor starts
  with nothing cached, and `StatusMonitor` lets an initial `unknown` through
  (`services/status_monitor.py`, `_apply_detection_locked`: "The initial UNKNOWN"). That row
  breaks the run of waiting rows and the time starts again. Pinned by
  `test_a_restart_that_first_writes_unknown_starts_the_wait_again`.
- **A plan item stays after you edited or deleted the script.** An edited plan has a new
  `plan_id`, and the old request stays listed; so does the request of a deleted workflow. Nothing
  prunes or dismisses a request yet. Ignore it. Dismissing a request is planned for a later
  change. Approve a plan only if you mean that its exact script may run.
- **The plan items vanished but the requests are still there.** Plan items are listed only while
  workflow approval is required. With `workflow.require_approval` off, no plan item is listed;
  the stored requests show again when it is turned back on (`services/needs_you.py`).
- **A refused script start shows up in `/needs-you` but not in `GET /workflows/runs`.** A refused start still writes no run row. The item is a plan-level record,
  not a run (`services/plan_requests.py`).
