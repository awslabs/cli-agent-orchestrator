# sessions-and-terminals

A session is a named container (a tmux session, a herdr workspace, or a Herdr space in the herdr-core session)
that holds one or more terminals. Each terminal runs one agent CLI (or a restored shell)
and has an 8-character hex ID, a window name, and a live status.

Code citations in this entry were checked against commit
`8ab4cae9d0e71882e62451cdb754aafd9c94675b`.

## What exists

- **`cao launch`** (`cli/commands/launch.py:239`): starts a new session and its first
  terminal, then attaches interactively unless `--headless` is passed.
- **`cao session`** (`cli/commands/session.py:76`): `list`, `status`, and `send`
  subcommands for inspecting sessions and sending follow-up messages.
- **`cao terminal`** (`cli/commands/terminal.py:15`): `restore <terminal_id>` recreates
  a plain shell window with saved scrollback inside an existing session.
- **`cao shutdown`** (`cli/commands/shutdown.py:47`): tears down one session
  (`--session <name>`) or all sessions (`--all`), snapshotting terminals first.
- **Session and terminal API** (`api/main.py:5189-5655`, `6248-6910`, `11444`):
  `POST /sessions`, `GET /sessions`, `GET /sessions/{session_name}`,
  `DELETE /sessions/{session_name}`, `GET /sessions/{session_name}/terminals`,
  `GET /terminals/{terminal_id}`, `GET /terminals/{terminal_id}/output`,
  `POST /terminals/{terminal_id}/input`, `POST /terminals/{terminal_id}/exit`, and
  `DELETE /terminals/{terminal_id}`.
- **Why a start failed** (`utils/start_failure.py`): a `POST /sessions` that answers 400, 424
  or 500 (but not the `memory_pack` or ephemeral-policy refusal) sends an
  `X-CAO-Start-Reason` header (`name_taken`, `directory_missing`, `provider_invalid`,
  `profile_missing`, `profile_not_loaded`, `profile_refused`, `identity_unconfirmed`,
  `provider_failed`,
  `provider_not_ready`, `shell_not_ready`, `unknown`), with
  `X-CAO-Start-Provider` and, for `provider_not_ready`,
  `X-CAO-Start-Init-Timeout-Follows-Setting: true|false`, and with `true`
  `X-CAO-Start-Init-Timeout-Seconds` (the value the wait read) and
  `X-CAO-Start-Init-Timeout-Setting: server|profile` (whose value it was). A CLI that exited
  during startup (`ProviderExitedError`) is `provider_failed`. The body is unchanged (FastAPI's
  `HTTPException` `{"detail": ...}`; the 424 keeps `terminal_id`). The raise site's exception
  class declares the reason (`declare(...)` on a builtin exception, or a `start_failure()`
  method); the API never reads the text, and the exception's type and text are unchanged. See
  [api.md](../api.md).
- **Terminal lifecycle and snapshots** ([terminal-lifecycle.md](../terminal-lifecycle.md)):
  clean deletion writes `<terminal_id>.scrollback` and `<terminal_id>.snapshot.json`
  under `$CAO_HOME_DIR/logs/terminal/` before killing the pane.

## How a user reaches it

- Launch headless with an initial prompt:
  `cao launch --agents <profile> --provider <name> --headless "<message>"`
- List or inspect sessions:
  `cao session list [--json]` and `cao session status <session> [--terminal <id>] [--workers] [--json]`
- Send a follow-up message:
  `cao session send <session> "<message>" [--terminal <id>] [--async]`
- Tear down a session:
  `cao shutdown --session <session>` or `cao shutdown --all`
- Restore a deleted terminal into an existing session:
  `cao terminal restore <terminal_id>`
- HTTP API (default `http://localhost:9889`): `/sessions`, `/sessions/{session_name}/terminals`,
  `/terminals/{terminal_id}`, `/terminals/{terminal_id}/output`. See [api.md](../api.md).

## How to drive it

Start a scratch server on port `19889` with `mock_cli` on `PATH` (see
[README](README.md#conventions) and [providers](providers.md)):

```bash
export CAO_HOME_DIR="$(mktemp -d)" CAO_API_PORT=19889
export PATH="$PWD/test/providers/fixtures/bin:$PATH"
cao init
cao-server --port 19889
```

In another terminal with the same `CAO_HOME_DIR` and `CAO_API_PORT`:

```bash
cao launch --agents developer --provider mock_cli --headless "hello map"
```
```
Session created: cao-71da26a0
Terminal created: developer-6eb5
hello map
```

Inspect the session and resolve the 8-character `terminal_id`:

```bash
cao session list
```
```
SESSION                   CONDUCTOR    STATUS          TERMINALS 
-----------------------------------------------------------------
cao-71da26a0              b6ae9fc2     completed       1         
```

```bash
cao session status cao-71da26a0 --json
```
```json
{
  "session": "cao-71da26a0",
  "conductor": {
    "id": "b6ae9fc2",
    "agent_profile": "developer",
    "provider": "mock_cli",
    "model": null,
    "model_honored": false,
    "status": "completed",
    "ephemeral": false,
    "launch_uid": "0f0c2f0e-6c1c-4c3e-9d0e-0d5a4c1b7a52",
    "last_output": "hello map"
  }
}
```

Query the terminal and its output over HTTP using that `id`, send a follow-up, and shut
down:

```bash
curl -s "http://127.0.0.1:19889/terminals/b6ae9fc2/output?mode=last" | python3 -m json.tool
```
```json
{
    "output": "hello map",
    "mode": "last"
}
```

Start a second session with the same name to see a refused start's reason header (CAO
releases after 2.8.0):

```bash
curl -s -i -X POST "http://127.0.0.1:19889/sessions?agent_profile=developer&provider=mock_cli&session_name=cao-71da26a0" | grep -iE '^HTTP|^x-cao-start|^\{'
```
```
HTTP/1.1 400 Bad Request
x-cao-start-reason: name_taken
{"detail":"Session 'cao-71da26a0' already exists"}
```

```bash
cao session send cao-71da26a0 "follow up"
cao shutdown --session cao-71da26a0
ls -la "$CAO_HOME_DIR/logs/terminal/"
```
```
follow up
✓ Shutdown session 'cao-71da26a0'
-rw------- 1 … b6ae9fc2.log
-rw------- 1 … b6ae9fc2.scrollback
-rw------- 1 … b6ae9fc2.snapshot.json
```

## What usually lies

- **Symptom:** `GET /terminals/developer-6eb5` (using the `Terminal created:` value from
  `cao launch`) fails with HTTP 422 `String should match pattern '^[a-f0-9]{8}$'`.
  **Cause:** `cao launch` prints `terminal['name']` (the tmux window name,
  `cli/commands/launch.py:591`), whereas `/terminals/{terminal_id}` requires the
  8-character hex `TerminalId` (`models/terminal.py:11`).
  **Fix:** Read `id` from `cao session list --json`, `cao session status <session> --json`,
  or `GET /sessions/{session}/terminals`.
- **Symptom:** `GET /terminals/{terminal_id}` answers 500 `Failed to get terminal: Terminal
  '<id>' exists but its stored row cannot be read: <column> …`, and `cao launch` keeps polling until its timeout.
  **Cause:** A column of the terminal's row is damaged: its JSON or timestamp does not decode,
  or the `Terminal` model refuses it. The worker may well be alive; on this route only a missing
  row is a 404. Some other routes still answer 404 for a damaged row. Not every damaged value
  gives this error: a BLOB in `delegate_tools`, `deferred_init_failure` or
  `memory_briefing`, an empty string or empty BLOB in `allowed_tools`, `group` or `metadata`, and
  JSON that is not an object in `deferred_init_failure` read as unset, with a 200. A few extreme
  values give a 500 that does not name both. [api.md](../api.md), "Sessions and terminals", has
  the table per column and the exceptions.
  **Fix:** Look at the worker in its pane, and correct the named column of the `terminals`
  row in CAO's database. `cao launch` continues once the row reads again. A damaged
  `initial_delivery` needs no edit: a restart of `cao-server` replaces it.
- **Symptom:** The MCP tools `delete_terminal`, `send_message` with an explicit receiver and
  `report_outcome` with a `terminal_id`, and `cao agent cancel` run inside a CAO terminal, refuse
  a caller's own worker with `Could not verify that terminal <caller> may act on terminal <target>
  (500 …); refusing.`
  **Cause:** The target's row cannot be read (the entry above), so CAO cannot check who created
  it, and the ownership check fails closed. A worker's `send_message` to its own supervisor is
  not refused: the worker's own row names the supervisor. The message is stored when the damage
  is in a JSON column of the supervisor's row. It is not stored when the supervisor's
  `last_active` is damaged, or when any of its columns holds text that is not valid UTF-8:
  `POST /terminals/{terminal_id}/inbox/messages` then fails (404 for a malformed `last_active`),
  and the tool returns `Failed to deliver to terminal <supervisor>: …`.
  **Fix:** Repair the row as above. If the row decodes but the model refuses it, an operator's
  `DELETE /terminals/{terminal_id}` still works, except when the damaged column is `tmux_session`
  or `tmux_window`: it then answers 200 and drops the row, but leaves the agent's window running.
  Repair those two columns first.
- **Symptom:** `cao session status --json` scripts break when `--terminal <id>` is added.
  **Cause:** Without `--terminal`, the JSON payload nests the target under `"conductor"`;
  with `--terminal`, it nests it under `"terminal"` (`cli/commands/session.py:181-190`).
  **Fix:** Key off `"terminal"` when passing `--terminal`, or read
  `GET /terminals/{terminal_id}` directly.
- **Symptom:** After the conductor terminal is deleted, `cao session status` reports a
  worker as the conductor.
  **Cause:** `GET /sessions/{session_name}/terminals` orders terminals oldest-first and
  `cao session status` / `cao session list` treat index 0 as the conductor
  (`api/main.py:6255-6265`, `cli/commands/session.py:45-56`).
  **Fix:** Pass `--terminal <id>` when targeting a specific surviving terminal.
- **Symptom:** `GET /sessions` shows `"status": "detached"` even while an agent is
  running or completed.
  **Cause:** `GET /sessions` returns the live backend session attachment state (e.g.,
  tmux `active` vs `detached` from attached clients), not the agent's status
  (`services/session_service.py:321-347`, `clients/tmux.py:2322-2331`).
  **Fix:** Read live agent status from `GET /sessions/{session_name}/terminals`
  (`api/main.py:6276-6280`) or `GET /terminals/{terminal_id}` (`api/main.py:6287-6297`).
- **Symptom:** `cao terminal restore <id>` fails after `cao shutdown --session <name>`
  even though `<id>.snapshot.json` exists.
  **Cause:** `restore` creates a plain shell window inside the original session and
  rejects missing sessions (`cli/commands/terminal.py:51-65`).
  **Fix:** Only use `cao terminal restore` when a terminal was deleted inside a still-live
  session; after session shutdown, read `$CAO_HOME_DIR/logs/terminal/<id>.scrollback`
  directly.
- **Symptom:** A client reads no `reason` on a refused `POST /sessions`.
  **Cause:** The reason is the `X-CAO-Start-Reason` response header, never a body field (the
  body is exactly the older one, so CodeQL's py/stack-trace-exposure sees no new sink). Only a
  400, 424 or 500 sends it, and only CAO releases after 2.8.0. A 403 (delegation ceiling), a 404
  (`lookup_only`), a 429 (terminal cap) or a 422 from request validation sends none, and
  neither do two 400/500 answers: a `memory_pack` in the body and an ephemeral-policy refusal
  (`api/main.py` `create_session`, `_idempotent_create_failed_response`). A browser on another
  origin cannot read it: it is not in CORS `expose_headers`.
  **Fix:** Read the header (case-insensitive); treat a missing or unknown one as `unknown`;
  never match `detail` text, which echoes the request and changes between releases.
- **Symptom:** `provider_not_ready` says `X-CAO-Start-Init-Timeout-Follows-Setting: false`, but
  raising `provider_init_timeout` was expected to help.
  **Cause:** That provider's readiness wait is a fixed number of seconds in the provider
  (Copilot 60 s, Hermes and OpenCode 120 s, `mock_cli` 15 s), which the setting does not change.
  The raise site says so (`provider_not_ready_error(..., follows_init_timeout=False)`). A wait of
  `max(floor, provider_init_timeout)` (Kimi and MiniMax 120 s, Qwen and Antigravity 180 s) says
  `false` too while the setting is below the floor.
  **Fix:** Check that the CLI starts by itself, or choose another provider.
- **Symptom:** a profile's own `provider_init_timeout` was raised, and `kiro_cli` (or
  `cursor_cli`, `omp`) still times out at CAO's value.
  **Cause:** those providers read only CAO's `provider_init_timeout`; their failure says
  `X-CAO-Start-Init-Timeout-Setting: server` and the value they read.
  **Fix:** raise CAO's setting (`CAO_PROVIDER_INIT_TIMEOUT`), as the header says.
  `test/providers/test_start_failure_raise_sites.py` ties each raise site's setting to its source.
