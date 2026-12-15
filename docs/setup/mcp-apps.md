---
feature: mcp-apps
title: Set up MCP Apps and AG-UI in outside hosts
applies_to: cao config path, get and set, cao-server help, MCP Apps and AG-UI routes
user_steps: [4, 5, 9]
consent_before: [1, 3, 4, 5, 6, 7, 8, 9, 10]
touches: [settings.json, frontend build output, MCP host config and environment, server launcher, server Python and uv receipt]
undo: false
---

# Set up MCP Apps and AG-UI in outside hosts: a runbook an agent can follow

Ask your agent to “set up the CAO dashboard and graph in my MCP host, and check AG-UI.”
Use the [MCP Apps](../mcp-apps.md), [control planes](../control-planes.md) and
[AG-UI](../agui.md) docs for details on each interface.

**Why a runbook.** These failures can be quiet.

- A desktop host starts a separate stdio process. It may never see a flag exported
  in your shell. Use `apps.enabled` in the settings file both processes read.
- The render tools can be listed while their HTML bundles are missing. A host
  without SEP-1865 UI support can return tool JSON without rendering the view.
- `uvx` pointed at Git `main` may run a newer operations client than your API server.
- Both the default AG-UI ambient stream and the run plane need the `agui`
  extra in the server's Python. The flag alone can leave the ambient stream
  returning HTTP 500 and the run plane returning HTTP 501.
- A browser can reject a successful HTTP response if the origin's scheme,
  host or port differs from the allowlist.

## Before you start

- Use macOS or Linux and a running CAO server. Confirm its port, settings path and
  launch method with the user. Keep unauthenticated probes on trusted loopback.
  The MCP Apps stream exposes fleet metadata such as terminal IDs, session names
  and routing topology. Get the user's OK before enabling the surface.
- Choose `apps` for MCP Apps with AG-UI, or `agui-only` for AG-UI on a server
  with MCP Apps off. Set `SETUP_PATH` in the working shell to the chosen name.
  On the AG-UI-only path, skip steps 4 and 6 and the MCP host actions in steps
  5 and 9.
- For the Apps path, use an outside MCP host that supports local stdio and
  SEP-1865 UI. For a source build, use a checkout matching the MCP executable's
  build, Node.js 20+ and npm 10+ with install scripts enabled.
- Identify the exact browser origin if testing cross-origin AG-UI. An origin
  is the scheme, host and port, with no path or trailing slash.

### Rules for the agent

1. **Stop at the first failed check** and report the result. The disabled and
   missing-extra baselines below are expected outcomes.
2. **Get the user's explicit OK** before writing backups (1), changing settings
   (3), installing frontend dependencies or building (4), provisioning a token
   (5), editing the host config or launcher (6), changing the server launcher
   or restarting it (7), reinstalling CAO with an extra or restarting it (8),
   reconnecting the host (9), or undoing changes (10).
3. **The user runs the native bundle build and host smoke.** The user also
   handles credentials and runs authenticated probes in their own approved
   client. Wait for their reported results.
4. **Never print secrets.** Keep tokens out of host JSON, chat and command
   arguments. Avoid environment dumps and credential files. Report variable names
   only. Use the exact paths and origins agreed with the user.
5. **Ask one question at a time** and reuse answers already given.

> **User step.** Marks an action you hand to the user. Keep its result pending
> until they confirm it. Continue the API checks if the host is unavailable.

**Check before use** for the host's config location, JSON shape and method for
passing environment variables. Use its current documentation.

## The steps at a glance

1. Back up the settings and record the original setup.
2. Identify the running build and establish the API baseline.
3. Set and verify the MCP Apps state.
4. Use packaged bundles or hand the source build to the user.
5. Have the user configure host authentication if needed.
6. Register both stdio servers with the host.
7. Restart the server and check the MCP Apps stream and CORS.
8. Install the AG-UI extra if needed and verify its receipt.
9. Smoke test AG-UI and hand the host checks to the user.
10. Undo, if needed.

## 1. Back up the settings and record the original setup

With the user's OK, follow [Back up settings.json](snippets.md#back-up-settingsjson).
Confirm the path is the target server's settings path. A custom `CAO_HOME_DIR`
needs to point to the same directory for the CLI, API server and MCP Apps child.
On the Apps path, make a private backup of the host config before editing it.
If the host has a separate launcher, have the user privately back up its
`CAO_MCP_APPS_ENABLED` setting. Record where it was defined or that it was
absent. The user keeps the original value in the private backup.
Keep the original server launch settings, CAO install requirement, and add-ons
for Undo. Record any file that was absent before setup.

**What you should see** is the settings path and the backup or absence marker
path described in the shared section. Keep the latter for Undo. For an existing
host config, compare it with its private copy using `cmp -s` and expect exit 0.
For a separate host launcher, get the user's confirmation that its
original setting or absence is recorded, without sharing the value. If you
cannot establish the paths, stop.

## 2. Identify the running build and establish the API baseline

Follow [Find the server's Python](snippets.md#find-the-servers-python) to set
`CAO_PY` and `PORT`. Use the confirmed server port. The two CLI paths must match.
Probe the actual executables for the commands and options used below.

```bash
cao config path --help
cao config get --help
cao config set --help
"$(dirname "$CAO_PY")/cao-server" --help
cao config get apps.enabled
BASE="http://127.0.0.1:$PORT"
health_status=$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "$BASE/health") &&
  printf '%s\n' "$health_status" &&
  test "$health_status" = 200
```

Stop here if the health check fails. Run the POST in [step 8](#8-install-the-ag-ui-extra-if-needed)
to record the run-plane baseline. On an enabled server, use this POST before
any default ambient GET. Without the SDK, the default ambient GET gives HTTP
500 and the run plane gives HTTP 501 with an install hint. Record the result
and keep the original enablement settings for Undo. Leave the ambient GET
until step 9 on an enabled installation.

When both surfaces are off, the POST returns `{"detail":"AG-UI surface disabled"}`
with HTTP 404. Confirm both disabled routes on trusted loopback with auth off:

```bash
curl -sS --max-time 5 -w '\n%{http_code}\n' "$BASE/events"
curl -sS --max-time 5 -w '\n%{http_code}\n' "$BASE/agui/v1/stream?maxSeconds=1"
```

**What you should see** is exit 0 from each help probe and both `--host`
and `--port` in the server help. On a fresh setup, the config probe prints
`false`. Health prints `200` and exits 0. The enabled run-plane baseline
returns `200` with AG-UI events or `501` with the step 8 install hint. The
disabled GET probes return
`{"detail":"MCP Apps surface disabled"}` and
`{"detail":"AG-UI surface disabled"}`, each followed by `404`. With auth on,
have the user run the corresponding checks using the authentication
instructions in step 5.

## 3. Set and verify the MCP Apps state

With the user's OK on the `apps` path, run this block to write the setting
and read it back. On the `agui-only` path, the block only reads the setting.

```bash
(
  if [ "$SETUP_PATH" = apps ]; then
    cao config set apps.enabled true || exit 1
  fi
  cao config get apps.enabled
)
```

Any nonempty `CAO_MCP_APPS_ENABLED` value overrides `apps.enabled`, including
a value that turns it off. CAO strips surrounding whitespace and lowercases
the value. Only `1`, `true` and `yes` enable Apps. A value such as `on` turns
Apps off. If you need to remove an override so the server reads the settings
file, use the consented launcher change and restart in step 7 now. Return
here to verify the API before continuing to bundles or host config.

Check the running API now. A CLI that reads a different `CAO_HOME_DIR` can
print `true` while the running server still uses another settings file.
On trusted loopback with auth off, define and run this bounded check. Keep
the function in your working shell for step 7. With auth on, have the user
make the bounded request in their own client using step 5 and apply the same
expected status.

```bash
check_events() {
  local expected_status events_status
  case "$SETUP_PATH" in
    apps) expected_status=200 ;;
    agui-only) expected_status=404 ;;
    *) return 1 ;;
  esac
  events_status=$(curl -s -N --max-time 2 -o /dev/null -w '%{http_code}' "$BASE/events") ||
    [ "$?" -eq 28 ] || return 1
  printf '%s\n' "$events_status"
  if [ "$events_status" != "$expected_status" ]; then
    printf 'Expected HTTP %s from /events, got %s.\n' "$expected_status" "$events_status" >&2
    return 1
  fi
}
check_events
```

**What you should see** on the Apps path is `true` from both CLI commands
and `200` from the API check. Curl exit 28 is normal when the open stream
reaches the time limit. On the AG-UI-only path, expect `false` from the CLI
read-back and `404` from the API check. Stop on any mismatch. Confirm the
CLI and listener use the same settings directory and check the launcher
override. If the CLI says `Nothing was written — <path> is unchanged. Fix the
file (or move it aside) and re-run.`, stop and report the settings error.

## 4. Check or build the frontend bundles

On the Apps path, use the packaged `ext_apps/apps_static` directory if it
already contains the four files below.

> **User step.** If the bundles are missing, run these commands from the root
> of a matching checkout. Use a disposable checkout or preserve any existing
> generated output before overwriting it. Check for Node.js 20+ and npm 10+
> before running the build.
>
> ```bash
> node --version
> npm --version
> ```
>
> ```bash
> (cd cao_mcp_apps && npm ci && npm run build:all) &&
> CAO_APPS_ARTIFACTS="$PWD/src/cli_agent_orchestrator/ext_apps/apps_static"
> ```
>
> Run the four-file check below and share the absolute bundle directory and
> the filenames it prints.

For packaged bundles, set `CAO_APPS_ARTIFACTS` to the absolute packaged
directory and run the same read-only check. Step 6 uses
`CAO_MCP_APPS_STATIC_DIR` when the host needs bundles from the checkout.

```bash
for view in dashboard agent event-stream graph; do
  test -s "$CAO_APPS_ARTIFACTS/$view.html" || exit 1
  printf '%s.html\n' "$view"
done
```

**What you should see** is exit 0 and four lines in order: `dashboard.html`,
`agent.html`, `event-stream.html`, `graph.html`. When a source build is
needed, keep it pending until the user confirms this result. If the files
are unavailable, leave the host checks pending and continue the HTTP checks.

## 5. The user sets the host credential if auth is enabled

> **User step.** On the Apps path with auth enabled, use your host's private
> environment configuration to provide `CAO_AUTH_LOCAL_TOKEN` to the host and both
> stdio children. In local-token mode, use the shared token configured on the
> API server. In IdP mode, use a service JWT with the CAO scopes the host tools
> need. Reconnect the host in step 9. With auth enabled on either path, use your
> own authenticated HTTP client for the route checks. The GET AG-UI stream takes
> `access_token` in the query string. `/events` and the run-plane POST use the
> Authorization bearer header.
> Share only status codes, event types and tool success.

**What you should see** from the user is confirmation that auth is off, that
the name is configured for both children on the Apps path, or that their own
HTTP client is ready on the AG-UI-only path. The host read check is in step 9.
`access_token query parameter required when auth is enabled` is the GET stream's
HTTP 401 detail when that query parameter is missing.

## 6. Register both stdio servers with the host

On the Apps path, with the user's OK, merge the following entries into the host
configuration when the bundles are ready. If the native build is pending,
defer this step and continue the API checks.
Use the absolute installed `cao-mcp-server` path. Set `CAO_HOME_DIR` to the
directory containing the settings file from step 1 if the API server uses
a custom directory. Set `CAO_MCP_APPS_STATIC_DIR` to the step 4 directory when
using external bundles. Omit those entries where the defaults apply. Both
children need the API's reachable host and port through `CAO_API_HOST` and
`CAO_API_PORT` when the defaults do not apply.

```json
{
  "mcpServers": {
    "cao": {
      "command": "<absolute path to cao-mcp-server>",
      "env": {
        "CAO_HOME_DIR": "<directory containing settings.json>",
        "CAO_MCP_APPS_STATIC_DIR": "<absolute bundle directory>",
        "CAO_API_HOST": "<CAO API host>",
        "CAO_API_PORT": "<CAO API port>"
      }
    }
  }
}
```

Add the operations entry to that same `mcpServers` object. The Git form runs
the code resolved from `main`, which can differ from the API server you installed.
For a matched local installation, use the absolute path to its
`cao-ops-mcp-server` and omit `args`.

```json
{
  "mcpServers": {
    "cao-ops-mcp": {
      "command": "<absolute path to uvx>",
      "args": [
        "--from",
        "git+https://github.com/awslabs/cli-agent-orchestrator.git@main",
        "cao-ops-mcp-server"
      ],
      "env": {
        "CAO_API_HOST": "<CAO API host>",
        "CAO_API_PORT": "<CAO API port>"
      }
    }
  }
}
```

The host starts each executable over stdio. Launch the outside host outside a
CAO-managed terminal, so the operations child has no `CAO_TERMINAL_ID`.

Before reconnecting, check the `cao` child's launch configuration for
`CAO_MCP_APPS_ENABLED` by name. Ask the user to check the environment the
host passes on to that child as well. A host-only override can disable the
render tools even when the API's `/events` returns `200`. Confirm the step 1
backup before changing a separate host launcher. With the user's OK, remove
the override wherever the child gets it so the child reads `apps.enabled`
from the shared settings file. The user confirms the name is absent from
the inherited environment. Share only whether it is present.

For the JSON shape above, check the merged file and the child's `env`
without printing any values:

```bash
python3 - '<host config path>' <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as config_file:
    child_env = json.load(config_file)["mcpServers"]["cao"].get("env", {})
if "CAO_MCP_APPS_ENABLED" in child_env:
    sys.exit("CAO_MCP_APPS_ENABLED is present in mcpServers.cao.env")
print("CAO_MCP_APPS_ENABLED is absent from mcpServers.cao.env")
PY
```

**What you should see** is exit 0 and
`CAO_MCP_APPS_ENABLED is absent from mcpServers.cao.env`. For a host that
uses a settings UI, confirm the same name is absent from the child's
environment entries there. Stop the host setup if the override is still
present or its absence cannot be confirmed. Leave host discovery pending
until the user's step 9 check.

## 7. Restart the server and check the MCP Apps stream and CORS

On the `agui-only` path, keep Apps off and set `CAO_AGUI_ENABLED` to `true` in
the API server's launch environment. CAO strips surrounding whitespace and
lowercases the value before checking for `1`, `true` or `yes`. A value such
as `on` leaves the dedicated flag off. MCP Apps also enables AG-UI, so the
dedicated flag is optional on the `apps` path. For a separate browser origin,
add the exact origin to the server's comma-separated `CAO_CORS_ORIGINS`.
Preserve any existing entries. Follow
[Restart the server and wait for health](snippets.md#restart-the-server-and-wait-for-health),
showing the exact stop and start actions when asking for the user's OK.

On trusted loopback with auth off, rerun the step 3 check for your chosen
path. With auth on, have the user repeat the equivalent request.

```bash
check_events
```

If you configured a separate browser origin, set `BROWSER_ORIGIN` to the
agreed origin and `OTHER_ORIGIN` to a value with one changed component
that is absent from the allowlist and defaults. Use an actual AG-UI
preflight. The origin strings are public browser addresses.

```bash
for origin in "$OTHER_ORIGIN" "$BROWSER_ORIGIN"; do
  curl -sS --max-time 5 -D - -o /dev/null -X OPTIONS "$BASE/agui/v1/run" \
    -H "Origin: $origin" -H 'Access-Control-Request-Method: POST' \
    -H 'Access-Control-Request-Headers: content-type,authorization'
done
```

**What you should see** is `server answers` from the restart check and
`200` from `/events` on the Apps path or `404` on the AG-UI-only path.
If you ran the preflights, the mismatched one returns HTTP 400 without
`access-control-allow-origin`. The matched one returns HTTP 200 and
`access-control-allow-origin` equal to
`BROWSER_ORIGIN`. On the Apps path, leave host discovery pending until the user
reconnects in step 9. On the AG-UI-only path, skip the MCP host checks.

## 8. Install the AG-UI extra if needed

Run this POST before the default ambient GET. The run plane reports HTTP 501
with an install hint when the SDK is missing. The default ambient GET instead
returns HTTP 500 on that build. Use the following read-only input. The empty
message list and absence of `resume` let the run plane return a snapshot
without launching a provider or answering an approval.

```bash
RUN_BODY='{"threadId":"setup-smoke","runId":"setup-smoke-1","messages":[]}'
curl -sS -N --max-time 10 -w '\n%{http_code}\n' "$BASE/agui/v1/run" \
  -H 'Content-Type: application/json' -H 'Accept: text/event-stream' \
  --data "$RUN_BODY"
```

If you get 501 with
`ag-ui-protocol is not installed. Install with: pip install cli-agent-orchestrator[agui]`,
add the `agui` extra to the server's own install. For a uv tool installation,
follow [Check an add-on is in uv's receipt](snippets.md#check-an-add-on-is-in-uvs-receipt)
with `ADDON=agui` before and after. With the user's OK, reinstall the same
requirement and source with `agui` added, including any previously recorded
extras and add-ons. For a pinned PyPI install without other add-ons, the
command is:

```bash
uv tool install --force 'cli-agent-orchestrator[agui]==<installed version>'
```

For a local tool install without other add-ons, use
`uv tool install --force '<absolute checkout path>[agui]'`. For a different
install type, follow the same receipt snippet's stop-and-ask rule, and use the
install method the user confirms. Show the exact stop and start actions when
asking for the user's OK to [restart and wait for health](snippets.md#restart-the-server-and-wait-for-health),
then recheck the live interpreter.

```bash
"$CAO_PY" -c 'from cli_agent_orchestrator.services.agui.run_plane import AG_UI_AVAILABLE; print(AG_UI_AVAILABLE); raise SystemExit(not AG_UI_AVAILABLE)'
```

**What you should see** after installing the extra is `recorded` for the uv
tool receipt and `True` from the interpreter check. Rerun the POST after that
installation. If it already returned `200` with the expected events in step
9, continue without reinstalling. Verify the POST returns `200` with those
events before the default ambient GET. Repeat the receipt and run-plane
checks after updating CAO.

## 9. Smoke test AG-UI and hand the host checks to the user

Once the POST in step 8 passes, check that the ambient stream sends its first
event. Use trusted loopback with auth off. With auth on, the user runs the
equivalent check from step 5.

```bash
curl -sS -N --max-time 5 "$BASE/agui/v1/stream?maxSeconds=1"
```

> **User step.** On the Apps path, once steps 4 and 6 are ready, reconnect or
> restart your SEP-1865 host so it starts fresh stdio children. Use its tool
> list and call interface to make these requests. For a tool picker, choose the
> named tool and enter the JSON from `arguments`.
>
> | Child | MCP method | Parameters |
> | --- | --- | --- |
> | `cao` | `tools/list` | `{}` |
> | `cao-ops-mcp` | `tools/list` | `{}` |
> | `cao` | `tools/call` | `{"name":"render_dashboard","arguments":{}}` |
> | `cao-ops-mcp` | `tools/call` | `{"name":"list_sessions","arguments":{}}` |
> | `cao` | `tools/call` | `{"name":"render_graph_view","arguments":{"provider":"memory"}}` |
>
> Confirm that the dashboard shows the same fleet as `list_sessions` and that
> the graph view renders. An empty memory store can produce an empty graph.
> Share the tool names and whether each check passed. Keep fleet and graph
> data in your approved host.

**What you should see** is a first ambient `data:` frame whose JSON `type`
is `RUN_STARTED`. The POST prints `200` and the frame types `RUN_STARTED`,
`STATE_SNAPSHOT` and `RUN_FINISHED` in order for the no-prompt run. Verify
that `RUN_STARTED` and `RUN_FINISHED` both carry the submitted `threadId` and
`runId`. On the Apps path, the `cao` child should list `render_dashboard`,
`render_agent_view` and `render_graph_view`, and `cao-ops-mcp` should list
`list_sessions`. Expect a rendered `ui://cao/dashboard`, a `list_sessions`
response with `success: true` and a `sessions` list, and a rendered
`ui://cao/graph`. Keep these native host results pending until the user
confirms them. On the AG-UI-only path, skip all MCP tool and view checks.

## 10. Undo

With the user's OK, restore the original CAO install and add-ons if step 8
changed them. If you changed host config, restore the backup or remove only
the added entries. If you changed a separate host launcher, have the user
restore its `CAO_MCP_APPS_ENABLED` setting from the private step 1 backup.
If it was originally absent, remove it. Have the user confirm restoration
without sharing the value and remove any host credential configuration they
added. Restore the original server launch environment. Follow the
[shared restart plan](snippets.md#restart-the-server-and-wait-for-health) and get
the user's approval for the exact stop and start actions before stopping the server.
Follow [settings Undo](snippets.md#back-up-settingsjson) with the backup or marker
path saved in step 1, then use the approved start action and check health.
After restoring the host config and launcher, restart the host through the
restored launcher if it changed. If only the host config changed, restart or
reconnect the host.
Discard a disposable build checkout or restore any generated output you
preserved from before step 4. Dependency caches may remain.

**What you should see** is `server answers`, the original tool receipt,
matching backup contents where backups existed, and the user's confirmation
that any changed host launcher setting is back to its original state. If
both surfaces started disabled, repeat step 2 and expect both HTTP 404
responses. If the extra started absent on an already enabled server, expect
`NOT recorded` for the tool receipt and the original HTTP 501 on the run plane.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `MCP Apps surface disabled` | API server's effective `apps.enabled` is off | Confirm the settings directory and remove any conflicting override. Repeat steps 3 and 7. |
| `apps_static/ not found (frontend not built); skipping MCP App resource registration` | MCP child cannot see the bundle directory | Verify step 4 and reconnect with the directory from step 6. |
| `MCP App artifact missing at request time: graph.html` | The directory exists but the graph bundle is missing | Verify the four files from step 4 and reconnect. |
| Tools return JSON without a view | Host lacks SEP-1865 UI support or the resource failed to load | Check host capability and the child's resource directory. |
| The view opens but its live stream is blocked on a custom port | The app's CSP allows only localhost or 127.0.0.1 on port 9889 | See the [MCP Apps endpoint descriptor](../mcp-apps.md#mcp-tools-mcp_serverapp_toolspy). |
| `AG-UI surface disabled` | Neither enablement path is active | Check step 7 in the API server launcher and restart. |
| HTTP 500 with `Internal Server Error` on the ambient stream and `ModuleNotFoundError: No module named 'ag_ui'` in the server log | The default stream's encoder is missing | Follow step 8, then repeat step 9. |
| HTTP 501 on the run plane | The server Python lacks the SDK | Follow step 8. |
| Browser CORS failure despite an HTTP response | Origin mismatch | Re-run the matching and mismatched preflights in step 7. |

## FAQ

**Who runs the native checks?** The user runs a source build when needed and
confirms tool discovery and rendering in their SEP-1865 host. The user also
supplies the OKs and handles credentials.

**What leaves this machine?** Package installs can fetch dependencies, and the
Git operations example fetches CAO from GitHub. Connected clients receive
fleet data. The graph view can also show memory data to its host.

## Report to the user

Report the settings path, the checks and status codes, the host's tool and
view results, the AG-UI event types, whether the extra was recorded, and any
user steps still pending. Include the backup locations and Undo steps.
