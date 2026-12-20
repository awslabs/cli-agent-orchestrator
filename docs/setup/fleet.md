---
feature: fleet
title: Set up the fleet coordinator
applies_to: cao --version; cao launch --headless --auto-approve --session-name --working-directory; cao session list --json; cao session send --timeout; cao shutdown --session; examples/deploy/fleet bin/fleet list|show|exec; bin/render-mcp-config.py; panel GET /api/fleet
user_steps: [3, 7, 8, 9, 10]
consent_before: [3, 6, 7, 8, 9, 10]
touches: [node CAO install, cao init and agent profiles, node service (systemd unit or launchd agent) with CAO_MCP_APPS_ENABLED, fleet.json, conductor/.mcp.json, panel environment, panel token file and optional panel service, provider turns]
undo: false
---

# Set up the fleet coordinator: a runbook an agent can follow

This page is for the case where you ask your agent to "run CAO on my other machines and
drive them all from one place". It is written so the agent can follow it step by step, and
plain enough for you to read along.

**Why a runbook. What usually lies:**

- **A node that answers `/health` on the node itself can still refuse the coordinator.** A
  `cao-server` started by hand accepts only the `Host` headers `localhost` and `127.0.0.1`
  unless `CAO_ALLOWED_HOSTS` lists the address the coordinator uses. The refusal is a plain
  `Invalid host header` with HTTP 400, not a connection error.
- **The port variable is not the one you think.** `bootstrap.sh` takes its port from
  `CAO_PORT` (default `9889`), not from `CAO_API_PORT`
  ([bootstrap.sh](../../examples/deploy/fleet/deploy/bootstrap.sh)). Exporting
  `CAO_API_PORT` before bootstrap leaves the node on `9889`.
- **Bootstrap's address guess can be the wrong network.** Without `CAO_BIND_HOST` it takes a
  Tailscale address, then the default-route address. On a cloud host that can be a public
  address.
- **Bootstrap "installs tmux" only in the docs.** The script checks for tmux and prints a
  warning when it is missing; it doesn't install it. Agents then fail to launch later.
- **Bootstrap replaces the CAO you have.** It runs `uv tool install` from GitHub `main` with
  `--upgrade`, and installs three profiles for `claude_code`. A second server for the same
  user and data folder refuses to start (`another server ... already owns`), so a node that
  already runs `cao-server` gets a service that never comes up.
- **A launch from the coordinator uses the coordinator's folder.** Without
  `--working-directory`, `cao launch` sends its own current folder to the node, which may not
  exist there. The coordinator also works out the tool policy from its own copy of the
  profile, and falls back to developer defaults when it has none.
- **The panel shows `500` for the whole fleet if one node has no `label`.** The docs call
  `label` optional, but the panel reads it on every node. When the panel token is set,
  only someone holding it sees the `500`, because the panel answers `401` first.
- **`cao fleet` is something else.** It inspects Kubernetes workers. The helper on this page
  is `bin/fleet` in the example folder.

Each step below ends with a check, so a failure shows up at that step.

For what the fleet coordinator is, see [Fleet coordinator](../fleet-coordinator.md) and the
example's [README](../../examples/deploy/fleet/README.md). This page only covers getting it
set up.

## Before you start

- **There is no per-request API auth on a node in this example.** The fleet doc says: "A node's `cao-server` is an
  unauthenticated command-execution surface", and "there is no per-request API auth on a
  node in this example"
  ([Transport and security](../fleet-coordinator.md#transport-and-security)). The private
  network is the only thing protecting it. Tell the user this and get their explicit OK
  before step 3. Never expose a node's port or the panel to the public internet.
- **`CAO_ALLOWED_HOSTS` is not authentication.** The same section calls it "a `Host`-header
  allowlist" ([Transport and security](../fleet-coordinator.md#transport-and-security)).
- **The panel token is opt-in.** The panel is open when `CAO_PANEL_TOKEN` is unset. When it
  is set, every request must present it, as an HTTP Basic password (any username) or as
  `Authorization: Bearer <token>`
  ([panel README, Security](../../examples/deploy/fleet/panel/README.md#security)). The
  fleet doc adds that the token "guards the panel's own port; it does not add auth to the
  nodes it fans out to, which still rely on the private network"
  ([Transport and security](../fleet-coordinator.md#transport-and-security)).
- **Claude Code signs in with an Anthropic API key or a Claude subscription**
  ([Claude Code](../claude-code.md#prerequisites)). That is the user's step, in
  [Set up a provider](providers.md#claude-code-claude_code).
- **Cost.** This guide uses hosts the user already has. A new VM, its disk, or a paid model
  turn (a provider on a node, or the AI conductor) needs the user's OK first. Name the
  resource when you ask; this page gives no prices.
- **Prerequisites:**
  - two or more machines (Linux or macOS) the user already owns, on one private network
    (Tailscale, WireGuard, a VPN, an SSH tunnel or a trusted LAN);
  - on each node, uv already installed (see [Install CAO](install.md)), tmux 3.3 or later,
    git and a checkout of this repository (step 3 runs bootstrap from it, and bootstrap
    installs CAO from a Git URL), and one provider the user has signed in to;
  - on the coordinator (it can be one of the nodes), Python 3.11 or later, a checkout of this
    repository, and CAO;
  - for the panel, uv; for the conductor, Claude Code.

  If one is missing, stop and ask.
- **macOS or Linux.** On anything else, stop and ask.

### Rules for the agent

The operator is the person responsible for the server and its launch environment. The user is the person the agent works for. They may be the same person.

1. **Stop at the first failed check** and report it. Don't guess past a refusal.
2. **Ask for the user's explicit OK before** bootstrapping a node, a launch that uses a paid
   provider, starting or installing the panel, the conductor, and every Undo action: steps 3,
   6, 7, 8, 9 and 10.
3. **Logins, keys, tokens, `sudo` and service installs are the user's.** Never type at their
   prompts or handle a token. Hand them the exact command (steps 3, 7, 8, 9 and 10).
4. **Never print secrets.** No bare `env` or `printenv`, no echoed values, no `cat` of a key
   file, no `cao env list`. Report variable names only. Never read `CAO_PANEL_TOKEN`'s value.
5. **Use exact names** from this page or from the user: node names from `fleet.json`, the
   session name you chose, never a short name you heard.
6. **Ask one question at a time**, and don't ask again for something you already have.
7. **Touch only the nodes in `fleet.json`.** Never scan a network for nodes, and never point
   a helper at a host the user didn't list.

> **User step.** Marks a step you hand to the user. Wait for them to say it's done.

**Check before use** marks a command this page can't verify offline (a vendor's install
link, a price). Check it against the vendor's current docs first.

## The steps at a glance

1. Preflight on the coordinator.
2. Plan the nodes and their addresses.
3. The user bootstraps each node.
4. Register the nodes in `fleet.json`.
5. Target each node through the registry.
6. Smoke test: launch, reply and remove on the intended node.
7. The user starts the panel with a token, and you check the fan-out.
8. Optional: the user installs the panel as a service.
9. Optional: the AI conductor.
10. Undo.

## 1. Preflight on the coordinator

Run these from the root of the user's checkout on the coordinator:

```bash
python3 --version
cao --version
cao launch --help | grep -o -- '--working-directory\|--session-name\|--headless\|--auto-approve' | sort -u
cao session send --help | grep -o -- '--timeout'
cao shutdown --help | grep -o -- '--session'
examples/deploy/fleet/bin/fleet --help
```

**What you should see:**

- `Python 3.11` or later;
- `cao, version <x.y.z>`;
- the four launch flags, `--timeout` and `--session`;
- the helper's usage, with exit 0:

```text
usage:
  fleet list                     list node names + hosts
  fleet show <node>              print the resolved API base URL
  fleet exec <node> <cao args>   run a cao command against one node
```

If any probe fails, this build or checkout is too old. Report it and stop.

## 2. Plan the nodes and their addresses

Ask the user, one question at a time, and write the answers down:

1. The node names (short ids such as `node-a`, `node-b`).
2. Each node's **private** address: the Tailscale, WireGuard, VPN or LAN address, or a DNS
   name the coordinator can reach. This is the bind address for bootstrap.
3. The port, if not `9889`.
4. Whether each node already runs `cao-server`, and whether CAO is already installed there.
5. On Linux nodes, whether the user will run bootstrap as their own user (recommended) or as
   root.

**What you should see:** one private address per node. If an address is public, or the user
isn't sure, stop: bootstrap would bind an unauthenticated server there.

If a node already runs `cao-server` for the same user, bootstrap's service hits the server
lock. Agree with the user first which server stays.

## 3. The user bootstraps each node

**Ask for the user's OK first.** This installs CAO from GitHub `main` with `--upgrade`, so
it replaces a CAO already on the node, and add-ons installed with `--with` may be dropped.
It runs `cao init`, installs the `code_supervisor`, `developer` and `reviewer` profiles for
`claude_code`, and installs a service that starts at boot (Linux) or login (macOS) and
restarts on failure. The service sets `CAO_MCP_APPS_ENABLED=true`, which bootstrap's own
warning says "widens the API surface". It binds a server with no auth to the address you
planned.

> **User step.** On **each** node, in their own terminal, from a checkout of this
> repository. First record the state the undo needs (the CAO install, and a backup of any
> of the three profiles the node already has) and report the output. If the node's CAO
> uses `CAO_HOME_DIR`, export it in this terminal first, so `C` below is that folder:
>
> ```bash
> if L=$(uv tool list --show-version-specifiers --show-with --show-extras); then printf '%s\n' "$L" | grep '^cli-agent-orchestrator ' || echo 'CAO not installed before'; else echo 'uv tool list failed: stop'; fi
> C="${CAO_HOME_DIR:-$HOME/.aws/cli-agent-orchestrator}"; B=~/cao-fleet-undo; mkdir "$B" && for p in code_supervisor developer reviewer; do for d in agent-store agent-context; do test ! -e "$C/$d/$p.md" || { mkdir -p "$B/$d" && cp -p "$C/$d/$p.md" "$B/$d/" && echo "backed up $d/$p.md"; }; done; done
> loginctl show-user "$(id -un)" -p Linger                  # Linux only; note yes or no
> command -v tmux && tmux -V                                # must be tmux 3.3 or later
> ```
>
> Only if those passed, run bootstrap with the planned address:
>
> ```bash
> CAO_BIND_HOST=<private-address> CAO_PORT=<port> bash examples/deploy/fleet/deploy/bootstrap.sh
> ```
>
> Run it as the user who signed in to the provider. On Linux, don't use `sudo`: as root the
> service runs `cao-server` as root. Pre-installing uv means bootstrap never runs its
> `curl ... | sh` uv installer.

**What you should see** from the record lines: the install, such as
`cli-agent-orchestrator v2.6.0 [required: <source>] [with: <add-on>]`, or
`CAO not installed before` (possibly after uv's `No tools installed`); then one
`backed up agent-store/<name>.md` (and `agent-context/<name>.md`) line per profile the node
already had, or nothing. The user tells you the first line for Undo. `uv tool list failed:
stop` means uv could not list its tools (an older uv can reject `--show-extras`), so the
install is unknown: stop and ask, and don't record `CAO not installed before`. A `mkdir`
error ending `File exists` means an earlier backup is there: stop and ask, before bootstrap.

**What you should see** at the end of bootstrap (the script's own lines, without their
colour codes):

```text
[bootstrap] DONE. This node is reachable at http://<private-address>:<port> over your private network.
[bootstrap] Add it to the coordinator's fleet.json:  { "name": "...", "host": "<private-address>" }
```

followed by its `[warn] SECURITY: ...` lines. Which service it installed:

| Node | Service | File |
| --- | --- | --- |
| Linux, normal user | systemd user unit, plus `loginctl enable-linger` | `~/.config/systemd/user/cao-server.service` |
| Linux, root | systemd system unit, runs as root | `/etc/systemd/system/cao-server.service` |
| macOS | launchd agent `dev.cao.server` | `~/Library/LaunchAgents/dev.cao.server.plist` |

Bootstrap's other messages, quoted from the script, and what they mean:

- `could not determine a bind address — set CAO_BIND_HOST=<ip-or-hostname> and re-run`:
  no address was found. Set `CAO_BIND_HOST` and run it again.
- `tmux missing — install tmux >= 3.3 before launching agents`: bootstrap carried on
  without tmux. Install tmux before step 6.
- `claude CLI missing — install (npm i -g @anthropic-ai/claude-code) and authenticate (claude setup-token)`:
  only the `claude_code` profiles are affected. Set up the provider with
  [Set up a provider](providers.md) before step 6.
- `profile <name> install skipped`: that profile isn't on the node. Note it.
- `enable-linger failed (run: sudo loginctl enable-linger <user>)`: the user service stops
  when the user logs out. The user runs that command.
- `systemctl --user not ready (no user bus in this session).`, then
  `finish after a fresh login with:  systemctl --user enable --now cao-server.service`: the
  unit file is written but not started. The user logs in again and runs that command.
- `server not answering on <address>:<port>`: the service did not come up. A common cause is
  another server already owning the data folder. On Linux the user runs
  `journalctl --user -u cao-server.service -n 50` and looks for
  `cao: another server (PID ..., port ..., started ...) already owns`. If
  `systemctl --user not ready` came first, that's the cause; the `server not answering`
  line that follows is expected.
- `unsupported OS: <name>`: stop.

**What you may check yourself**, from the coordinator, for each node:

```bash
curl -s --max-time 5 "http://<private-address>:<port>/health"
```

JSON with `"status":"ok"` and `"service":"cli-agent-orchestrator"`. `Invalid host header`
means the node's `CAO_ALLOWED_HOSTS` doesn't list that address: the node wasn't started by
bootstrap, or by a different address. A timeout means the network path is wrong: stop and
ask.

## 4. Register the nodes in `fleet.json`

From the example folder, copy the sample and edit it. `fleet.json` is git-ignored.

```bash
cd examples/deploy/fleet
test ! -e fleet.json || { echo 'fleet.json already exists: stop and ask'; exit 1; }
cp fleet.example.json fleet.json
```

Edit `fleet.json` to one entry per node. Give **every** node a `name`, `host` and `label`;
add `port` only when it differs from the top-level `port`:

```json
{
  "port": 9889,
  "machines": [
    { "name": "node-a", "host": "<node-a-private-address>", "label": "coordinator", "role": "central" },
    { "name": "node-b", "host": "<node-b-private-address>", "label": "worker", "role": "agent" }
  ]
}
```

Then check how the helper reads it:

```bash
bin/fleet list
bin/fleet show node-b
curl -s --max-time 5 "$(bin/fleet show node-b)/health"
```

**What you should see:** one `<name> <host>` line per node; `http://<host>:<port>` for
`node-b`; the same `/health` JSON as step 3. Repeat the last two for every node.

- `fleet: unknown node '<name>'` (exit 1): the name isn't in `fleet.json`. Use the exact name.
- `fleet: no fleet registry at '<path>'` (exit 2): the helper reads `$CAO_FLEET_CONFIG`, or
  else `fleet.json` next to the example. Fix the path.
- `fleet: unknown command '<word>'` with `did you mean:  fleet exec ...`: `exec` was left out.

## 5. Target each node through the registry

`bin/fleet exec <node> <args>` runs the real `cao` with that node's `CAO_API_HOST` and
`CAO_API_PORT`. Check every node:

```bash
bin/fleet exec node-a session list --json
bin/fleet exec node-b session list --json
```

**What you should see:** `[]` from each new node (or its existing sessions), exit 0.

- `Error: Failed to connect to cao-server: HTTPConnectionPool(host='<host>', port=<port>) ...`:
  the node is down or unreachable. Go back to step 3's check.
- `Error: Failed to connect to cao-server: 400 Client Error: Bad Request for url: http://<host>:<port>/sessions`:
  the node refused the `Host` header (`curl` on `/health` shows `Invalid host header`). See
  step 3.

## 6. Smoke test: launch, reply and remove on the intended node

**Ask for the user's OK first**: a real provider's reply is a paid model turn. Use the
provider the user set up on `node-b`, and a folder that exists **on `node-b`**. The
coordinator's copy of the profile decides the tool policy. If it has none, the launch falls
back to developer defaults, so keep the same profile on both (a bootstrapped node has
`developer` for `claude_code`).

```bash
bin/fleet exec node-b launch --agents developer --provider <provider> --headless --auto-approve \
  --session-name cao-fleet-smoke --working-directory <folder-on-node-b>
bin/fleet exec node-b session list --json
bin/fleet exec node-a session list --json
```

**What you should see:**

- the launch prints `Session created: cao-fleet-smoke` and `Terminal created: developer-<id>`;
- `node-b` lists `cao-fleet-smoke` with `"provider": "<provider>"` and status `idle`;
- `node-a` does not list it.

- `Error: cao-server refused the launch (400): Working directory does not exist: <path>`:
  the folder isn't on `node-b`. Ask the user for one that is.
- `Invalid provider '<name>'. Available providers: ...`: use a name from that list.

Send one message and read the reply:

```bash
bin/fleet exec node-b session send cao-fleet-smoke 'Reply with the single word: pong' --timeout 300
```

**What you should see:** the agent's reply, here `pong`, and exit 0.
`Terminal <id> is currently <status>. Wait for it to finish before sending.` means it is
still starting: wait, then send again.

Read the result in a second place, the node's own API:

```bash
curl -s --max-time 5 "$(bin/fleet show node-b)/sessions"
```

**What you should see:** a JSON list with `"name":"cao-fleet-smoke"`. Then remove it and
check both nodes:

```bash
bin/fleet exec node-b shutdown --session cao-fleet-smoke
bin/fleet exec node-b session list --json
bin/fleet exec node-a session list --json
```

**What you should see:** `✓ Shutdown session 'cao-fleet-smoke'`, then `[]` from both nodes.

## 7. The user starts the panel with a token, and you check the fan-out

**Ask for the user's OK first.** The panel can launch, type into and stop agents on every
node. It binds `127.0.0.1:9888` by default (`CAO_PANEL_HOST`, `CAO_PANEL_PORT`), and reads
`$CAO_FLEET_CONFIG`, then `../fleet.json`, then the placeholder `../fleet.example.json`
([panel README](../../examples/deploy/fleet/panel/README.md#configuration)). Set
`CAO_FLEET_CONFIG` so it can't fall back to placeholder nodes.

> **User step.** In their own terminal on the coordinator, from the example folder, the user
> writes a token once to a private file (one `CAO_PANEL_TOKEN=<hex>` line, which a shell
> and the step 8 unit can both read; it is never shown) and starts the panel. Keep
> `CAO_PANEL_HOST` on `127.0.0.1` or a private address, never a public one:
>
> ```bash
> cd panel
> uv sync --locked
> test -e ~/.config/cao-fleet-panel.env || (umask 077 && mkdir -p ~/.config && python3 -c 'import secrets; print("CAO_PANEL_TOKEN=" + secrets.token_hex(32))' > ~/.config/cao-fleet-panel.env)
> ls -l ~/.config/cao-fleet-panel.env
> set -a; . ~/.config/cao-fleet-panel.env; set +a
> export CAO_FLEET_CONFIG="$PWD/../fleet.json"
> CAO_PANEL_HOST=127.0.0.1 uv run fleet-panel
> ```
>
> Then, in a second terminal, they load the same file and check the fan-out and the status
> code without showing the token:
>
> ```bash
> set -a; . ~/.config/cao-fleet-panel.env; set +a
> printf 'header = "Authorization: Bearer %s"\n' "$CAO_PANEL_TOKEN" | curl --config - -s --max-time 10 http://127.0.0.1:9888/api/fleet | python3 -c 'import json,sys; [print(m["name"], m["host"], m["online"], len(m["sessions"])) for m in json.load(sys.stdin)["machines"]]'
> printf 'header = "Authorization: Bearer %s"\n' "$CAO_PANEL_TOKEN" | curl --config - -s -o /dev/null -w '%{http_code}\n' --max-time 10 http://127.0.0.1:9888/api/fleet
> ```

**What the user should see:** `ls -l` starting `-rw-------`;
`Uvicorn running on http://127.0.0.1:9888`; then one `<name> <host> True 0` line per node,
and `200`. A node that is down shows `<name> <host> False 0`, and the others still show: the
panel isolates each node.

- `500`, after the first check ends with
  `json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)`: a node in
  `fleet.json` has no `label`. Add one (step 4); the panel reads the file on each request.

**What you may check yourself** (no token needed):

```bash
curl -s -w ' %{http_code}\n' --max-time 5 http://127.0.0.1:9888/api/fleet
```

`{"detail":"authentication required"} 401` proves the token is on. A `200` means the panel
started without `CAO_PANEL_TOKEN`: ask the user to stop it and start it again as above.

- Placeholder hosts such as `100.64.0.11` in the fan-out's host column: the panel fell back to
  `fleet.example.json`.

## 8. Optional: the user installs the panel as a service

Skip this unless the user wants the panel to survive a reboot (Linux only).

> **User step.** From the example folder, the user copies
> [`panel/systemd/fleet-panel.service.example`](../../examples/deploy/fleet/panel/systemd/fleet-panel.service.example)
> out of the checkout, so the tracked file stays unchanged:
>
> ```bash
> cp panel/systemd/fleet-panel.service.example ~/fleet-panel.service
> ```
>
> In `~/fleet-panel.service` they replace `YOUR_USER`, `YOUR_PANEL_HOST` and the panel path,
> set `CAO_FLEET_CONFIG`, and replace the line `Environment=CAO_PANEL_TOKEN=YOUR_PANEL_TOKEN` with
> `EnvironmentFile=/home/<user>/.config/cao-fleet-panel.env` (step 7's file, so the token
> is never pasted). They stop the step 7 panel first (`Ctrl-C` in its terminal), so the
> unit can bind its port. Then they install it:
>
> ```bash
> sudo cp ~/fleet-panel.service /etc/systemd/system/fleet-panel.service
> sudo systemctl daemon-reload && sudo systemctl enable --now fleet-panel.service
> ```

**What you may check yourself**, once the step 7 panel has stopped, so the answer comes
from the unit:

```bash
systemctl show -p ActiveState,SubState,NRestarts fleet-panel.service
sleep 10
systemctl show -p ActiveState,SubState,NRestarts fleet-panel.service
```

It passes only if both reads show `ActiveState=active`, `SubState=running` and the same
`NRestarts` value (systemd counts each automatic restart there), so the unit is not
crash-looping. Then step 7's 401 check passes on the unit's host and port.

If it fails, look for the cause in `journalctl -u fleet-panel.service -n 20 --no-pager`.
That may need the `adm` or `systemd-journal` group or `sudo`, and an empty journal is not
a pass. A bind error means the step 7 panel still runs: ask the user to stop it.

## 9. Optional: the AI conductor

The conductor is Claude Code with one `cao-ops-mcp-server` per node. Its one-shot mode runs
`claude --print --dangerously-skip-permissions`, wired to every node
([CONDUCTOR.md](../../examples/deploy/fleet/conductor/CONDUCTOR.md)). Each prompt is a paid
model turn. Ask for the user's OK first.

You may render its MCP file yourself, from the example folder:

```bash
python3 bin/render-mcp-config.py
command -v cao-ops-mcp-server
```

**What you should see:** `wrote <checkout>/examples/deploy/fleet/conductor/.mcp.json with <n> servers: cao-node-a, cao-node-b`
(one `cao-<name>` per node), and a path for `cao-ops-mcp-server`.
`render-mcp-config: no fleet registry at '<path>'.` means `fleet.json` is missing. The
file is git-ignored.

> **User step.** The user signs in to Claude Code (see
> [Set up a provider](providers.md#claude-code-claude_code)), then starts the conductor in
> their own terminal and asks for a read-only status:
>
> ```bash
> examples/deploy/fleet/bin/fleet-conductor
> ```
>
> In the chat, they ask: "Status across the fleet". CONDUCTOR.md says to prefer the
> interactive mode for anything consequential.

**What the user should see:** a summary per node by name, matching step 5. Never run the
conductor yourself. `fleet-conductor: missing <path>` means the MCP file wasn't rendered.

## 10. Undo

Each of these stops servers or deletes files, so get the user's OK. Newest first. Undo is
partial: see "What Undo leaves" below.

1. **Test sessions.** For each node, list and remove what this guide started
   (`cao-fleet-smoke`, and any `fleet-panel-<hex>` session the panel made):

   ```bash
   bin/fleet exec node-b session list --json
   bin/fleet exec node-b shutdown --session cao-fleet-smoke
   ```

   **Check:** `[]` from `session list` on every node.
2. **The conductor and the panel.** The user stops the conductor and the step 7 panel
   (`Ctrl-C`), if it still runs.
   Then remove the files this guide added, after showing them to the user:

   ```bash
   rm -f conductor/.mcp.json
   rm -rf panel/.venv
   rm -f fleet.json
   ```

   **Check:** `ls conductor/.mcp.json fleet.json` reports `No such file or directory` for both,
   and `git status --short .` in the example folder prints nothing.

> **User step.** The user removes what needs `sudo` or the node itself, on each host:
>
> - Panel service, if step 8 ran:
>
>   ```bash
>   sudo systemctl disable --now fleet-panel.service
>   sudo rm /etc/systemd/system/fleet-panel.service && sudo systemctl daemon-reload
>   rm ~/fleet-panel.service
>   ```
>
> - Panel token file, on the coordinator, once the panel is stopped:
>   `rm ~/.config/cao-fleet-panel.env`.
> - Node service, Linux user unit:
>
>   ```bash
>   systemctl --user disable --now cao-server.service
>   rm ~/.config/systemd/user/cao-server.service && systemctl --user daemon-reload
>   loginctl disable-linger "$(id -un)"      # only if step 3 recorded Linger=no
>   ```
>
> - Node service, Linux system unit (bootstrap as root):
>
>   ```bash
>   sudo systemctl disable --now cao-server.service
>   sudo rm /etc/systemd/system/cao-server.service && sudo systemctl daemon-reload
>   ```
>
> - Node service, macOS launchd agent:
>
>   ```bash
>   launchctl unload "$HOME/Library/LaunchAgents/dev.cao.server.plist"
>   rm "$HOME/Library/LaunchAgents/dev.cao.server.plist"
>   ```
>
> - Profiles: restore each one step 3 backed up, and remove only the ones bootstrap added
>   (`cao profile remove` deletes from `agent-store` only, so the loop also handles
>   `agent-context`). If step 3 exported `CAO_HOME_DIR`, export the same value here first.
>   The loop runs only if step 3's backup folder exists:
>
>   ```bash
>   C="${CAO_HOME_DIR:-$HOME/.aws/cli-agent-orchestrator}"; B=~/cao-fleet-undo; if ! test -d "$B"; then echo "no backup at $B: stop and ask"; else for p in code_supervisor developer reviewer; do if test -e "$B/agent-store/$p.md"; then cp -p "$B/agent-store/$p.md" "$C/agent-store/"; else cao profile remove "$p" --yes; fi; if test -e "$B/agent-context/$p.md"; then cp -p "$B/agent-context/$p.md" "$C/agent-context/"; else rm -f "$C/agent-context/$p.md"; fi; done; ls "$C/agent-store" "$C/agent-context"; fi
>   ```
>
>   `✓ Removed '<name>' from <path>/agent-store` for each profile bootstrap added; `ls`
>   lists only the profiles the node had before. For a profile bootstrap skipped,
>   `Error: Profile '<name>' not found in local store.` is expected. `no backup at <path>`
>   means step 3's backup is missing or Undo already ran: stop and ask. Only once `ls`
>   looks right, delete the backup:
>
>   ```bash
>   rm -r ~/cao-fleet-undo
>   ```
> - CAO itself. If step 3 recorded `CAO not installed before`:
>   `uv tool uninstall cli-agent-orchestrator`. Otherwise reinstall what it recorded, then
>   check `cao --version` prints the recorded version:
>
>   ```bash
>   uv tool install '<spec>' --with '<add-on>' --reinstall
>   cao --version
>   ```
>
>   `<spec>` is the `required:` source when it is a URL or path, else
>   `cli-agent-orchestrator==<recorded version>`. With `[extras: <x>]`, write
>   `cli-agent-orchestrator[<x>] @ <source>` (or `cli-agent-orchestrator[<x>]==<version>`).
>   Give one `--with` per recorded add-on, or none. A branch ref such as `@main` is not
>   pinned: the reinstall gets that branch's commit today, not the one the node had.
> - **Delete any host you created for this**, with its disks, in the provider's console.

**What Undo leaves:** `cao init`'s database and the skills it seeded, under
`~/.aws/cli-agent-orchestrator`. On a node that already had CAO, that folder holds the
user's own data, and CAO has no command that reverses `cao init`. On a node that had no
CAO before, the user may delete the folder.

**What you may check yourself**, from the coordinator, for each node:

```bash
curl -s -o /dev/null -w '%{http_code}\n' --max-time 5 "http://<private-address>:<port>/health"
```

`000` means the node no longer answers.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `Invalid host header` (HTTP 400) from a node | The node's `CAO_ALLOWED_HOSTS` doesn't list the address the coordinator uses | Start the node with bootstrap and that address (step 3) |
| Bootstrap ends with `server not answering on ...` | Another `cao-server` owns the same data folder, or the bind address isn't on this host | Check the service log for `another server ... already owns` (step 3) |
| Node is on `9889` though you set `CAO_API_PORT` | Bootstrap reads `CAO_PORT` | Re-run bootstrap with `CAO_PORT=<port>` (step 3) |
| `Working directory does not exist` on launch | The launch sent the coordinator's folder | Pass `--working-directory` with a folder on that node (step 6) |
| The user's status check prints `500` (the agent's no-token check still shows `401`) | A node in `fleet.json` has no `label` | Add a `label` to every node (step 4) |
| Panel shows `100.64.0.x` nodes | It fell back to `fleet.example.json` | Set `CAO_FLEET_CONFIG` (step 7) |
| Panel answers `200` without a token | `CAO_PANEL_TOKEN` wasn't set in its environment | The user restarts it with the token (step 7) |
| `fleet-conductor: missing ...` | The MCP file wasn't rendered | Run `python3 bin/render-mcp-config.py` (step 9) |

## FAQ

**Can the agent do the whole thing?** Everything except bootstrap and its undo on each
node, the panel token and start, the service installs and removals, the Claude Code sign-in
and the conductor, and the OKs.

**What leaves this machine?** The coordinator's requests to each node in `fleet.json`, over
the user's private network. Bootstrap downloads CAO from GitHub, the panel's `uv sync`
downloads its locked packages, and a provider sends its turns to its vendor.

**Can I rehearse it on one machine?** Yes, as this guide's rehearsal did: two scratch
`cao-server`s with separate `HOME`s, private tmux sockets and ports, bound to `127.0.0.2` and
`127.0.0.3`, with each node's `CAO_ALLOWED_HOSTS` set the way bootstrap sets it.

## Report to the user

When done, tell the user in plain words: which nodes are in `fleet.json` and their
addresses, which service each node got, every check that passed, every user step they did,
whether the panel and conductor are set up, the warning that there is no per-request API
auth on a node in this example and the nodes must stay on the private network, and how to
undo (and what it leaves).
