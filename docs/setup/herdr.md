---
feature: herdr
title: Set up a Herdr terminal backend
applies_to: cao config path, get and set, cao-server --terminal, GET /health, cao launch, session list, agent send-message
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
- Use an installed CAO build on Linux or macOS and a configured provider. Pick a
  conductor and worker profile. Both must resolve in the dedicated CAO home.
  See [provider setup](providers.md). You need `python3`, `curl`, `lsof`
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

On the server host, choose a new CAO home using the physical absolute path
of its parent (`pwd -P`).
The first config probe can create this directory, so get the user's OK before
running it. Use the agreed home and port in every CAO command in the guide,
including its server startup. Confirm the path before running
[Back up settings.json](snippets.md#back-up-settingsjson).

```bash
export CAO_HOME_DIR='<absolute path to new dedicated CAO home>'
export CAO_API_HOST=127.0.0.1
export CAO_API_PORT='<unused loopback port>'
check_new_cao_home() {
  local canonical settings
  if [ -e "$CAO_HOME_DIR" ] || [ -L "$CAO_HOME_DIR" ]; then
    printf '%s\n' 'Stop: the dedicated CAO home path already exists.'
    return 1
  fi
  if ! canonical="$(python3 -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve())' "$CAO_HOME_DIR")" ||
     [ "$canonical" != "$CAO_HOME_DIR" ]; then
    printf '%s\n' 'Stop: use the physical absolute path for the dedicated CAO home.'
    return 1
  fi
  if ! settings="$(cao config path)" || [ "$settings" != "$CAO_HOME_DIR/settings.json" ]; then
    printf '%s\n' 'Stop: the settings path did not match the dedicated CAO home.'
    return 1
  fi
  printf 'Settings path verified: %s/settings.json\n' "$CAO_HOME_DIR"
  if lsof -nP -iTCP:"$CAO_API_PORT" -sTCP:LISTEN -t; then
    printf '%s\n' 'Stop: the dedicated port already has a listener.'
    return 1
  fi
  cao config get terminal.backend
}
check_new_cao_home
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
to verify the running server and CLI match. Use normal discovery for this
shared CAO installation because the disposable variant requires an agreed
non-default port, the recorded listener PID, and a Python environment under
a guide-private directory. Expect the two CLI paths to match. Probe the CLI
you will use now.

```bash
cao-server --help
cao config path --help
cao config get --help
cao config set --help
cao launch --help
cao session list --help
cao session status --help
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
all later commands. Reject `default` and unprefixed names on both backends,
including a pre-provisioned TUI service. Run the checks on the server host
in the target account and the startup plan's configuration and runtime
directories.

```bash
check_herdr_name() {
  case "$1" in
    *[!a-z0-9-]*) printf '%s\n' 'Use lowercase letters, digits and hyphens.'; return 1 ;;
    cao-?*) ;;
    *) printf '%s\n' 'Choose a fresh name beginning with cao- (default is reserved).'; return 1 ;;
  esac
}

check_free_herdr_socket() {
  if [ -e "$1" ] || [ -L "$1" ]; then
    printf 'Stop: the path already exists: %s\n' "$1"
    return 1
  fi
  printf 'No existing socket at %s\n' "$1"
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
check_herdr_name "$HERDR_SESSION"
```

```bash
APP_SESSION='<agreed core session name>'
CORE_SOCKET_PATH='<confirmed absolute core socket path for that name>'
check_herdr_name "$APP_SESSION" && check_free_herdr_socket "$CORE_SOCKET_PATH"
```

For a fresh TUI, run `check_free_herdr_socket "$TUI_SOCKET_PATH"`.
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

Use the same TUI name in CAO and Herdr. Set auto-start to false for either
TUI path so the approved process owns the launch.

```bash
check_herdr_name "$HERDR_SESSION" &&
  cao config set terminal.backend herdr &&
  cao config set terminal.herdr_session "$HERDR_SESSION" &&
  cao config set terminal.herdr_auto_start false &&
  cao config get terminal.backend &&
  cao config get terminal.herdr_session &&
  cao config get terminal.herdr_auto_start
```

For the desktop app, use a dedicated core session. The name `default` belongs
to the user's app. CAO starts its own named core if needed.

```bash
check_herdr_name "$APP_SESSION" &&
  cao config set terminal.backend herdr-app &&
  cao config set terminal.herdr_app_session "$APP_SESSION" &&
  cao config get terminal.backend &&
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
existing server.

```bash
DB_PATH="$CAO_HOME_DIR/db/cli-agent-orchestrator.db"
test ! -e "$DB_PATH" && test ! -L "$DB_PATH"
```

Continue only if this exits 0. Choose a new dedicated home if a database
already exists.

Show the user the exact commands from step 2 before asking for consent.
Include any service edit, the exact stop command or the fact that this is a
first start, and the start commands with the backend, binary/PATH change and
temporary debug logging. **After consent**, recheck the name and its socket
immediately before the approved launch. For the fresh TUI path, run the
following in the owner shell with the verified binary on PATH.

```bash
check_herdr_name "$HERDR_SESSION" && check_free_herdr_socket "$TUI_SOCKET_PATH" && {
  herdr --session "$HERDR_SESSION" server &
  TUI_PID=$!
}
```

Proceed only if the socket appeared after this launch and the listener at
that exact path is the captured child PID. Record the child's start time
with `ps -o lstart= -p "$TUI_PID"` and verify the Unix listener with
`ss -xlpn` on Linux or `lsof -nP -a -U -p "$TUI_PID"` on macOS. Stop setup
if another process won the name.
For a pre-provisioned TUI service, recheck the valid name, verified owner and
effective auto-start setting before starting CAO.

For the app path, repeat
`check_herdr_name "$APP_SESSION" && check_free_herdr_socket "$CORE_SOCKET_PATH"`
after consent, immediately before starting CAO. Stop if the name is taken.
Leave the core outside the guide's stop plan unless the launch supplies a
verifiable process identity. A PID discovered at the socket after CAO starts
cannot establish who launched that process.

Start CAO with the approved plan and confirm the dedicated port is still set
before using the verification block
in [Restart the server and wait for /health](snippets.md#restart-the-server-and-wait-for-health).
Record the new CAO listener PID and start time for Undo.

Use the dedicated CLI shell from step 1 for these checks. Before any
request, match its home and port to the recorded plan. Keep the setup
agent's existing MCP connection on its original server.

```bash
curl -fsS "http://127.0.0.1:${CAO_API_PORT:?set the dedicated CAO port first}/health" |
  python3 -c 'import json, sys; d=json.load(sys.stdin); print(d["status"], d["terminal_backend"]); print(d["components"]["herdr"], d["components"]["herdr-core"])'
```

```bash
: "${CAO_HOME_DIR:?set the dedicated CAO home first}" "${CAO_API_PORT:?set the dedicated CAO port first}" &&
  cao config path &&
  cao session list --json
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
check reports executable availability. The CLI prints the settings path from
step 1 and lists the dedicated server's sessions. For a fresh backend, the named CLI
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

### Launch on the dedicated server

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
agreed working directory. Before launching, confirm that the dedicated server
can resolve both profiles. These requests print status codes only.

```bash
SMOKE_SESSION='cao-<unused name>'
PROFILE='<prepared agent profile>'
WORKER_PROFILE='<prepared worker profile>'
PROVIDER='<prepared provider>'
API="http://127.0.0.1:${CAO_API_PORT:?set the dedicated CAO port first}"
curl -fsS -o /dev/null -w '%{http_code}\n' "$API/agents/profiles/$PROFILE" &&
  curl -fsS -o /dev/null -w '%{http_code}\n' "$API/agents/profiles/$WORKER_PROFILE"
```

Expect `200` twice. For a missing profile, use a built-in profile like
`developer` if it suits the provider, or prepare the chosen profile in the
dedicated home with the user's existing setup consent. Then check again.
The HTTP examples assume a local server without auth. For a server with auth,
use its authorized API client for the same requests and keep credentials
out of the guide's commands and report.

```bash
cao launch --agents "$PROFILE" --provider "$PROVIDER" --headless --auto-approve --session-name "$SMOKE_SESSION"
cao session list
```

For the TUI, find the CAO session name as a workspace `label` in
`herdr --session "$HERDR_SESSION" workspace list`. For the app backend, take
`conductor.id` from `cao session status "$SMOKE_SESSION" --json` and find the
terminal named `cao-<conductor ID>` in `HC_SESSION="$APP_SESSION" hc ls --json`.
If the app is connected, confirm that the space named after the CAO session
contains the conductor's tab.

### Verify both terminal identities

From the dedicated CLI, use `cao session status "$SMOKE_SESSION" --json`
to obtain `conductor.id`. Open that conductor with
`herdr --session "$HERDR_SESSION"` or select its app tab. A headless core
also supports `HC_SESSION="$APP_SESSION" hc attach '<terminal address from hc ls>'`.

Run the following in the conductor pane before creating the worker. Fill in
the smoke session and dedicated port from the recorded plan and use the
verified conductor ID for `EXPECTED_ID`. Read the inherited identity. Avoid
exporting a replacement identity into an existing agent.

```bash
verify_smoke_identity() {
  if [ "${CAO_API_HOST:-127.0.0.1}" != 127.0.0.1 ] ||
     [ "${CAO_API_PORT:-}" != "$SMOKE_PORT" ] ||
     [ -z "$EXPECTED_ID" ] || [ "${CAO_TERMINAL_ID:-}" != "$EXPECTED_ID" ]; then
    printf '%s\n' 'Stop: this pane does not match the recorded port and terminal.'
    return 1
  fi
  curl -fsS "http://127.0.0.1:$SMOKE_PORT/sessions/$SMOKE_SESSION/terminals" |
    python3 -c 'import json, sys; rows = json.load(sys.stdin); sys.exit(0 if any(row["id"] == sys.argv[1] for row in rows) else "Stop: terminal is absent from the dedicated session.")' "$EXPECTED_ID"
}
verify_smoke_identity
```

Expect exit 0. From the verified conductor, create its worker without an
initial message. Use the checked profile, provider and session from this step.
Record the returned worker ID.

```bash
verify_smoke_identity &&
  curl -fsS --get --request POST \
    --data-urlencode "agent_profile=$WORKER_PROFILE" \
    --data-urlencode "provider=$PROVIDER" \
    --data-urlencode "caller_id=$EXPECTED_ID" \
    "http://127.0.0.1:$SMOKE_PORT/sessions/$SMOKE_SESSION/terminals" |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])'
```

Open that worker's pane and repeat the identity check with its recorded ID
as `EXPECTED_ID`. Stop on either mismatch. If using MCP, verify
`send_message` is available in those fresh, verified terminals before sending.

### Queue and verify one reply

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

Keep the conductor working until the worker queues one inbox reply carrying
the exact marker. From the verified worker, use its MCP `send_message` once,
or run the equivalent below with the same marker in its shell. The recipient
is the recorded caller.

```bash
verify_smoke_identity && cao agent send-message "$REPLY_MARKER" --json
```

Confirm the send returned `"delivery": "queued"`. On the TUI path, capture
the second boundary now, while the conductor is still working. The
dedicated CLI must print `processing` after the offset was taken.

```bash
QUEUE_OFFSET="$(wc -c < "$SERVER_LOG")"
cao session status "$SMOKE_SESSION" --json |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["conductor"]["status"])'
```

Then let the turn finish and confirm the exact marker arrived as an inbox
message in the conductor pane. For the TUI, check the ordered evidence in
the post-queue log window.

```bash
python3 - "$SERVER_LOG" "$LOG_INODE" "$LOG_OFFSET" "$QUEUE_OFFSET" "$CONDUCTOR_ID" <<'PY'
import os
import sys

path, inode, baseline, queued, terminal = sys.argv[1:]
baseline, queued = int(baseline), int(queued)
trigger = f"Delivery trigger (herdr-event) for terminal {terminal}"
delivery = f"Delivered 1 message(s) to terminal {terminal} (trigger: "
event = wait = None
with open(path, "rb") as log:
    info = os.fstat(log.fileno())
    if info.st_ino != int(inode) or not 0 <= baseline <= queued <= info.st_size:
        sys.exit("Log changed. Capture a fresh window and use a new marker.")
    log.seek(baseline)
    while raw := log.readline():
        start = log.tell() - len(raw)
        line = raw.decode(errors="replace").rstrip()
        if f"Delivery trigger (settled-sweep) for terminal {terminal}" in line:
            sys.exit("A subscription sweep intervened before delivery.")
        if start < queued:
            continue
        if trigger in line:
            event, wait = line, None
        elif event and any(
            f"terminal={terminal} -> PROCESSING (native {state}, flush wait" in line
            for state in ("idle", "done")
        ):
            wait = line
        elif delivery in line:
            if event and delivery + "herdr-event)" in line:
                print(event, line, sep="\n")
                break
            if wait and delivery + "herdr-settle)" in line:
                print(event, wait, line, sep="\n")
                break
            sys.exit("Missing ordered native-event evidence for this delivery.")
    else:
        sys.exit("No qualifying delivery in the post-queue window.")
PY
```

**What you should see** is `Session created: <name>`, the matching CAO and
Herdr workspace or terminal, `"delivery": "queued"`, and the exact new marker
in the conductor pane. For the TUI, the fresh log must also show one of these
sequences for that conductor.

- A native `Delivery trigger (herdr-event)` followed by delivery with
  `trigger: herdr-event`.
- That same native trigger, then a native idle/done readiness wait, then
  delivery with `trigger: herdr-settle`. The wait takes about 10 seconds.

If a subscription sweep intervenes or the log window is invalid, repeat once
with a fresh marker and both offsets. Stop and report if the second attempt
also fails. An immediate delivery does not exercise the queue. For the app,
allow about 10 seconds after the turn ends for the conductor's output to settle.

## 8. Undo or switch to tmux

Before stopping anything, show the user the exact stop actions from steps 2
and 5 and the scoped shutdown below. For full Undo, record that the dedicated
server stays stopped. For a tmux switch, include the recorded tmux start
command as a separate action. Get approval for the plan, then shut down only
the sessions created in step 7 while CAO still uses the selected backend.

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

Stop the dedicated CAO server as approved. For the TUI child, match the socket,
listening PID and process start time to the launch record. Then signal that
PID directly.

```bash
kill -TERM "$TUI_PID"
```

Verify that the stopped process no longer owns a listener. A pre-provisioned
service or a core without verified launch provenance stays outside this
stop plan. If a core has verified launch provenance, use its recorded stop
command after removing any desktop entry, and recheck the listener.

For full Undo, follow [Back up settings.json](snippets.md#back-up-settingsjson)
to restore the settings file's recorded absence. Leave the dedicated server
stopped and skip the start and API health checks. Verify locally that the
recorded settings file is absent and that
`lsof -nP -iTCP:"$CAO_API_PORT" -sTCP:LISTEN -t` finds no listener on the
recorded port. If its startup configuration or PATH changed, restore the
recorded configuration through its owner. The settings restore covers the
file only. It cannot revive a closed pane or restore reconciled terminal
rows. The dedicated CAO home's logs and runtime records remain. Herdr also
retains backend files outside that home, including the TUI's
`herdr-server.log` and the core's `core.log` and `terminals.json`. Their
locations depend on the build and startup environment. Look in the named
TUI session directory recorded with its socket and the named core's state
directory under the startup `XDG_STATE_HOME` (or the owner's default state
root). Use the verified session name to locate these files.

If you want to move to tmux instead, set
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
