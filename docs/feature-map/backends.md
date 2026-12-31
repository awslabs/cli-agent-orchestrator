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

Start the [scratch server](README.md#conventions). It uses a private tmux socket
and puts the mock provider on PATH. No provider login is needed.

```bash
(
set -eo pipefail
if ! declare -F fmap_ready >/dev/null || ! fmap_ready; then
    echo "Run the feature-map scratch setup in this same Bash shell first." >&2
    exit 1
fi
fmap_run curl -fsS "$fmap_url/health" |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["terminal_backend"])'
fmap_run cao launch --session-name cao-map-backend --agents developer --provider mock_cli --headless "hello map"
fmap_run tmux -S "$fmap_socket" list-sessions
fmap_run cao shutdown --session cao-map-backend
)
```

Expect `tmux`, `hello map` and the `cao-map-backend` session in the tmux listing.
For Herdr, use the [Herdr setup guide](../herdr.md) with a separate Herdr session. A running Herdr server keeps its original PATH, so
start the scratch Herdr instance from a shell with `mock_cli` on PATH.
For Herdr app, use a [dedicated CAO core](../herdr-app.md#a-dedicated-cao-window).
Both checks need their backend binary installed and a distinct scratch instance.

## What usually lies

- **A scratch `CAO_HOME_DIR` doesn't isolate the backend.** tmux uses your default tmux
  server ([tmux.md](../tmux.md#scrollback-depth-history-limit)). herdr finds its socket
  from `HOME` (or `XDG_CONFIG_HOME`) and the session name, so a scratch server with the
  default `cao` session talks to your real herdr session
  (`backends/herdr_backend.py:1247-1258`). For a fully separate run, also set `HOME` (or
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
  With `terminal.herdr_auto_start` enabled by default, CAO starts `herdr --session <name> server` when the socket is missing, and
  waits up to 15 s for it (`backends/herdr_backend.py:1260-1305`). The
  troubleshooting text at [herdr.md](../herdr.md#socket-connection-errors-in-cao-logs)
  predates this. herdr.md also lists `--terminal` as `tmux` or `herdr`; `herdr-app` is
  accepted too (`api/main.py:12737-12742`).
- **That herdr server outlives `cao-server`.** It's started in its own session
  (`start_new_session=True`, `backends/herdr_backend.py:1285-1290`). After a test run or
  a scratch server, a `herdr --session cao server` process stays behind. Find yours by
  the socket it holds open under your own `HOME`, and stop only that one. Seen on
  2026-11-20.
- **`--env` values that work on tmux can fail on herdr.** On herdr, a forwarded
  value with shell characters such as `$ ; | & ! * ? < >` fails terminal creation; tmux
  accepts it (`backends/herdr_backend.py:1336-1341`).
- **A message to an exited agent isn't always refused on herdr.** For `codex`, `kiro_cli`,
  `omp` and `vibe`, CAO refuses messages and keys once the pane is back at the shell, but
  only when it is sure (`get_pane_current_command`, herdr 0.9.3) and only after the start
  has succeeded. In doubt it types them, as it does for providers without this check. In
  doubt means: the shell has any live child (a background job, a suspended agent, a prompt
  theme with a worker process), the shell in front isn't the pane's own (you ran `bash`
  inside it), or herdr's answer has another shape. So test an exit from a plain prompt with
  no background jobs. `opencode_cli` has no such check on herdr, and neither has a terminal
  without a saved shell name, such as one an older CAO started there.
- **`cao session list` empty after a server restart on herdr.** It's usually expected:
  startup removes database rows whose herdr tabs are gone, and logs
  `Startup DB cleanup: removed N ghost terminal(s)`
  (`services/herdr_inbox_service.py:469`).
- **A session visible in herdr but not in CAO.** `terminal.herdr_session` doesn't match
  the session herdr runs under. Compare with `herdr --session <name> workspace list`
  ([herdr.md](../herdr.md#session-visible-in-herdr-but-not-in-cao)).
- **A variable is missing inside a tmux agent.** Check the [env allowlist and
  forwarding rules](../tmux.md#forwarding-env-vars-to-spawned-agents).
- **CAO raises the global tmux `history-limit` to 50000.** Your own tmux windows on the
  same server get it too ([tmux.md](../tmux.md#scrollback-depth-history-limit)).
- **On herdr-app, a native `error` status is ignored.** Inbox delivery also waits about
  10 s after a turn ends, so "delivered at once" isn't what to expect
  ([herdr-app.md](../herdr-app.md#behavior-to-know-about)).
