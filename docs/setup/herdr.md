---
feature: herdr
title: Set up a Herdr terminal backend
applies_to: cao config path, get and set, cao-server --terminal, GET /health, cao launch, session list, agent send-message
user_steps: [3, 5, 6, 8]
consent_before: [1, 3, 4, 5, 6, 7, 8]
touches: [dedicated CAO home, settings.json, server startup, Herdr binary, Herdr session, Herdr backend state, dedicated agent profiles if prepared, optional desktop machine entry, smoke-test terminals]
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
3. Hand the user parts of steps 3, 5, 6 and 8 to the user and wait for confirmation.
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
check_free_cao_port() {
  local result status=0
  result="$(lsof -nP -iTCP:"$CAO_API_PORT" -sTCP:LISTEN -t 2>&1; status=$?; printf x; exit "$status")" || status=$?
  if [ "$status:$result" != 1:x ]; then
    printf 'Stop: port probe exited %s; expected exit 1 with no output.\n' "$status"
    printf '%s' "${result%x}" >&2
    return 1
  fi
}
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
  check_free_cao_port && cao config get terminal.backend
}
check_new_cao_home
```

**What you should see** is `Settings path verified: <path>/settings.json` and
`no settings.json at <path>: nothing to back up` from the snippet. Record the
backend and path. Continue only if the port probe exits 1 with empty output
and the backup confirms the settings file was absent.

## 2. Probe the build and record the server commands

Use `cao` and `cao-server` from the same CAO installation. Probe that
installation now. Step 5 checks the running server against the CLI.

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

- For a foreground launch, record the invocation and the terminal where its
  owner will press Ctrl-C. For a background launch, record the invocation
  and the planned `kill -TERM <recorded PID>` command.
- For a managed service, obtain the owner's exact unit or job name, user or
  system scope, and stop and start commands. List the startup edits for the
  owner to make in step 5.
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
  case "$1" in
    /*) ;;
    *) printf '%s\n' 'Stop: use the confirmed absolute socket path.'; return 1 ;;
  esac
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
Run named `hc` commands from outside an app terminal in a shell without
inherited `HC_SOCKET`, `HC_TERMINAL_SOCKET`, `HC_TERMINAL_ID` or `HC_SCOPE`.

```bash
HERDR_SESSION='<agreed TUI session name>'
TUI_SOCKET_PATH="${XDG_CONFIG_HOME-$HOME/.config}/herdr/sessions/$HERDR_SESSION/herdr.sock"
check_herdr_name "$HERDR_SESSION"
```

```bash
APP_SESSION='<agreed core session name>'
CORE_SOCKET_PATH='<confirmed absolute core socket path for that name>'
check_herdr_name "$APP_SESSION"
```

For a fresh backend, check the chosen path with `check_free_herdr_socket`
and check service definitions for the name, including inactive units or jobs.
Choose another name if either is taken. Existing dedicated services use the
owner handoff in step 5.

Set TUI auto-start to false so the agreed Herdr process owns the launch.

```bash
check_herdr_name "$HERDR_SESSION" &&
  cao config set terminal.backend herdr &&
  cao config set terminal.herdr_session "$HERDR_SESSION" &&
  cao config set terminal.herdr_auto_start false &&
  cao config get terminal.backend &&
  cao config get terminal.herdr_session &&
  cao config get terminal.herdr_auto_start
```

For the desktop app, use the agreed dedicated core session.

```bash
check_herdr_name "$APP_SESSION" &&
  cao config set terminal.backend herdr-app &&
  cao config set terminal.herdr_app_session "$APP_SESSION" &&
  cao config get terminal.backend &&
  cao config get terminal.herdr_app_session
```

A startup `--terminal` option overrides `CAO_TERMINAL_BACKEND`, which
overrides `terminal.backend`. Likewise `CAO_HERDR_SESSION` and
`CAO_HERDR_APP_SESSION` override their settings. [Terminal settings](../configuration.md#terminal-backend-terminal)

**What you should see** is the chosen backend and session name in JSON.
A fresh backend also prints `No existing socket at <path>`.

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

Show the user the exact start/stop plan from step 2, including
any edits, PATH, overrides and DEBUG logging. After consent, run
`check_free_cao_port` again immediately before starting CAO.

> **User step.** Make any approved managed-service edits in its launcher.
> Before starting CAO, confirm the actual launcher's effective CAO home,
> Herdr session and config or runtime directory against the dedicated shell's
> settings and recorded socket path. For the TUI, confirm effective auto-start
> is `false`. Report only match or mismatch. Stop if any check is inconclusive
> or differs. Supply the recorded PID for a managed CAO launch or existing
> dedicated backend. Keep an existing backend outside the stop plan.

For a fresh backend, launch the matching foreground command as a child in
the owner shell with the verified binary on PATH. Check the pinned core
build supports foreground `hc serve`. If it cannot provide a trackable
launch, stop and ask the owner.

```bash
check_herdr_name "$HERDR_SESSION" && check_free_herdr_socket "$TUI_SOCKET_PATH" && {
  herdr --session "$HERDR_SESSION" server &
  TUI_PID=$!
}
```

```bash
check_herdr_name "$APP_SESSION" && check_free_herdr_socket "$CORE_SOCKET_PATH" && {
  HC_SESSION="$APP_SESSION" hc serve &
  CORE_PID=$!
}
```

Before starting CAO, require the exact Unix socket listener to match the
captured child PID or the owner's recorded PID. Verify with `ss -xlpn` on
Linux or `lsof -nP -U` on macOS and record its start time using
`ps -o lstart= -p <pid>`. Stop if the listener is absent or unowned.

Start the dedicated CAO process with the agreed home, port and backend.
Set `CAO_SERVER_PID` from the approved launch, such as the background
child's `$!` or the PID recorded by the foreground or service owner. Set
`CAO_SERVER_START` from `LC_ALL=C ps -o lstart= -p "$CAO_SERVER_PID"`.
Capture these independently of port discovery. If the owner cannot supply
the process identity, stop and ask.

```bash
verify_cao_listener() {
  local current state listener status deadline=$((SECONDS + ${1:-0}))
  while [ -n "${CAO_SERVER_PID:-}" ] && [ -n "${CAO_SERVER_START:-}" ] &&
        current="$(LC_ALL=C ps -o lstart= -p "$CAO_SERVER_PID")" &&
        [ "$current" = "$CAO_SERVER_START" ] &&
        state="$(ps -o state= -p "$CAO_SERVER_PID")" && [[ "$state" != *Z* ]]; do
    status=0
    listener="$(lsof -nP -iTCP:"${CAO_API_PORT:?set the dedicated port}" -sTCP:LISTEN -t 2>&1; status=$?; printf x; exit "$status")" || status=$?
    [ "$status:$listener" = "0:$CAO_SERVER_PID"$'\n'x ] && return 0
    [ "$status:$listener" = 1:x ] && [ "$SECONDS" -lt "$deadline" ] || break
    sleep 1
  done
  printf '%s\n' 'Stop: the dedicated port does not match the approved CAO PID and start time.'
  return 1
}
verify_cao_listener 10
```

The startup call waits up to about 10 seconds on an empty port. Later calls
check once. After the match, use only the linked
[health-check block](snippets.md#restart-the-server-and-wait-for-health),
substitute the recorded `CAO_SERVER_PID` for the listener lookup in
[Python discovery](snippets.md#find-the-servers-python), and reuse the helper
and launch record for Step 7, including both panes, and Undo.
Keep raw process arguments operator-local and the setup agent's MCP
connection on its original server.

```bash
curl -fsS "http://127.0.0.1:$CAO_API_PORT/health" |
  python3 -c 'import json, sys; d=json.load(sys.stdin); print(d["status"], d["terminal_backend"]); print(d["components"]["herdr"], d["components"]["herdr-core"])'
```

```bash
: "${CAO_HOME_DIR:?set the dedicated CAO home first}" &&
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
array. An existing dedicated backend may show its owner-confirmed terminals.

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
agreed working directory. Verify the listener before checking profile status
codes and again before launch. If it fails, stop and ask for a new launch record.

```bash
SMOKE_SESSION='cao-<unused name>'
PROFILE='<prepared agent profile>'
WORKER_PROFILE='<prepared worker profile>'
PROVIDER='<prepared provider>'
API="http://127.0.0.1:${CAO_API_PORT:?set the dedicated CAO port first}"
verify_cao_listener &&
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
verify_cao_listener &&
  cao launch --agents "$PROFILE" --provider "$PROVIDER" --headless --auto-approve --session-name "$SMOKE_SESSION" &&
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
the smoke session and port from the plan. Set `EXPECTED_ID` to the verified
conductor or worker ID and check it against the pane's inherited identity.

```bash
verify_smoke_identity() {
  verify_cao_listener || return 1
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
Record the returned worker ID as `WORKER_ID` in the dedicated shell.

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

Keep this attempt free of other inbox traffic. In the dedicated shell, check
the empty inbox before sending and the exact marker on the first line afterward.
CAO can append sender metadata. The filter displays counts only.

```bash
check_smoke_inbox() (
  set -o pipefail
  curl -fsS "$API/terminals/$CONDUCTOR_ID/inbox/messages" |
    python3 -c 'import json, sys; expected, worker, marker = sys.argv[1:]; rows = json.load(sys.stdin); hits = sum(r["status"] == "pending" and r["sender_id"] == worker and r["message"].partition("\n")[0] == marker for r in rows); print(f"inbox={len(rows)} pending_marker={hits}"); sys.exit(len(rows) != hits or hits != int(expected))' "$1" "$WORKER_ID" "$REPLY_MARKER"
)
check_smoke_inbox 0
```

Keep the conductor working. From the verified worker, repeat the identity
check immediately before calling MCP `send_message` once, or run the CLI
equivalent. Send only the exact marker to the recorded caller.

```bash
verify_smoke_identity && cao agent send-message "$REPLY_MARKER" --json
```

Confirm `"delivery": "queued"`. In the dedicated shell, run
`check_smoke_inbox 1` while the conductor is still working. Continue only
if the inbox contains exactly one pending row matching the marker. For the
TUI, capture the second boundary and confirm `processing` before ending the turn.

```bash
QUEUE_OFFSET="$(wc -c < "$SERVER_LOG")"
cao session status "$SMOKE_SESSION" --json |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["conductor"]["status"])'
```

Then let the turn finish and confirm the exact marker arrived as an inbox
message in the conductor pane. For the TUI, check the ordered evidence in
the same post-queue window. The log can trail the pane marker, so allow
up to 10 seconds for the delivery line.

```bash
read_delivery() {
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
}
(
  size=$QUEUE_OFFSET
  for attempt in {0..10}; do
    if ! bytes=$(wc -c 2>/dev/null < "$SERVER_LOG") || [ "$bytes" -lt "$size" ]; then
      echo 'Log changed. Capture a fresh window and use a new marker.' >&2
      exit 1
    fi
    size=$bytes
    if proof=$(read_delivery 2>&1); then printf '%s\n' "$proof"; exit 0; fi
    if [[ "$proof" != 'No qualifying delivery in the post-queue window.' || $attempt -eq 10 ]]; then
      printf '%s\n' "$proof" >&2
      exit 1
    fi
    sleep 1
  done
)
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
in a fresh smoke session with a new marker and both offsets. Stop if the retry
also fails. An immediate delivery does not exercise the queue. For the app,
allow about 10 seconds after the turn ends for the conductor's output to settle.

## 8. Undo or switch to tmux

Before stopping anything, show the user the exact stop actions from steps 2
and 5 and the scoped shutdown below. For full Undo, record that the dedicated
server stays stopped. For a tmux switch, include the recorded tmux start
command as a separate action. After approval, run the scoped shutdown for
each smoke session created in step 7.

```bash
verify_cao_listener &&
  cao shutdown --session "$SMOKE_SESSION" &&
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

Before stopping the dedicated CAO server or an owned backend child, match
its listener, PID and start time to the launch record.

```bash
kill -TERM "$TUI_PID"
```

For an owned core, remove any desktop entry first, then use the recorded
stop command, such as `kill -TERM "$CORE_PID"` for the foreground child.
Verify each stopped process no longer owns its listener.

For full Undo, follow [Back up settings.json](snippets.md#back-up-settingsjson)
to restore the settings file's recorded absence. Leave the dedicated server
stopped and skip the start and API health checks. Verify locally that the
recorded settings file is absent and that `check_free_cao_port` passes. If its startup configuration or PATH changed, restore the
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

If you choose tmux, use the recorded start command and repeat the PID,
start-time and health checks for the new process. Repeat the step 7 launch
with a fresh name, confirm it in `tmux list-sessions` and shut it down with
the same scoped command.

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
