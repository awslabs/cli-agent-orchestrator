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
  `backlog.enabled` and `tasks.enabled`.

## How a user reaches it

- `cao-server` (flags: `--host`, `--port`, `--terminal tmux|herdr|herdr-app`,
  `--agents-dir`, `--decision <point>=off|shadow|on`).
- `cao init`, `cao info`, `cao --version`.
- `cao backlog status` and the operator commands in the backlog walkthrough.
- `curl http://localhost:${CAO_API_PORT:-9889}/health`.
- `curl "http://localhost:${CAO_API_PORT:-9889}/journal?limit=1"`.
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

Tests: `test/api/`, `test/utils/test_server_lock.py`, `test/api/test_server_lock_lifespan.py`.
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
