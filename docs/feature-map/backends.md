# backends

A backend is where CAO's agent terminals actually run. Status detection and inbox
delivery work differently on each one, so a check that passes on tmux can fail on herdr.
Know which backend you're on before you trust a status.

Code citations in this entry were checked against commit `5a417bb55c4c32a1c7cc0255d20d274252603283`.

## What exists

- **`tmux`** (default, stable): `backends/tmux_backend.py`. CAO reads pane output and
  matches patterns to detect status; the inbox watchdog polls. See [tmux.md](../tmux.md).
- **`herdr`** (experimental): `backends/herdr_backend.py` and
  `services/herdr_inbox_service.py`. A CAO session is a herdr workspace, and a terminal is
  a tab. herdr reports agent status over a Unix socket, so inbox delivery is
  event-driven. See [herdr.md](../herdr.md).
- **`herdr-app`** (experimental): `backends/herdr_app_backend.py`. Terminals run in a
  herdr-core (`hc`) session that the Herdr desktop app can show. See
  [herdr-app.md](../herdr-app.md).
- **`BackendFactory`** picks one at startup (`backends/factory.py:27-107`).

## How a user reaches it

Precedence, highest first (`backends/factory.py:3-4`, `services/config_service.py:230-233`):

1. `cao-server --terminal tmux|herdr|herdr-app`
2. `CAO_TERMINAL_BACKEND`
3. `terminal.backend` in `settings.json` (or `cao config set terminal.backend <name>`)
4. `tmux`

Session names: `terminal.herdr_session` / `CAO_HERDR_SESSION` (default `cao`) for herdr,
and `terminal.herdr_app_session` / `CAO_HERDR_APP_SESSION` (default `cao`, never
`default`) for herdr-app.

## How to drive it

These use `mock_cli`, so no provider login is needed (see [providers](providers.md) for
putting it on `PATH`). On herdr, start the herdr server from a shell with
`test/providers/fixtures/bin` on `PATH`: an already-running herdr server keeps its old
environment, so stop your existing test server first and use a scratch session name
(`backends/herdr_backend.py:1228-1248`).

**tmux**, with a server started by plain `cao-server`:

```bash
curl -s http://localhost:9889/health | python3 -m json.tool | grep backend
```
```
    "terminal_backend": "tmux",
```

```bash
cao launch --agents developer --provider mock_cli --headless "hello map"
tmux list-sessions
cao shutdown --session cao-<id>
```
```
Session created: cao-<id>
Terminal created: developer-<suffix>
hello map
cao-<id>: 1 windows …
✓ Shutdown session 'cao-<id>'
```

**herdr** (captured on CAO 2.5.4 with herdr 0.9.3), with the server started by
`cao-server --terminal herdr` with `CAO_HERDR_SESSION=cao-map` set:

```bash
curl -s http://localhost:9889/health | python3 -m json.tool | grep -E 'backend|herdr'
```
```
    "terminal_backend": "herdr",
        "herdr": "ok",
        "herdr-core": "unavailable",
```

```bash
cao launch --agents developer --provider mock_cli --headless "hello herdr"
herdr --session cao-map workspace list
```
```
Session created: cao-<id>
Terminal created: developer-<suffix>
hello herdr
{"id":"cli:workspace:list","result":{"type":"workspace_list","workspaces":[{"active_tab_id":"w1:t1","agent_status":"unknown","focused":true,"label":"cao-<id>","number":1,"pane_count":1,"tab_count":1,"workspace_id":"w1"}]}}
```

The workspace `label` is the CAO session name. Inbox delivery on herdr logs its trigger
(`trigger: herdr-event`, `herdr-settle`, `settled-sweep`, `reconcile-sweep`), so
`grep trigger: ~/.aws/cli-agent-orchestrator/logs/cao_*.log` shows whether the event path
is alive ([herdr.md](../herdr.md#event-driven-inbox-delivery)).

**herdr-app**, with a scratch `HOME` and `CAO_HOME_DIR`, and `hc` 0.1.22 on `PATH`:

```bash
export CAO_API_PORT=19889 CAO_HERDR_APP_SESSION=<scratch-session> HC_SESSION=<scratch-session>
cao-server --port 19889 --terminal herdr-app
curl -s http://localhost:19889/health | python3 -m json.tool | grep -E 'backend|herdr'
```
```
    "terminal_backend": "herdr-app",
        "herdr": "unavailable",
        "herdr-core": "ok",
```

```bash
cao launch --agents developer --provider mock_cli --headless "hello app map"
cao session status cao-<id> --json
HC_SESSION=<scratch-session> hc ls
```
```
Session created: cao-<id>
Terminal created: developer-<suffix>
hello app map
{"session":"cao-<id>","conductor":{"id":"<terminal-id>","provider":"mock_cli","status":"completed","last_output":"hello app map",…}}
{"hidden_finished":0,"terminals":[{"name":"cao-<id>",…}]}
```

With `--terminal <terminal-id> --json`, read the selected terminal from the
`terminal` key. The default session status uses the `conductor` key.

Stop only the scratch core with `HC_SESSION=<scratch-session> hc server stop`.
See [herdr-app.md](../herdr-app.md#enable-it) and its
[dedicated CAO window](../herdr-app.md#a-dedicated-cao-window).

Tests: `test/backends/` (for example `test_herdr_backend.py`,
`test_herdr_inbox_service.py`).

## What usually lies

- **A scratch `CAO_HOME_DIR` doesn't isolate the backend.** tmux uses your default tmux
  server ([tmux.md](../tmux.md#scrollback-depth-history-limit)). herdr finds its socket
  from `HOME` (or `XDG_CONFIG_HOME`) and the session name, so a scratch server with the
  default `cao` session talks to your real herdr session
  (`backends/herdr_backend.py:1205-1216`). For a fully separate run, also set `HOME` (or
  a different `terminal.herdr_session`). For tmux, set a private `TMUX_TMPDIR`
  **and** start the server with `env -u TMUX -u TMUX_PANE cao-server`; tmux gives
  `TMUX` priority over `TMUX_TMPDIR` inside an agent pane (see [DEVELOPMENT.md](../../DEVELOPMENT.md#running-tests)).
  Clear both variables for `tmux list-sessions` too.
  Never run `cao shutdown --all` against a shared tmux server.
- **`CAO_TERMINAL_BACKEND` left over in your shell beats `settings.json`.** A shell or
  pane that exported it quietly changes the backend of every server and test run started
  there (`services/config_service.py:230`). Tests then fail in inbox and dispatch code
  that the diff never touched. Check `curl /health` for `terminal_backend`, and unset
  `CAO_*` and `HERDR_*` before a test run.
- **herdr.md says herdr must be running before `cao-server` starts. It needn't be.**
  CAO starts `herdr --session <name> server` itself when the socket is missing, and
  waits up to 15 s for it (`backends/herdr_backend.py:1218-1263`). The
  troubleshooting text at [herdr.md](../herdr.md#socket-connection-errors-in-cao-logs)
  predates this. herdr.md also lists `--terminal` as `tmux` or `herdr`; `herdr-app` is
  accepted too (`api/main.py:12737-12742`).
- **That herdr server outlives `cao-server`.** It's started in its own session
  (`start_new_session=True`, `backends/herdr_backend.py:1243-1248`). After a test run or
  a scratch server, a `herdr --session cao server` process stays behind. Find yours by
  the socket it holds open under your own `HOME`, and stop only that one. Seen on
  2026-11-20.
- **`--env` values that work on tmux can fail on herdr.** On herdr, a forwarded
  value with shell characters such as `$ ; | & ! * ? < >` fails terminal creation; tmux
  accepts it (`backends/herdr_backend.py:1294-1299`).
- **`cao session list` empty after a server restart on herdr.** It's usually expected:
  startup removes database rows whose herdr tabs are gone, and logs
  `Startup DB cleanup: removed N ghost terminal(s)`
  (`services/herdr_inbox_service.py:469`).
- **A session visible in herdr but not in CAO.** `terminal.herdr_session` doesn't match
  the session herdr runs under. Compare with `herdr --session <name> workspace list`
  ([herdr.md](../herdr.md#session-visible-in-herdr-but-not-in-cao)).
- **Only an env allowlist reaches tmux agents.** Along with `HOME`, `PATH`, `SHELL`,
  `USER`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TERM`, `SSH_AUTH_SOCK`, `DISPLAY`,
  `XDG_RUNTIME_DIR`, `QWEN_HOME`, `QWEN_RUNTIME_DIR`, `DO_NOT_TRACK` and six
  allowlisted `CLAUDE_CODE_*` flags, CAO forwards unblocked `CAO_*`, `KIRO_*`,
  `MISE_*` and `AWS_*` keys (`clients/tmux.py:1330-1366`, `1411-1432`). For other
  permitted keys use `cao launch --env KEY=VALUE`; `AWS_CONFIG_FILE` and
  `AWS_SHARED_CREDENTIALS_FILE` are blocked even with `--env`
  (`utils/forwarded_env.py:94-99`, `clients/tmux.py:1379-1400`).
- **CAO raises the global tmux `history-limit` to 50000.** Your own tmux windows on the
  same server get it too ([tmux.md](../tmux.md#scrollback-depth-history-limit)).
- **On herdr-app, a native `error` status is ignored.** Inbox delivery also waits about
  10 s after a turn ends, so "delivered at once" isn't what to expect
  ([herdr-app.md](../herdr-app.md#behavior-to-know-about)).
- **On herdr, a snapshot pane's `terminal_id` is herdr's id, not CAO's.** CAO
  injects its own id as `CAO_TERMINAL_ID`, but `herdr api snapshot` reports a
  herdr-assigned value such as `term_…`. Exact cleanup records that id at
  workspace/tab create and uses it to prove the pane is still present, including
  after a cao-server restart (`backends/herdr_backend.py`, #1565). A terminal
  with no recorded herdr id (including pre-upgrade rows) cannot be proven absent,
  so the probe returns UNKNOWN. For an ordinary terminal, retention treats
  UNKNOWN as live and keeps the row past `RETENTION_DAYS`, logging a warning
  every sweep. Session listing and incarnation backfill skip those no-id rows
  instead of failing the session. Session and tab labels stay reusable and are
  not used as identity.
- **Pre-upgrade ordinary no-id herdr rows need a manual check before cleanup.**
  They never age out because a herdr snapshot reports herdr's own `terminal_id`,
  not the CAO id used before this upgrade, so CAO has no id to match or to
  prove absent. Deferred-init tombstones stay retained by design (next bullet).
  Inspect the row with
  `sqlite3 <home>/db/cli-agent-orchestrator.db "SELECT id, tmux_session, tmux_window FROM terminals WHERE id = '<terminal-id>';"`
  (use the database path printed by `cao info`; `<home>` is
  `~/.aws/cli-agent-orchestrator` unless `CAO_HOME_DIR` is set). If its
  `tmux_window` still appears in a live CAO row, do not touch that window;
  labels are reusable. Otherwise confirm in herdr that no pane belongs to the
  row, and close a still-running pane by its exact `pane_id` with the manual
  steps below. Once the pane is gone, remove the stale row with
  `delete_terminal_row` from `terminal_service` (which also clears its sidecars
  and delegation edges), or with `sqlite3` against the same database after
  stopping `cao-server`:
  `DELETE FROM terminals WHERE id = '<terminal-id>' AND backend_native_id IS NULL;`.
  Never delete by `tmux_window`.
- **No-id deferred-init tombstones on herdr are marked reclaimed, not proven
  gone.** Their registry row stays as the durable failure tombstone
  (`_retain_deferred_failure_tombstone`), and once worktree and provider cleanup
  succeeds its runtime is marked reclaimed (`deferred_init_runtime_reclaimed`)
  because a later retry cannot learn an id that was never stored. That cleanup
  therefore runs with no proof that the herdr pane is gone, and CAO will not
  close the pane itself. If the pane is still running, close it manually using
  the herdr session from `terminal.herdr_session` (default `cao`) as
  `<herdr-session>`. Workspace and tab labels are reusable, so a later
  replacement terminal can share both labels: before closing any pane, confirm
  that no live CAO row uses that `tmux_window`.
  1. Find the workspace whose `label` is the CAO session in
     `herdr --session <herdr-session> workspace list`, and record its
     `workspace_id`.
  2. Find the tab in that `workspace_id` whose `label` is the terminal row's
     `tmux_window` in `herdr --session <herdr-session> tab list`, and record its
     `tab_id`.
  3. Find the pane whose `tab_id` matches that `tab_id` in
     `herdr --session <herdr-session> pane list`, then close its `pane_id` with
     `herdr --session <herdr-session> pane close <pane_id>` (or in the herdr
     TUI). If no pane carries that `tab_id`, the pane is already gone.
