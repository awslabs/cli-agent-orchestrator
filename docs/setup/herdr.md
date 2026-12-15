---
feature: herdr
title: Set up a Herdr terminal backend
applies_to: cao config path, get and set, cao-server --terminal, GET /health, cao launch, session list, agent assign and send-message
user_steps: [3, 6, 8]
consent_before: [3, 4, 5, 6, 7, 8]
touches: [settings.json, server startup, Herdr binary, Herdr session, optional desktop machine entry, smoke-test terminals]
undo: true
---

# Set up a Herdr terminal backend

Ask your agent to “set up Herdr for my CAO sessions.” Choose the
[herdr TUI](../herdr.md) or the [Herdr desktop app](../herdr-app.md). The TUI
uses the `herdr` binary. The desktop backend uses herdr-core, whose CLI is `hc`.
A single CAO server uses one backend at a time.

**Why a runbook.** Most setup failures are quiet.

- A workspace can be visible in the TUI while CAO is looking at a different
  `--session`. A restart can also remove old database rows when their panes are gone.
- Running `herdr update` or upgrading the package on only one side of a remote TUI
  connection can break every CAO call. Pin the same TUI version on the client and host.
- An open app can restart a stopped core while it still has a machine entry for it.
  App inbox delivery may wait about 10 seconds after a turn ends. Keys-only sends with
  shifted punctuation such as `?`, `!`, `_` or `:` are rejected before anything is typed.
- Antigravity (`antigravity_cli`) and Grok (`grok_cli`) need a provider-specific
  launch and inbox check before you rely on them with Herdr. Use tmux for either
  provider if that check fails.

## Before you start

- Both Herdr backends are experimental and opt-in. Get the user's OK before changing
  their backend.
- Use a running CAO server on Linux or macOS, a configured provider and a profile for
  that provider. See [provider setup](providers.md). You need `python3`, `curl`, `lsof`
  and either `shasum` or `sha256sum` for the checks, `tar` for a core archive and
  tmux to switch back to it.
- Agree on the server host, its settings path, a dedicated Herdr session name, and
  the working directory and profile for the smoke test. Leave the user's personal
  Herdr sessions alone. Use a fresh name if you cannot establish who owns an existing
  session. Plan the restart with the user if other CAO sessions are active.
- For the desktop path, herdr-core 0.1.21 or later is required. The desktop app
  is needed to see the terminals in its UI. The core can run on its own.

### Rules for the agent

1. Stop at the first failed check and report the exact output. **Check before use**
   marks a vendor step that needs confirmation against the release for this platform.
2. Ask for the user's OK before installing binaries, changing server settings
   or startup, restarting, adding a desktop machine, launching the smoke session,
   or undoing the setup (steps 3 through 8). Take provider costs into account.
3. Hand the user parts of steps 3, 6 and 8 to the user and wait for confirmation.
   Logins or SSH trust prompts are theirs to complete.
4. Report environment variable names only. Keep keys, auth headers and provider
   credentials out of commands and reports. Never dump the environment.
5. Use the exact host, settings path and session names agreed with the user. Ask
   one question at a time.

> **User step.** Give this step to the user and wait for them to confirm the check.

## The steps at a glance

1. Back up the server settings.
2. Probe this CAO build and find its server.
3. Verify and install the pinned binary.
4. Select the backend and session.
5. Restart and check health.
6. Connect the desktop app, if chosen.
7. Launch and check inbox delivery.
8. Undo or switch to tmux.

## 1. Back up

On the server host, use the same CAO settings directory as the running server.
Follow [Back up settings.json](snippets.md#back-up-settingsjson) and record the
original backend and the options used to start the service.

```bash
cao config path
cao config get terminal.backend
```

**What you should see** is the agreed settings path, either
`settings.json at <path>: backup: <backup path>` or
`no settings.json at <path>: nothing to back up`, and one JSON string
(`"tmux"`, `"herdr"` or `"herdr-app"`). Stop if the path differs.

## 2. Probe the build and confirm the server

Follow [Find the server's Python](snippets.md#find-the-servers-python).
Save the server's command line and confirm how it was started. Probe the CLI you
will use.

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

**What you should see** is the same CLI path twice in the interpreter check.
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
startup resolves `herdr` or `hc` to that directory. For a remote TUI compare
`herdr --version` from the client and host. Stop on a digest, path or version mismatch.

## 4. Select the backend and session

Use only the block for the backend you chose. The two session settings default
to `cao`. Use the dedicated name agreed in preflight. Keep that name for all
later commands.

For the TUI, use the same name in `herdr --session` and in CAO. CAO starts the
named Herdr server if its socket is absent. If a service manager owns it, ensure
that service starts the same session and set `terminal.herdr_auto_start` to
`false` to keep it as the only owner.

```bash
HERDR_SESSION='<agreed TUI session name>'
cao config set terminal.backend herdr
cao config set terminal.herdr_session "$HERDR_SESSION"
cao config get terminal.backend
cao config get terminal.herdr_session
```

For the desktop app, use a dedicated core session. The name `default` belongs
to the user's app. CAO starts its own named core if needed.

```bash
APP_SESSION='<agreed core session name>'
cao config set terminal.backend herdr-app
cao config set terminal.herdr_app_session "$APP_SESSION"
cao config get terminal.backend
cao config get terminal.herdr_app_session
```

A startup `--terminal` option overrides `CAO_TERMINAL_BACKEND`, which
overrides `terminal.backend`. Likewise `CAO_HERDR_SESSION` and
`CAO_HERDR_APP_SESSION` override their settings. Align any override in the
actual server startup with the choice above. [Terminal settings](../configuration.md#terminal-backend-terminal)

**What you should see** is the chosen backend as a JSON string and the exact
dedicated name as a JSON string. Step 5 checks what the running server sees.

## 5. Restart and check health

Follow [Restart the server and wait for /health](snippets.md#restart-the-server-and-wait-for-health)
and [Reconnect your MCP connection](snippets.md#reconnect-your-mcp-connection).
Check that `send_message` is available to the agent if it will use MCP for the
smoke test.

```bash
curl -fsS "http://127.0.0.1:${CAO_API_PORT:-9889}/health" |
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
check reports executable availability. The named CLI call must also succeed and
return the TUI's `result.workspaces` array or the core's `terminals` array.
An empty array is valid before the smoke launch.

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
> place of the placeholder. Record the machine name shown by `hc machine ls`.
> When connecting over SSH, use a host that already has the verified core.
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
> Choose a different unused machine name if `cao-local` is already present.
> Open the app and select the added machine.

**What you should see** is the added machine in `hc machine ls` and in the app.
If you chose the TUI or are running the core headlessly, skip the app connection
and use the successful named CLI check from step 5.

## 7. Launch and check inbox delivery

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

Open the smoke conductor in the TUI with `herdr --session "$HERDR_SESSION"`.
For the app path, select the conductor in the app or use
`HC_SESSION="$APP_SESSION" hc attach '<terminal address from hc ls>'`. In the
conductor's pane, give it a turn that assigns a worker and keeps the conductor
busy long enough for the worker to send one reply containing `herdr-guide-smoke`.
For a shell-driven agent, run these commands from the conductor and then from
the assigned worker. The worker's caller is inferred.

```bash
cao agent assign '<prepared worker profile>' 'While the conductor is working, reply once with herdr-guide-smoke.' --json
cao agent send-message 'herdr-guide-smoke' --json
```

Watch the conductor output and the log path in the server's startup output
(`Server logs: <path>`). For the TUI, search the current log for the
conductor ID from `cao session status "$SMOKE_SESSION" --json`.

```bash
CONDUCTOR_ID='<id from the smoke session>'
SERVER_LOG='<current CAO server log path>'
grep -F "to terminal $CONDUCTOR_ID (trigger: herdr-event)" "$SERVER_LOG"
```

**What you should see** is `Session created: <name>`, the matching CAO and
Herdr workspace or terminal, and the smoke message in the conductor's pane. For the TUI, the
server log must include `Delivered 1 message(s) to terminal <id> (trigger: herdr-event)`
for the queued reply. If it was delivered immediately, it did not exercise the
event path. If the log shows `herdr-settle`, readiness deferred the send.
Repeat with a fresh smoke message while the conductor is busy and look for
`herdr-event` after it becomes ready. For the app, allow about 10 seconds for
the conductor's output to settle after its turn.

## 8. Undo or switch to tmux

With the user's OK, shut down only the sessions created in step 7 while CAO
still uses the selected backend.

```bash
cao shutdown --session "$SMOKE_SESSION"
cao session list
```

> **User step.** If step 6 added a machine, run
> `hc machine rm '<machine name recorded in step 6>'` on the app host and
> confirm it disappears from `hc machine ls`. Remove the entry before stopping
> the core so the app cannot reconnect and start it again. Once the restored
> server no longer needs the verified binary from step 3, remove that copy
> and the PATH entry added for it.

Stop CAO the same way as in step 5. Stop only a dedicated Herdr backend started
for this setup. Use the service manager if it owns the process.

```bash
herdr --session "$HERDR_SESSION" server stop
```

```bash
HC_SESSION="$APP_SESSION" hc server stop
```

For a full undo, follow [Restore settings.json](snippets.md#back-up-settingsjson)
and restore the server startup options from step 1. If you want to move to
tmux instead, set `terminal.backend` to `tmux` and align any startup
`--terminal` or `CAO_TERMINAL_BACKEND` override before restarting.

```bash
cao config set terminal.backend tmux
cao config get terminal.backend
```

Repeat the restart and health checks from step 5. If you choose tmux, repeat
the smoke launch from step 7 with a fresh CAO session name and confirm it in
`tmux list-sessions`. Shut down that test session with the same scoped command.

**What you should see** is the smoke session absent from `cao session list`,
the previous backend or `ok tmux` in health, and, for the tmux switch, the
test session in both CAO and tmux before cleanup. Other Herdr sessions keep
running.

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
