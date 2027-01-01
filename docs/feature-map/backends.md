# backends

A backend is where CAO's agent terminals actually run. Status detection and inbox
delivery work differently on each one, so a check that passes on tmux can fail on herdr.
Know which backend you're on before you trust a status.

Code citations in this entry were checked against commit `5a417bb55c4c32a1c7cc0255d20d274252603283`;
the `remote` notes against `3f7bffd51412099b38081223ef419031b968bc7a`.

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
- **`remote`** (experimental): `backends/remote_backend.py`. The server runs no terminal.
  Each one is placed on a `cao-runner` that dials the server's runner hub
  (`runner/hub.py`, port 9891) and drives tmux on its own host. Only `claude_code` and
  `mock_cli` launch there. See [remote-runners.md](../remote-runners.md).
- **`BackendFactory`** picks one at startup (`backends/factory.py:27-107`).

## How a user reaches it

Precedence, highest first (`backends/factory.py:3-4`, `services/config_service.py:230-233`):

1. `cao-server --terminal tmux|herdr|herdr-app|remote`
2. `CAO_TERMINAL_BACKEND`
3. `terminal.backend` in `settings.json` (or `cao config set terminal.backend <name>`)
4. `tmux`

Session names: `terminal.herdr_session` / `CAO_HERDR_SESSION` (default `cao`) for herdr,
and `terminal.herdr_app_session` / `CAO_HERDR_APP_SESSION` (default `cao`, never
`default`) for herdr-app.

For `remote`, the server also needs `CAO_RUNNER_TOKEN_FILE` (or `CAO_RUNNER_TOKEN`), and
each runner needs `CAO_RUNNER_SERVER_URL` and the same token
([remote-runners.md](../remote-runners.md#configuration)).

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

**remote** (captured on 3.0-beta1 with tmux 3.5a), with one scratch `HOME` and
`CAO_HOME_DIR` for the server, another for the runner (it stands in for a second
host), and a private `TMUX_TMPDIR` (first trap below). The token is any random string
in a file with mode 600:

```bash
export CAO_API_PORT=19889 CAO_RUNNER_PORT=19891 CAO_RUNNER_TOKEN_FILE=<scratch>/token
cao-server --port 19889 --terminal remote
```

In a second shell, with the runner's `HOME` and `CAO_HOME_DIR` and the same token file:

```bash
CAO_RUNNER_SERVER_URL=ws://127.0.0.1:19891 CAO_RUNNER_ID=local-a CAO_RUNNER_MAX_TERMINALS=2 cao-runner
curl -s http://localhost:19889/runners | python3 -m json.tool | grep -E 'runner_id|terminals'
```
```
… INFO cli_agent_orchestrator.runner.agent: runner local-a connected to ws://127.0.0.1:19891
        "runner_id": "local-a",
        "terminals": [],
```

Back in the server's shell:

```bash
cao launch --agents developer --provider mock_cli "hello remote"
cao launch --agents developer --provider mock_cli --headless "hello remote"
tmux show-environment -t cao-<id> CAO_TERMINAL_ID   # the runner's tmux
cao shutdown --session cao-<id>
```
```
Error: This cao-server runs terminals on cao-runners (terminal backend 'remote'); interactive attach is not supported. Relaunch with --headless.
Session created: cao-<id>
Terminal created: developer-<suffix>
hello remote
unknown variable: CAO_TERMINAL_ID
✓ Shutdown session 'cao-<id>'
```

The `unknown variable` line is the #2058 check. The tmux session's own env must not hold
the first terminal's id: if it did, every window opened later in that session would
start as that terminal. The runner takes the id back out right after it creates the
session (`runner/agent.py:871-886`). A second terminal in the session
(`POST /sessions/cao-<id>/terminals?provider=mock_cli&agent_profile=developer`) answers
201 and leaves it unknown too. Afterwards `/runners` shows `"terminals": []` again.

Tests: `test/backends/` (for example `test_herdr_backend.py`,
`test_herdr_inbox_service.py`, and `test_backend_signatures.py` for every backend) and
`test/runner/` for `remote`.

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
- **The fast inner loop skips every remote-runner end-to-end test.**
  `-m "not e2e and not integration"` from AGENTS.md deselects
  `test/runner/test_remote_server_e2e.py` and `test_remote_assign_e2e.py`, because both
  are `integration`-marked (`test_remote_server_e2e.py:34-35`). That is how #2058, a 500
  on every remote launch, got through. After touching the `TerminalBackend` contract or
  the runner, run `uv run pytest test/runner/ -m "not e2e"`.
  `test/backends/test_backend_signatures.py` is not integration-marked; it fails when a
  backend misses a parameter that `TerminalBackend` gained.
- **An old runner against a new server is not a reconnect loop.** The hub closes with
  code 4400 (`runner/hub.py:536-541`), and the runner exits 1 with
  `runner hub rejected this runner: received 4400 (private use) server speaks runner
  protocol 2` (`runner/agent.py:286-290`). On Kubernetes this shows up as the runner pods
  crash-looping while the server stays healthy. Roll out server and runner images
  together ([remote-runners.md](../remote-runners.md#restart-and-reconnect)).
- **`terminal.remote_providers` can only narrow `claude_code,codex,mock_cli`.** A provider
  outside that default is logged as an error and ignored, not enabled
  (`backends/factory.py:111-122`).
- **On `remote`, a workplace conductor gets no Stop hook.** The hook runs beside the
  agent and claims work over loopback only, which an agent on a runner never is. So
  `cao launch --workplace` passes no hook and says why
  (`cli/commands/workplace.py:396-397`), and `POST /sessions` refuses
  `stop_hook_workplace` with 400 (`api/main.py:663-671`). With `backlog.wake.message`
  on, the conductor is still woken by a typed message
  ([backlog.md](../backlog.md#waking-an-idle-conductor)). Without it, ask the
  conductor to check `backlog_list`.
- **On `remote`, the inbox doesn't wait while a person types.** `RemoteBackend` keeps
  the base `has_recent_client_input`, which answers no (`backends/base.py:588-597`):
  the server can't see the tmux clients on a runner. The input box itself is read on
  the runner, which gets `input_pane` with each `get_history`
  (`backends/remote_backend.py:575-604`).
