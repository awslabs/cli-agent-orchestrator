---
feature: herdr
title: Set up a Herdr terminal backend
applies_to: cao config path, get and set, cao-server --terminal, GET /health, cao launch, session list, status and send, the inbox messages route
user_steps: [3, 5, 6, 8]
consent_before: [1, 3, 4, 5, 6, 7, 8]
touches: [dedicated CAO home, settings.json, server startup, Herdr binary, Herdr session, Herdr backend state, dedicated agent profiles if prepared, optional desktop machine entry, optional saved TUI machine on the client, smoke-test terminals]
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
  on them with Herdr. Use tmux for either provider if that check fails. The
  [Antigravity page](../antigravity-cli.md#backend-support) says how that
  provider reads status on Herdr.

## Before you start

- Both Herdr backends are experimental and opt-in. Get the user's OK before changing
  their backend.
- Use an installed CAO build on Linux or macOS and a configured provider. Pick a
  conductor and worker profile. Both must resolve in the dedicated CAO home.
  See [provider setup](providers.md). You need `python3`, `curl`, `lsof`, `ps`, `awk`,
  `ss` from iproute2 on Linux and either `shasum` or `sha256sum` for the checks,
  `tar` for a core archive and tmux to switch back to it.
- Agree on the server host and account, a new dedicated CAO home, an unused
  loopback port, a fresh Herdr session name beginning with `cao-`, and the smoke
  test's working directory and profile. A new CAO home gives the first Herdr
  start an empty terminal registry, so startup reconciliation has no prior rows
  to delete. Leave any existing CAO server and personal Herdr sessions alone.
- For the desktop path, herdr-core 0.1.21 or later is required. The desktop app
  is needed to see the terminals in its UI. The core can run on its own.

### Rules for the agent

The operator is the person responsible for the server and its launch environment. The user is the person the agent works for. They may be the same person.

1. Stop at the first failed check and report the exact output. **Check before use**
   marks a vendor step that needs confirmation against the release for this platform.
2. Ask for the user's OK before creating the dedicated CAO home (step 1),
   installing binaries, changing server settings or startup, starting the
   server, adding a desktop or TUI machine, launching the smoke session or undoing
   setup (steps 3 through 8). Take provider costs into account.
3. Hand parts of steps 3, 5, 6 and 8 to the user and wait for confirmation.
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
  check_free_cao_port || return 1
  if ! settings="$(cao config path)" || [ "$settings" != "$CAO_HOME_DIR/settings.json" ]; then
    printf '%s\n' 'Stop: the settings path did not match the dedicated CAO home.'
    return 1
  fi
  printf 'Settings path verified: %s/settings.json\n' "$CAO_HOME_DIR"
  cao config get terminal.backend
}
check_new_cao_home
```

**What you should see** is `Settings path verified: <path>/settings.json` and
`no settings.json at <path>: absence marker: <marker path>` from the snippet.
Record the backend, settings path and marker path. Continue only if the port probe exits 1 with empty output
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
cao session send --help
cao shutdown --help
```

Write down the exact start and stop commands for the dedicated server,
including its host, account, CAO home, port, chosen backend, verified binary
directory on `PATH`, and any startup overrides. For the TUI inbox check, start
it with `CAO_LOG_LEVEL` set to `DEBUG` for this rehearsal.

- For a foreground launch, record the invocation and the terminal where its
  operator will press Ctrl-C. For a background launch, record the invocation
  and the planned `kill -TERM <recorded PID>` command.
- For a managed service, obtain the operator's exact unit or job name, user or
  system scope, and stop and start commands. List the startup edits for the
  operator to make in step 5.
- Ask now if a herdr client on another machine will attach to the TUI
  session. If it will, the client starts the TUI server over SSH in step 5.
  Record the client, its SSH host for the server, the label and the session
  name as the start, and `kill -TERM <PID from step 5>` on the server host as
  the stop.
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
Launch includes `--session-name`, `--provider`, `--headless` and `--auto-approve`. Session
list and status include `--json`, and session send includes `--async`. Shutdown includes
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
path with the operator. Stop if you cannot establish it.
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

For a fresh backend, check the socket path and service names, including inactive
units or jobs. Choose another name if either is taken. Run the socket check for
your backend:

```bash
check_free_herdr_socket "$TUI_SOCKET_PATH"
```

```bash
check_free_herdr_socket "$CORE_SOCKET_PATH"
```

Disable TUI auto-start.

```bash
check_herdr_name "$HERDR_SESSION" &&
  cao config set terminal.backend herdr &&
  cao config set terminal.herdr_session "$HERDR_SESSION" &&
  cao config set terminal.herdr_auto_start false &&
  cao config get terminal.backend &&
  cao config get terminal.herdr_session &&
  cao config get terminal.herdr_auto_start
```

```bash
check_herdr_name "$APP_SESSION" &&
  cao config set terminal.backend herdr-app &&
  cao config set terminal.herdr_app_session "$APP_SESSION" &&
  cao config get terminal.backend &&
  cao config get terminal.herdr_app_session
```

A startup `--terminal` option overrides `CAO_TERMINAL_BACKEND`, which
overrides `terminal.backend`. Likewise `CAO_HERDR_SESSION`, `CAO_HERDR_AUTO_START`
and `CAO_HERDR_APP_SESSION` override their settings. Check that the launcher does not set
`CAO_HERDR_AUTO_START`. [Terminal settings](../configuration.md#terminal-backend-terminal)

**What you should see** is the chosen backend and session name in JSON.
A fresh backend also prints `No existing socket at <path>`.

## 5. Start the dedicated server and check health

Have the operator confirm that nothing else on this account starts or restarts CAO or Herdr (other than the client start below), or creates, replaces or removes the smoke sessions, until Step 8 finishes.
Stop and ask if the operator cannot confirm, and stop whenever a check sees a different process or session.

A settings backup cannot restore reconciled rows. Require a fresh registry.

```bash
DB_PATH="$CAO_HOME_DIR/db/cli-agent-orchestrator.db"
test ! -e "$DB_PATH" && test ! -L "$DB_PATH"
```

Get consent for the exact start/stop plan from step 2, including edits, PATH,
overrides and DEBUG logging. Recheck `check_free_cao_port` just before CAO starts.

> **User step.** The operator makes approved service edits. Compare the actual launcher's
> effective home, Herdr session and config or runtime directory to the
> dedicated settings and socket path, including `false` for TUI auto-start.
> Report only match or mismatch. For managed CAO or an existing dedicated
> backend, supply its independently recorded PID and start time. Stop and
> ask the operator about any unknown or mismatch. Leave existing backends out of Undo.

For a fresh backend, start the matching foreground child with the verified
binary on PATH. Stop and ask if the pinned core lacks foreground `hc serve`.

If a herdr client on another machine will use the TUI session, do not run the
`herdr --session "$HERDR_SESSION" server &` block below. Observed on herdr
0.9.5 with a Linux server started that way from a shell: `herdr --remote`
offered to restart it (declined, so the effect on its panes was not seen), and
`herdr machine add` failed with `remote server is not ready for saved machines`.
On the same version, `herdr machine add` also refused a server piped to another
command, and accepted one run by systemd or under `setsid`. `herdr --remote` was
not tested with those.

> **User step.** For that case, the user runs these on the client instead, and
> the client starts the TUI server over SSH. The Step 2 plan must already
> name this start, and `kill -TERM <that PID>` on the server host as its stop.
> If it does not, add them and get consent again first. If you already
> started the server for this setup, stop it first. On the server host,
> `check_free_herdr_socket "$TUI_SOCKET_PATH"` must pass.
>
> ```bash
> ssh '<ssh-host>' 'command -v herdr && herdr --version'
> ```
>
> Continue only when the path is the Step 3 binary and the version matches the
> client's.
>
> ```bash
> herdr machine add '<ssh-host>' --label '<label>' --remote-session '<agreed TUI session name>'
> ```
>
> Observed on herdr 0.9.5, this starts the session's server and saves the
> machine. If it offers to stop or restart a remote server, answer No and stop
> for the operator; the socket was not free.
>
> Run `herdr machine list` on the client. Record the new entry's profile ID
> (the first field, 32 hexadecimal characters) with its label, SSH host and
> session. Step 8 removes the machine by that ID.
>
> On the server host, find the PID holding `$TUI_SOCKET_PATH` open:
>
> ```bash
> case "$(uname -s)" in
>   Linux) ss -H -xlnp | awk -v path="${TUI_SOCKET_PATH:?}" 'index($0, " " path " ")' ;;
>   Darwin) lsof -nP -a -U -t -- "${TUI_SOCKET_PATH:?}" ;;
> esac
> ```
>
> Expect one line with one PID (one `pid=` entry on Linux). Supply it as
> `BACKEND_PID`, set `BACKEND_SOCKET=$TUI_SOCKET_PATH`, and capture
> `BACKEND_START` as below. If nothing prints, stop for the operator: the
> server may be running under a different config directory, and the machine is
> already saved (see Step 8).

Skip the next block if the client started the TUI server in the user step
above; its socket check would fail by design.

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

Record the Step 1 physical home as `RECORDED_HOME`, the port as `CAO_PORT`,
and the chosen `BACKEND` (`herdr` or `herdr-app`) and `BACKEND_SOCKET`. Use launch or operator-supplied PIDs for
`BACKEND_PID` and `CAO_SERVER_PID` (for a child, `$!`), and capture
`BACKEND_START` and `CAO_SERVER_START` with `LC_ALL=C ps -o lstart= -p <pid>`.
For a backend child started above, that is `BACKEND_PID=$TUI_PID BACKEND_SOCKET=$TUI_SOCKET_PATH`
or `BACKEND_PID=$CORE_PID BACKEND_SOCKET=$CORE_SOCKET_PATH`.

Run each named TUI or core call and open in the recorded host, account and HOME/XDG scope
of that backend, stopping if you cannot establish it. After startup, use
`verify_launch` in each shell before CAO CLI use, Step 7 lookup, launch, pane open or write, and
scoped shutdown. Recheck each listener before stopping its process. Ask the
operator to verify any mismatch before adopting a new record.

```bash
same_process() {
  local state started
  read -r state started <<< "$(LC_ALL=C ps -o state= -o lstart= -p "${1:-0}")"
  [[ -n "${2:-}" && "$state" != Z* && "$started" == "$2" ]]
}
verify_backend() {
  local sockets
  [[ "$BACKEND_SOCKET" == /* ]] && same_process "$BACKEND_PID" "$BACKEND_START" || return 1
  case "$(uname -s)" in
    Linux) sockets=$(ss -H -xlnp) &&
      awk -v path="$BACKEND_SOCKET" -v pid="$BACKEND_PID" 'index($0, " " path " ") { n++; owned = sub("pid=" pid ",", "") && $0 !~ /pid=/ } END { exit n != 1 || !owned }' <<< "$sockets" ;;
    Darwin) sockets=$(lsof -nP -a -U -p "$BACKEND_PID" -Fn) &&
      grep -Fxq "n$BACKEND_SOCKET" <<< "$sockets" ;;
    *) return 1 ;;
  esac
}
check_home() {
  python3 -c 'import os, sys; home = sys.argv[1]; sys.exit(not home.startswith("/") or os.environ.get("CAO_HOME_DIR") != home)' "${RECORDED_HOME:-}" ||
    { echo 'Stop: CAO_HOME_DIR must match the recorded physical home.' >&2; return 1; }
}
verify_launch() {
  check_home || return 1
  local listener status=0
  if [ "${CAO_API_HOST-127.0.0.1}" = 127.0.0.1 ] &&
     [ "${CAO_API_PORT:-}" = "${CAO_PORT:?set the recorded port}" ] &&
     { [ "$BACKEND" = tmux ] || verify_backend; } &&
     same_process "$CAO_SERVER_PID" "$CAO_SERVER_START"; then
    listener="$(lsof -nP -iTCP:"${CAO_API_PORT:?set the dedicated port}" -sTCP:LISTEN -t 2>&1; status=$?; printf x; exit "$status")" || status=$?
    [ "$status:$listener" = "0:$CAO_SERVER_PID"$'\n'x ] && return 0
    [[ "${1:-}" == waiting && "$status:$listener" == 1:x ]] && return 2
  fi
  echo 'Stop: the recorded launch does not match both listeners.' >&2
  return 1
}
```

Require `verify_backend` to pass before starting CAO, then allow about 30
seconds for its bind and health, the bound of the shared restart snippet.

```bash
wait_for_launch() {
  local deadline=$((SECONDS + 30)) status health
  while :; do
    status=0
    verify_launch waiting || status=$?
    [ "$status" -eq 1 ] && return 1
    if [ "$status" -eq 0 ] && health=$(curl -fs --max-time 1 "http://127.0.0.1:$CAO_API_PORT/health"); then
      verify_launch && python3 -c 'import json, sys; d=json.load(sys.stdin); backend=sys.argv[1]; component={"herdr":"herdr","herdr-app":"herdr-core"}.get(backend); print(d["status"], d["terminal_backend"], d["components"].get(component, "") if component else ""); sys.exit(d["status"] != "ok" or d["terminal_backend"] != backend or bool(component and d["components"].get(component) != "ok"))' "$BACKEND" <<< "$health"
      return
    fi
    [ "$SECONDS" -lt "$deadline" ] || break
    sleep 1
  done
  echo 'Stop: the recorded launch did not become healthy within 30 seconds.' >&2
  return 1
}
wait_for_launch
```

Run `verify_launch`, then [Python discovery](snippets.md#find-the-servers-python) in its
normal mode: leave `CAO_DISCOVERY_MODE` unset and keep `CAO_API_PORT` at the dedicated port.
It stops unless the `cao` on PATH belongs to the server's install. Then
`[ "$PID" = "$CAO_SERVER_PID" ]` must exit 0. Keep the `ps` process line local.
Leave MCP clients on their original server; do not point them at this port.

```bash
verify_launch && cao config path &&
  sessions=$(cao session list --json) && verify_launch && printf '%s\n' "$sessions"
```

```bash
verify_launch && rows=$(herdr --session "$HERDR_SESSION" workspace list) &&
  verify_launch && printf '%s\n' "$rows"
```

```bash
verify_launch && rows=$(HC_SESSION="$APP_SESSION" hc ls --json) &&
  verify_launch && printf '%s\n' "$rows"
```

Expect `ok herdr` or `ok herdr-app` with an `ok` component, the step 1
settings path and an empty CAO list. Run only the matching named CLI check.
A fresh backend has no workspaces or terminals. For an existing backend,
compare with the operator's list. If the component is unavailable, check PATH.

## 6. Connect the desktop app

> **User step.** Confirm the app window's managing core is the one the local
> `hc` add uses for that machine list, or stop before adding. Check the name
> is free there. On the app host, use the matching command and agreed core name
> after verifying Step 3's path and version in the app's SSH alias and account.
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
> Use the second command for a local connection. Decline any install or copy
> prompt. The `--install` option skips consent. Correct PATH or the release
> and recheck the version. In the app list, record the added entry's name,
> target, account and core session. Before opening the entry or a tab, verify
> the entry and selected tab resolve to that record or stop for the operator.

**What you should see** is the added entry in that same app list.
Skip Step 6 for the TUI or a headless core.

## 7. Launch and check inbox delivery

### Launch on the dedicated server

For Antigravity or Grok on the TUI path, probe the installed TUI first.

```bash
herdr agent start --help
```

Check the TUI lists `agy` or `grok` under `--kind`. Rehearse a queued reply
with the real provider and its own lifecycle event. On the app, use
`verify_launch && HC_SESSION="$APP_SESSION" hc events` to match the event to
the conductor's address. Use tmux if the probe or smoke fails.

Use a fresh `cao-` smoke name and the agreed directory, provider and profile.
Get approval before `--auto-approve` and follow the
[launch preview](install.md#9-launch-with-an-explicit---provider) for providers
with a confirmation gate.

```bash
SMOKE_SESSION='cao-<unused name>'
PROFILE='<prepared agent profile>'
WORKER_PROFILE='<prepared worker profile>'
PROVIDER='<prepared provider>'
API="http://127.0.0.1:${CAO_API_PORT:?set the dedicated CAO port first}"
SMOKE_PORT="${CAO_PORT:?set the recorded port}"
verify_launch &&
  curl -fsS -o /dev/null -w '%{http_code}\n' "$API/agents/profiles/$PROFILE" &&
  curl -fsS -o /dev/null -w '%{http_code}\n' "$API/agents/profiles/$WORKER_PROFILE"
```

Expect two `200` responses. For a missing profile, retry with a suitable
built-in profile or prepare it in the dedicated home with setup consent.
On authenticated servers use the authorized API client and keep credentials
out of commands and reports.

```bash
verify_launch &&
  cao launch --agents "$PROFILE" --provider "$PROVIDER" --headless --auto-approve --session-name "$SMOKE_SESSION" &&
  verify_launch && cao session list
```

Match the smoke name to the TUI workspace label or `cao-<conductor ID>` in
the core's Step 5 list. In the app, match the space and tab to the Step 6 record.

### Verify both terminal identities

Record `conductor.id` as `CONDUCTOR_ID` using
`verify_launch && cao session status "$SMOKE_SESSION" --json`.
Run the identity checks, the worker creation and the reply send in the dedicated shell.
A CAO pane runs the provider CLI in the foreground, so text typed into it goes to the agent as a prompt, not to a shell.
CAO sets `CAO_TERMINAL_ID` and `CAO_SESSION_NAME` only in the panes it creates. A tab or split you open yourself starts without them.
To watch a pane, run `verify_launch` immediately before each open, then use `herdr --session "$HERDR_SESSION"`,
the verified app tab, or `HC_SESSION="$APP_SESSION" hc attach '<terminal address from hc ls>'`.
The pane shows only the agent's screen. Asking its agent to run these blocks with a shell tool is untested.
Check each recorded terminal ID against the dedicated port and session, starting with the conductor.

```bash
EXPECTED_ID="$CONDUCTOR_ID"
verify_smoke_identity() {
  verify_launch || return 1
  if [ "${CAO_API_HOST:-127.0.0.1}" != 127.0.0.1 ] ||
     [ "${CAO_API_PORT:-}" != "$SMOKE_PORT" ] || [ -z "$EXPECTED_ID" ]; then
    printf '%s\n' 'Stop: this shell does not match the recorded port and terminal.'
    return 1
  fi
  curl -fsS "http://127.0.0.1:$SMOKE_PORT/sessions/$SMOKE_SESSION/terminals" |
    python3 -c 'import json, sys; rows = json.load(sys.stdin); sys.exit(0 if any(row["id"] == sys.argv[1] for row in rows) else "Stop: terminal is absent from the dedicated session.")' "$EXPECTED_ID" || return 1
  verify_launch
}
verify_smoke_identity
```

Expect exit 0. Create the conductor's worker without an initial message,
with the conductor as its caller. Use the checked profile, provider and session
from this step. Record the returned worker ID as `WORKER_ID`.

```bash
verify_smoke_identity &&
  curl -fsS --get --request POST \
    --data-urlencode "agent_profile=$WORKER_PROFILE" \
    --data-urlencode "provider=$PROVIDER" \
    --data-urlencode "caller_id=$EXPECTED_ID" \
    "http://127.0.0.1:$SMOKE_PORT/sessions/$SMOKE_SESSION/terminals" |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])'
```

Check the worker the same way and expect exit 0.

```bash
EXPECTED_ID="${WORKER_ID:?set the recorded worker ID}"
verify_smoke_identity
```

### Queue and verify one reply

Before the turn, use the dedicated startup output's `Server logs: <path>`.

```bash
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
  verify_launch || return 1
  curl -fsS "$API/terminals/$CONDUCTOR_ID/inbox/messages" |
    python3 -c 'import json, sys; expected, worker, marker = sys.argv[1:]; rows = json.load(sys.stdin); hits = sum(r["status"] == "pending" and r["sender_id"] == worker and r["message"].partition("\n")[0] == marker for r in rows); print(f"inbox={len(rows)} pending_marker={hits}"); sys.exit(len(rows) != hits or hits != int(expected))' "$1" "$WORKER_ID" "$REPLY_MARKER"
)
check_smoke_inbox 0
```

In the dedicated shell, start a long conductor turn that sends no messages,
then rerun the status check until it prints `processing`.

```bash
verify_launch && cao session send "$SMOKE_SESSION" 'Count slowly from 1 to 300, one number per line. Use no tools.' --async
```

```bash
verify_launch && cao session status "$SMOKE_SESSION" --json |
  python3 -c 'import json, sys; s = json.load(sys.stdin)["conductor"]["status"]; print(s); sys.exit(s != "processing")'
```

Keep the conductor working. In the dedicated shell, repeat the worker check
immediately before sending only the exact marker once, as the worker, to the
recorded caller. The block uses the inbox route and parameters that MCP
`send_message` uses. Prompting the worker's agent to call `send_message` is untested.

```bash
EXPECTED_ID="$WORKER_ID"
verify_smoke_identity &&
  curl -fsS --max-time 60 --get --request POST \
    --data-urlencode "sender_id=$WORKER_ID" \
    --data-urlencode "message=$REPLY_MARKER" \
    --data-urlencode "wait_for_outcome=true" \
    "$API/terminals/$CONDUCTOR_ID/inbox/messages" | python3 -m json.tool
```

Confirm `"delivery": "queued"`. In the dedicated shell, run
`check_smoke_inbox 1` while the conductor is still working. Continue only
if the inbox contains exactly one pending row matching the marker. For the
TUI, capture the second boundary and confirm `processing` before ending the turn.

```bash
QUEUE_OFFSET="$(wc -c < "$SERVER_LOG")"
verify_launch && cao session status "$SMOKE_SESSION" --json |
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

Get approval for scoped shutdown, the exact stops from Steps 2 and 5 and any recorded
tmux start. Use each smoke's recorded IDs and unset `WORKER_ID` if it had no worker.

```bash
verify_launch && {
  if reply=$(cao session status "$SMOKE_SESSION" --workers --json 2>&1); then
    python3 -c 'import json, sys; d=json.load(sys.stdin); match=d["conductor"]["id"] == sys.argv[1] and all(w["id"] in sys.argv[2:] for w in d["workers"]); sys.exit(0 if match else "Stop: smoke terminal IDs differ. Ask the operator.")' "${CONDUCTOR_ID:?set the recorded conductor ID}" ${WORKER_ID:+"$WORKER_ID"} <<< "$reply" &&
      verify_launch && cao shutdown --session "$SMOKE_SESSION" && verify_launch && cao session list
  elif [ "$?" -eq 1 ] && [ "$reply" = "Error: No terminals found for session '$SMOKE_SESSION'" ]; then
    verify_launch && echo 'No CAO terminals remain. Verify backend absence.'
  else
    printf '%s\n' "$reply" 'Ask the operator.' >&2; false
  fi
}
```

Use the named Step 5 list. If the smoke workspace or terminals remain, stop
and ask the operator before stopping any process.

> **User step.** Match any Step 6 entry in the same app list by name, target,
> account and core session or stop for the operator. Remove it and confirm
> absence before stopping the core.
>
> If Step 5 saved the TUI session as a machine, match that entry in
> `herdr machine list` on the client by the profile ID, label, SSH host and
> session recorded in Step 5, or stop for the operator. Remove it by its
> profile ID and confirm absence before stopping the TUI server (untested: a
> saved machine left in place may reconnect and start the server again).
>
> ```bash
> herdr machine remove '<profile-id>' && herdr machine list
> ```
>
> Remove the Step 3 binary and PATH entry once the restored server no longer
> needs them.

Use the approved stops, with `kill -TERM "$BACKEND_PID"` for a verified child
or for the TUI server the client started in Step 5, after `verify_backend` passes.
Confirm each stopped process releases its listener.

For full Undo, run `check_home` before the [shared settings Undo](snippets.md#back-up-settingsjson) with the Step 1 marker path.
Keep CAO stopped, check settings absence and `check_free_cao_port`, and let the
operator restore startup or PATH changes. The CAO database and logs remain, as do
`herdr-server.log` beside the TUI socket and the named core's `core.log` and `terminals.json`
under startup `XDG_STATE_HOME` (or default state root). Closed panes and reconciled rows stay gone.

For tmux, align any startup `--terminal` or `CAO_TERMINAL_BACKEND` override
and set the recorded home's backend before restarting.

```bash
check_home && cao config set terminal.backend tmux &&
  cao config get terminal.backend
```

For tmux, set `BACKEND=tmux`, start the recorded command, capture the new
CAO PID and start time, and run `wait_for_launch`. Launch a fresh smoke,
record its conductor and unset `WORKER_ID`. Check `tmux list-sessions` and
reuse the scoped shutdown fence.

**What you should see** for full Undo is the smoke absent in CAO and Herdr,
with the dedicated server and owned backend stopped. For tmux, expect
`ok tmux` and see the smoke in both CAO and tmux before cleanup.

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
check, any saved TUI machine and its profile ID, and the settings absence marker path for undo.
