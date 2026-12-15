---
feature: herdr
title: Set up a Herdr terminal backend
applies_to: cao config path, get and set, cao-server --terminal, GET /health, cao launch, session list, agent assign and send-message
user_steps: [3, 6, 8]
consent_before: [1, 3, 4, 5, 6, 7, 8]
touches: [dedicated CAO home, settings.json, server startup, Herdr binary, Herdr session, optional desktop machine entry, smoke-test terminals]
undo: false
---

# Set up a Herdr terminal backend

Ask your agent to “set up Herdr for my CAO sessions.” Choose the
[herdr TUI](../herdr.md) or the [Herdr desktop app](../herdr-app.md). The TUI
uses the `herdr` binary. The desktop backend uses herdr-core, whose CLI is `hc`.
A single CAO server uses one backend at a time.

**Why a runbook.** Most setup failures are quiet.

- CAO can attach to an existing socket when a name is reused. A different
  `--session` can hide workspaces from CAO. Startup reconciliation can delete
  old terminal rows when their panes are gone.
- Running `herdr update` or upgrading the package on only one side of a remote TUI
  connection can break every CAO call. Pin the same TUI version on the client and host.
- An open app can restart a stopped core while it still has a machine entry for it.
  App inbox delivery may wait about 10 seconds after a turn ends. Keys-only sends with
  shifted punctuation such as `?`, `!`, `_` or `:` are rejected before anything is typed.
- Antigravity (`antigravity_cli`) and Grok (`grok_cli`) need a provider-specific
  [launch and inbox check](#7-launch-and-check-inbox-delivery) before you rely
  on them with Herdr. Use tmux for either provider if that check fails.

## Before you start

- Both Herdr backends are experimental and opt-in. Get the user's OK before changing
  their backend.
- Use an installed CAO build on Linux or macOS, a configured provider and a profile for
  that provider. See [provider setup](providers.md). You need `python3`, `curl`, `lsof`
  and either `shasum` or `sha256sum` for the checks, `tar` for a core archive and
  tmux to switch back to it.
- Agree on the server host and account, a new dedicated CAO home, an unused
  loopback port, a fresh Herdr session name beginning with `cao-`, and the smoke
  test's working directory and profile. A new CAO home gives the first Herdr
  start an empty terminal registry, so startup reconciliation has no prior rows
  to delete. Leave any existing CAO server and personal Herdr sessions alone.
- For the desktop path, herdr-core 0.1.21 or later is required. The desktop app
  is needed to see the terminals in its UI. The core can run on its own.

### Rules for the agent

1. Stop at the first failed check and report the exact output. **Check before use**
   marks a vendor step that needs confirmation against the release for this platform.
2. Ask for the user's OK before creating the dedicated CAO home (step 1),
   installing binaries, changing server settings or startup, starting the
   server, adding a desktop machine, launching the smoke session or undoing
   setup (steps 3 through 8). Take provider costs into account.
3. Hand the user parts of steps 3, 6 and 8 to the user and wait for confirmation.
   Logins or SSH trust prompts are theirs to complete.
4. Report environment variable names only. Keep keys, auth headers and provider
   credentials out of commands and reports. Never dump the environment.
5. Use the exact host, settings path and session names agreed with the user. Ask
   one question at a time.

> **User step.** Give this step to the user and wait for them to confirm the check.

## The steps at a glance

1. Back up the server settings.
2. Probe this CAO build and record the server commands.
3. Verify and install the pinned binary.
4. Select the backend and session.
5. Start the dedicated server and check health.
6. Connect the desktop app, if chosen.
7. Launch and check inbox delivery.
8. Undo or switch to tmux.

## 1. Back up

On the server host, use an absolute CAO home path that does not exist yet.
The first config probe can create this directory, so get the user's OK before
running it. Use the agreed home and port in every CAO command in the guide,
including its server startup. Confirm the path before running
[Back up settings.json](snippets.md#back-up-settingsjson).

```bash
export CAO_HOME_DIR='<absolute path to new dedicated CAO home>'
export CAO_API_HOST=127.0.0.1
export CAO_API_PORT='<unused loopback port>'
test ! -e "$CAO_HOME_DIR" && test ! -L "$CAO_HOME_DIR" &&
  test "$(cao config path)" = "$CAO_HOME_DIR/settings.json" &&
  printf 'Settings path verified: %s/settings.json\n' "$CAO_HOME_DIR"
lsof -nP -iTCP:"$CAO_API_PORT" -sTCP:LISTEN -t
cao config get terminal.backend
```

**What you should see** is `Settings path verified: <path>/settings.json`, no listener output
(`lsof` exits 1 when none is found), and
`no settings.json at <path>: nothing to back up` from the snippet. Record the
resolved backend and path. Stop if the path exists, the port has a listener,
or the snippet finds settings.

## 2. Probe the build and record the server commands

Use the `cao` and `cao-server` from the same CAO installation. Once the
dedicated port has a listener, use
[Find the server's Python](snippets.md#find-the-servers-python)
to verify the running server and CLI match. Probe the CLI you will use now.

```bash
cao-server --help
cao config path --help
cao config get --help
cao config set --help
cao launch --help
cao session list --help
cao session status --help
cao agent assign --help
cao agent send-message --help
cao shutdown --help
```

Write down the exact start and stop commands for the dedicated server,
including its host, account, CAO home, port, chosen backend, verified binary
directory on `PATH`, and any startup overrides. For the TUI inbox check, start
it with `CAO_LOG_LEVEL` set to `DEBUG` for this rehearsal.

- For a foreground launch, record the complete invocation and the terminal
  where its owner will press Ctrl-C. For an agent-started background process,
  record the invocation and plan to use `kill -TERM <recorded PID>` only after
  matching that PID and its start time to the dedicated listener.
- For a managed service, obtain the owner's exact unit or job name, user or
  system scope, and stop and start commands. For example, a systemd user
  unit uses `systemctl --user stop '<unit>'` and
  `systemctl --user start '<unit>'` with its actual unit name. Record the
  exact changes to the startup configuration. The user handles those edits.
- Record the original commands and startup configuration for Undo. A new
  server has no prior process to stop. If switching this dedicated server to
  tmux later, record the tmux start command with the original PATH and
  logging settings.

For example, the foreground TUI plan uses the home and port from step 1 and
the exact verified binary directory from step 3.

```bash
PATH="$BIN_DIR:$PATH" CAO_LOG_LEVEL=DEBUG cao-server --host 127.0.0.1 --port "$CAO_API_PORT" --terminal herdr
```

**What you should see** is a complete start/stop plan for the chosen method.
The probes exit 0. The server help includes `--terminal {tmux,herdr,herdr-app}`.
Launch includes `--session-name`, `--provider`, `--headless` and `--auto-approve`. The session
and agent commands in the smoke test include `--json`. Shutdown includes
`--session`.

## 3. Verify and install the pinned binary

> **User step.** Choose an exact release and OS/CPU asset (**check before use**).
> For the TUI, get the binary asset and its SHA-256 digest from the
> [tagged Herdr release](https://github.com/herdrdev/herdr/releases).
> Use the exact version on both sides of a remote TUI connection. See the
> [EC2 runbook's pinning instructions](../../examples/deploy/ec2/AGENT-SETUP.md#0-a-new-laptop-install-the-tools).
> For herdr-core, use the versioned manifest at
> `https://releases.herdr.dev/core/<version>/manifest.json`. Under `targets`,
> use the same target's `url` and `sha256` for your OS and CPU. Choose 0.1.21
> or later. Get the asset and its published digest before continuing.
>
> In a temporary directory, set `ASSET` to the exact downloaded file and
> `PUBLISHED_SHA256` to its 64-character digest without any `sha256:` prefix.
> Save the version, filename and expected digest. If the publisher provides no
> digest for that exact asset, stop.
>
> ```bash
> ASSET='<path to the exact downloaded asset>'
> PUBLISHED_SHA256='<published sha256 for that asset>'
> if command -v sha256sum >/dev/null; then
>   printf '%s  %s\n' "$PUBLISHED_SHA256" "$ASSET" | sha256sum -c -
> else
>   printf '%s  %s\n' "$PUBLISHED_SHA256" "$ASSET" | shasum -a 256 -c -
> fi
> ```
>
> Continue only when that prints `<asset>: OK` and exits 0. For the TUI's raw
> binary asset, set `VERIFIED_BINARY` to the same file and `BIN_NAME` to `herdr`.
> For a herdr-core `.tar.gz` asset, list the verified archive with
> `tar -tf "$ASSET"` and find the `herdr-core` member. Set `STAGE` to an
> empty temporary directory and `MEMBER` to the exact member path.
>
> ```bash
> tar -xf "$ASSET" -C "$STAGE" "$MEMBER"
> VERIFIED_BINARY="$STAGE/$MEMBER"
> BIN_NAME=hc
> ```
>
> Use a new directory on the server's `PATH` so you can undo without overwriting
> an existing binary. From a shell with that directory on `PATH`, run:
>
> ```bash
> BIN_DIR='<new directory on the server PATH>'
> if mkdir -m 700 "$BIN_DIR" && install -m 0755 "$VERIFIED_BINARY" "$BIN_DIR/$BIN_NAME"; then
>   "$BIN_DIR/$BIN_NAME" --version
> fi
> ```

**What you should see** is `<asset>: OK`, followed by `herdr <pinned version>`
or `hc <pinned version>`. Before restarting, confirm that the intended server
startup resolves `herdr` or `hc` to that directory. Record the exact binary path
and where its directory was added to PATH for Undo. For a remote TUI compare
`herdr --version` from the client and host. Stop on a digest, path or version mismatch.

## 4. Select the backend and session

Use only the settings block for the backend you chose. Both settings default
to `cao`. Use a short, fresh name such as `cao-smoke-7f91` and keep it for
all later commands. Run the collision check on the server host, in the target
account and the startup plan's configuration and runtime directories. For a
pre-provisioned TUI service, use the ownership check below instead of the
fresh-socket check.

```bash
check_new_herdr_name() {
  case "$1" in
    *[!a-z0-9-]*) printf '%s\n' 'Use lowercase letters, digits and hyphens.'; return 1 ;;
    cao-?*) ;;
    *) printf '%s\n' 'Choose a fresh name beginning with cao- (default is reserved).'; return 1 ;;
  esac
  if [ -e "$2" ] || [ -L "$2" ]; then
    printf 'Stop: the path already exists: %s\n' "$2"
    return 1
  fi
  printf 'No existing socket at %s\n' "$2"
}
```

Use the TUI socket path below. If set, `XDG_CONFIG_HOME` must be an absolute,
nonempty directory. For the app, determine the exact core socket
path for the startup environment before checking it. On Linux with
`XDG_RUNTIME_DIR` set and no custom socket configured, it is
`$XDG_RUNTIME_DIR/herdr-core/<name>.sock`. If the runtime directory is unset,
the host is different, or the core has a socket setting, confirm its resolved
path with the owner. Stop if you cannot establish it.
Run named `hc` checks from outside an app terminal in a shell without
inherited `HC_SOCKET`, `HC_TERMINAL_SOCKET`, `HC_TERMINAL_ID` or `HC_SCOPE`.

```bash
HERDR_SESSION='<agreed TUI session name>'
TUI_SOCKET_PATH="${XDG_CONFIG_HOME-$HOME/.config}/herdr/sessions/$HERDR_SESSION/herdr.sock"
check_new_herdr_name "$HERDR_SESSION" "$TUI_SOCKET_PATH"
```

```bash
APP_SESSION='<agreed core session name>'
CORE_SOCKET_PATH='<confirmed absolute core socket path for that name>'
check_new_herdr_name "$APP_SESSION" "$CORE_SOCKET_PATH"
```

Check the target account's service definitions for the name, including
inactive units or jobs. Use a different name if a service already owns it
or the socket check fails. An intentionally pre-provisioned, dedicated TUI
service is the exception. Confirm its exact name and socket owner read-only
with the user, and have them make any service changes. Set
`terminal.herdr_auto_start` to `false` with their OK. In the server's startup
environment, `cao config get terminal.herdr_auto_start` must print `false`.
If `CAO_HERDR_AUTO_START` overrides the file, have the user correct the
startup environment. Keep the service out of the list of processes this
guide can stop.

For the TUI, use the same name in `herdr --session` and in CAO. CAO starts the
named Herdr server if its socket is absent and auto-start is enabled.

```bash
cao config set terminal.backend herdr
cao config set terminal.herdr_session "$HERDR_SESSION"
cao config get terminal.backend
cao config get terminal.herdr_session
```

For the desktop app, use a dedicated core session. The name `default` belongs
to the user's app. CAO starts its own named core if needed.

```bash
cao config set terminal.backend herdr-app
cao config set terminal.herdr_app_session "$APP_SESSION"
cao config get terminal.backend
cao config get terminal.herdr_app_session
```

A startup `--terminal` option overrides `CAO_TERMINAL_BACKEND`, which
overrides `terminal.backend`. Likewise `CAO_HERDR_SESSION` and
`CAO_HERDR_APP_SESSION` override their settings. Align any override in the
actual server startup with the choice above. [Terminal settings](../configuration.md#terminal-backend-terminal)

**What you should see** for a fresh backend is `No existing socket at <path>`
and confirmation that no service already owns that name. The TUI service
exception requires verified ownership and `false` for auto-start. Both paths
then print the chosen backend and exact session name as JSON strings.

## 5. Start the dedicated server and check health

Before startup, check for the database in the dedicated CAO home. A settings
backup cannot restore rows that TUI startup reconciliation deletes on an
existing server. Confirm the fresh name is still free immediately before
starting it. If using the TUI service exception, recheck its ownership and
effective auto-start setting instead.

```bash
DB_PATH="$CAO_HOME_DIR/db/cli-agent-orchestrator.db"
test ! -e "$DB_PATH" && test ! -L "$DB_PATH"
```

Continue only if this exits 0. Choose a new dedicated home if a database
already exists.

Show the user the exact commands from step 2 before asking for consent.
Include any service edit, the exact stop command or the fact that this is a
first start, and the start command with the backend, binary/PATH change and
temporary debug logging. Run the approved plan and confirm the dedicated port
is still set before using the verification block
in [Restart the server and wait for /health](snippets.md#restart-the-server-and-wait-for-health).
Record the new listener PID and start time. For a backend started by this
guide, record the now-present socket, the listening PID, and its process start
time (for example, use `lsof -nP -U` filtered to the exact recorded socket and
`ps -o pid,lstart,comm` for the owner). Keep these for the ownership check in
Undo.

Follow [Reconnect your MCP connection](snippets.md#reconnect-your-mcp-connection).
Check that `send_message` is available to the agent if it will use MCP for the
smoke test.

```bash
curl -fsS "http://127.0.0.1:${CAO_API_PORT:?set the dedicated CAO port first}/health" |
  python3 -c 'import json, sys; d=json.load(sys.stdin); print(d["status"], d["terminal_backend"]); print(d["components"]["herdr"], d["components"]["herdr-core"])'
```

For the TUI, also run this on the server host under the same account and Herdr
configuration as the server. For the app, use the second block.

```bash
herdr --session "$HERDR_SESSION" workspace list
```

```bash
HC_SESSION="$APP_SESSION" hc ls --json
```

**What you should see** is `server answers`, the server's new start time,
and `ok herdr` with `ok` in the first component position, or `ok herdr-app`
with `ok` in the second position (`components["herdr-core"]`). The component
check reports executable availability. For a fresh backend, the named CLI
call must return an empty TUI `result.workspaces` array or core `terminals`
array. A pre-provisioned TUI service may show its owner-confirmed workspaces.

For a named TUI session, CAO looks for `herdr/sessions/<name>/herdr.sock`
under `XDG_CONFIG_HOME` (or `~/.config`). A different configuration directory
or account can point the server and CLI at different sockets for the same name.

- `unavailable` for the chosen component means the server's `PATH` is missing
  the binary. Check step 3 and the service's startup.
- `herdr isn't running for session '<name>', and terminal.herdr_auto_start is false. Start the herdr server that owns this session (for example, its systemd service), then retry.`
  Start the service that owns the agreed session.
- `terminal.herdr_app_session is 'default', the herdr-core session the Herdr app opens for your own terminals. CAO starts that session's core, writes its app layout, and kills terminals in it, so it needs a session of its own. Set another name, such as 'cao'.`
  Choose a dedicated core session in step 4.

## 6. Connect the desktop app

> **User step.** For the desktop backend, run the matching command on the
> machine where the Herdr app runs. Use your agreed core session name in
> place of the placeholder. Use `hc machine ls` before and after the add to
> confirm the name was free and record the new entry for Undo.
> Before adding it, use the same SSH host alias, account and remote command
> context that the desktop uses. Check the resolved path and version against
> the copy verified in step 3.
>
> ```bash
> ssh '<ssh-host>' 'command -v hc && hc --version'
> ```
>
> For the local `sh -c` connection below, use
> `sh -c 'command -v hc && hc --version'` from the app's startup environment.
> Continue only when both the path and pinned version match.
>
> ```bash
> hc machine add '<ssh-host>' --session '<agreed core session name>'
> ```
>
> ```bash
> hc machine add --via "sh -c" --name cao-local --session '<agreed core session name>'
> ```
>
> When the app and CAO are on the same machine, use the second command.
> Use an unused machine name for either command.
> If the command offers to install or copy a core, stop and decline. The
> `--install` option would allow that copy without asking. Correct the remote
> PATH or the verified release, then repeat the version check. Open the app
> and select the added machine once the add succeeds.

**What you should see** is the added machine in `hc machine ls` and in the app.
If you chose the TUI or are running the core headlessly, skip the app connection
and use the successful named CLI check from step 5.

## 7. Launch and check inbox delivery

For Antigravity or Grok on the TUI path, probe the installed TUI first.

```bash
herdr agent start --help
```

Look for `agy` or `grok` in the allowed `--kind` values for your provider.
This describes the installed TUI build. Before relying on either provider with
the chosen backend, launch that actual provider and get one queued reply
through the smoke below. The working-to-idle or done event must come from
the provider itself. On the app path, watch the named core with
`HC_SESSION="$APP_SESSION" hc events` and match the status event to the
conductor's address. Use tmux if the probe or smoke fails.

Use a fresh CAO smoke session name beginning with `cao-`. CAO adds that prefix
if it is absent. Use your prepared provider and profile. Review the provider
and profile with the user before passing `--auto-approve`. For a provider
with a launch confirmation gate, follow the
[launch preview](install.md#9-launch-with-an-explicit---provider). Run from the
agreed working directory.

```bash
SMOKE_SESSION='cao-<unused name>'
PROFILE='<prepared agent profile>'
PROVIDER='<prepared provider>'
cao launch --agents "$PROFILE" --provider "$PROVIDER" --headless --auto-approve --session-name "$SMOKE_SESSION"
cao session list
```

For the TUI, find the CAO session name as a workspace `label` in
`herdr --session "$HERDR_SESSION" workspace list`. For the app backend, take
`conductor.id` from `cao session status "$SMOKE_SESSION" --json` and find the
terminal named `cao-<conductor ID>` in `HC_SESSION="$APP_SESSION" hc ls --json`.
If the app is connected, confirm that the space named after the CAO session
contains the conductor's tab.

Before starting the turn, take the conductor ID from
`cao session status "$SMOKE_SESSION" --json` and the current log path from
`Server logs: <path>` in the dedicated server's startup output. Capture the
log position and create a unique marker for this reply.

```bash
CONDUCTOR_ID='<id from the smoke session>'
SERVER_LOG='<current CAO server log path>'
LOG_INODE="$(ls -i "$SERVER_LOG" | awk '{print $1}')"
LOG_OFFSET="$(wc -c < "$SERVER_LOG")"
REPLY_MARKER="herdr-guide-smoke-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
```

Open the conductor with `herdr --session "$HERDR_SESSION"`. For the app,
select its tab or use
`HC_SESSION="$APP_SESSION" hc attach '<terminal address from hc ls>'`.
Give the conductor a turn that assigns a worker and stays busy while the
worker sends one inbox reply carrying the exact marker. For a shell-driven
smoke, assign the worker from the conductor pane. Run the send command once
from that worker pane, with the same marker in its shell. The worker's caller
is inferred.

```bash
cao agent assign '<prepared worker profile>' "Send one inbox reply containing $REPLY_MARKER while the conductor is working." --json
cao agent send-message "$REPLY_MARKER" --json
```

Confirm the send returned `"delivery": "queued"` while the conductor is
still working, then let the turn finish. Look for the marker in the
incoming inbox message in the conductor pane. For the TUI, inspect only the
new part of the log. If the log was replaced or truncated, capture a fresh
window and use a new marker.

```bash
if [ "$(ls -i "$SERVER_LOG" | awk '{print $1}')" = "$LOG_INODE" ] &&
   [ "$(wc -c < "$SERVER_LOG")" -ge "$LOG_OFFSET" ]; then
  tail -c "+$((LOG_OFFSET + 1))" "$SERVER_LOG" |
    grep -F -e "Delivery trigger (herdr-event) for terminal $CONDUCTOR_ID" \
      -e "Delivered 1 message(s) to terminal $CONDUCTOR_ID (trigger: herdr-event)" \
      -e "Delivered 1 message(s) to terminal $CONDUCTOR_ID (trigger: herdr-settle)"
else
  printf '%s\n' 'Log changed. Capture a fresh window and use a new marker.'
fi
```

**What you should see** is `Session created: <name>`, the matching CAO and
Herdr workspace or terminal, `"delivery": "queued"`, and the exact new marker
in the conductor pane. For the TUI, the fresh log must also show one of these
sequences for that conductor.

- `Delivered 1 message(s) to terminal <id> (trigger: herdr-event)`.
- `Delivery trigger (herdr-event) for terminal <id>`, then
  `Delivered 1 message(s) to terminal <id> (trigger: herdr-settle)`. The DEBUG
  line identifies a native idle/done event for that terminal's registered
  pane. The settle retry follows the readiness wait, which can take about
  10 seconds. A subscribe-time sweep can also arm a settle retry, so require
  the event line before the settle delivery.

An immediate delivery does not exercise the queue. For the app, allow about
10 seconds after the turn ends for the conductor's output to settle.

## 8. Undo or switch to tmux

With the user's OK, shut down only the sessions created in step 7 while CAO
still uses the selected backend.

```bash
cao shutdown --session "$SMOKE_SESSION"
cao session list
```

Before stopping either backend, verify the smoke workspace is absent from
`herdr --session "$HERDR_SESSION" workspace list` or the conductor and worker
are absent from `HC_SESSION="$APP_SESSION" hc ls --json`, as applicable.

> **User step.** If step 6 added a machine, run
> `hc machine rm '<machine name recorded in step 6>'` on the app host and
> confirm it disappears from `hc machine ls`. Remove the entry before stopping
> the core so the app cannot reconnect and start it again. Once the restored
> server no longer needs the verified binary from step 3, remove that copy
> and the PATH entry added for it.

Show the user the exact Undo commands recorded in step 2 and stop the
dedicated CAO server as agreed. Before stopping Herdr, match the socket,
listening PID and process start time to the record from step 5. Stop only
the backend this guide started. A pre-provisioned service stays under its
owner's control. Verify the stopped backend's socket has no listener.

```bash
herdr --session "$HERDR_SESSION" server stop
```

```bash
HC_SESSION="$APP_SESSION" hc server stop
```

For a full undo, follow the missing-settings restore block in
[Back up settings.json](snippets.md#back-up-settingsjson). Keep the dedicated
server stopped. If its startup configuration or PATH changed, restore the
recorded configuration through its owner. The settings restore covers the
file only. It cannot revive a closed pane or
restore reconciled terminal rows, and the dedicated CAO home's logs and
runtime records remain. If you want to move to tmux instead, set
`terminal.backend` to `tmux` and align any startup
`--terminal` or `CAO_TERMINAL_BACKEND` override before restarting.

```bash
cao config set terminal.backend tmux
cao config get terminal.backend
```

If you choose tmux, use the recorded tmux start command and repeat the listener
and health checks. Repeat the smoke launch from step 7 with a fresh CAO session name and confirm it in
`tmux list-sessions`. Shut down that test session with the same scoped command.

**What you should see** is the smoke session absent from `cao session list`,
the smoke workspace or terminals absent in the backend, and the dedicated
server and any owned backend stopped for full Undo. For the tmux switch,
expect `ok tmux` in health and the test session in both CAO and tmux before
cleanup.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| The workspace is visible in Herdr but missing in CAO | The TUI and CAO are on different named Herdr sessions | Match `--session` and `terminal.herdr_session` or `CAO_HERDR_SESSION` in step 4, then restart |
| `No active sessions` after a restart | The configured TUI session has no live workspaces | Check the agreed session's workspace list before relaunching |
| `Startup DB cleanup: removed <N> ghost terminal(s)` in the log | A workspace survived but one or more of its recorded tabs disappeared | Check the workspace's remaining tabs and relaunch only the missing agents |
| Remote TUI calls fail after an update | Client and host have different Herdr versions | Compare `herdr --version` on both sides and reinstall both from the same verified release |
| App reply waits after the conductor finishes | The completion wait is still running | Allow about 10 seconds for the output to settle. Check the conductor and the log if the reply is still queued |
| A short keys-only response with shifted punctuation fails | herdr-core returned `invalid_params` | Use supported key names for keys-only input. If Enter is intended, send the text with Enter |
| The core comes back after it was stopped | The app can still reconnect to its machine entry | Remove the entry first as in step 8 |

## FAQ

**Can I keep the TUI and the app on the same host?** Yes. They use different
binaries and session settings. Choose the backend for each CAO server.

**What leaves this machine?** The user fetches the pinned release from its
publisher. A remote app connection talks to the chosen SSH host. Smoke-test
prompts go to the configured provider.

## Report to the user

Give the pinned version and digest check, the backend and exact session name,
the health result, the smoke session and inbox log result, any remaining app
check, and the settings backup path for undo.
