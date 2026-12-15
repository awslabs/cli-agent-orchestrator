---
feature: mcp-apps
title: Set up MCP Apps and AG-UI in outside hosts
applies_to: cao config path, get and set, cao-server help, MCP Apps and AG-UI routes
user_steps: [5]
consent_before: [1, 3, 4, 5, 6, 7, 8, 10]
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
- Use an outside MCP host that supports local stdio and SEP-1865 UI. For a source
  bundle build, use a checkout matching the MCP executable's build, Node.js 20+
  and npm 10+ with install scripts enabled.
- Identify the exact browser origin if testing cross-origin AG-UI. An origin
  is the scheme, host and port, with no path or trailing slash.

### Rules for the agent

1. **Stop at the first failed check** and report the result. The disabled and
   missing-extra baselines below are expected outcomes.
2. **Get the user's explicit OK** before writing backups (1), changing settings
   (3), installing frontend dependencies or building (4), provisioning a token
   (5), editing the host config (6), changing the server launcher or restarting
   it or the host (7), reinstalling CAO with an extra or restarting it (8), or
   undoing changes (10).
3. **The user handles credentials** and runs authenticated probes in their own
   approved client. Wait for their status codes, event types or tool result.
4. **Never print secrets.** Keep tokens out of host JSON, chat and command
   arguments. Avoid environment dumps and credential files. Report variable names
   only. Use the exact paths and origins agreed with the user.
5. **Ask one question at a time** and reuse answers already given.

> **User step.** Marks the step you hand to the user. Wait for them to say
> it is done.

**Check before use** for the host's config location, JSON shape and method for
passing environment variables. Use its current documentation.

## The steps at a glance

1. Back up the settings and record the original setup.
2. Identify the running build and probe the disabled baseline.
3. Enable MCP Apps in settings.
4. Check or build the frontend bundles.
5. Have the user configure host authentication if needed.
6. Register both stdio servers with the host.
7. Restart, reconnect and check the MCP Apps stream and CORS.
8. Install the AG-UI extra if needed and verify its receipt.
9. Smoke test the host views and both AG-UI endpoints.
10. Undo, if needed.

## 1. Back up the settings and record the original setup

With the user's OK, follow [Back up settings.json](snippets.md#back-up-settingsjson).
Confirm the path is the target server's settings path. A custom `CAO_HOME_DIR`
needs to point to the same directory for the CLI, API server and MCP Apps child.
Before editing anything else, make a private backup of the host config without
printing its contents. Keep the original server launch settings and the
original CAO install requirement and add-ons for Undo. Record any file that
was absent before setup.

**What you should see** in the settings backup check is
`settings.json at <path>: backup: <backup path>` or
`no settings.json at <path>: nothing to back up`. For an existing host config,
compare the backup with the original using `cmp -s` on those two paths and expect
exit 0. If you cannot establish the paths, stop.

## 2. Identify the running build and probe the disabled baseline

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
curl -sS --max-time 5 "$BASE/health"
```

On a fresh, unauthenticated setup with both surfaces off, check the two routes.
On an enabled installation, record the current state using the stream checks
in steps 7 and 9 and keep the enablement settings in your Undo baseline. Record
any missing SDK before changing the install in step 8.

```bash
curl -sS --max-time 5 -w '\n%{http_code}\n' "$BASE/events"
curl -sS --max-time 5 -w '\n%{http_code}\n' "$BASE/agui/v1/stream?maxSeconds=1"
```

**What you should see** is exit 0 from each help probe and both `--host`
and `--port` in the server help. On a fresh setup, the config probe prints
`false`. The health request returns HTTP 200. The disabled probes return
`{"detail":"MCP Apps surface disabled"}` and
`{"detail":"AG-UI surface disabled"}`, each followed by `404`. With auth on,
ask the user for the corresponding authenticated checks in step 5.

## 3. Enable MCP Apps in settings

With the user's OK, write the setting through the CLI.

```bash
cao config set apps.enabled true
cao config get apps.enabled
```

Check for a `CAO_MCP_APPS_ENABLED` override in the API server and host
launch configurations by name. If there is one, ask the user to clear it for
these processes so they read the file. The server-side check follows in step 7.

**What you should see** is `true` from both commands. Save the settings backup.
If the CLI says `Nothing was written — <path> is unchanged. Fix the file (or
move it aside) and re-run.`, stop and report the settings error.

## 4. Check or build the frontend bundles

If the installation already includes the bundles, use its packaged
`ext_apps/apps_static` directory. Otherwise, with the user's OK, run the
build in the matching checkout. Check `node --version` and `npm --version`
first. Use a disposable checkout or preserve any existing generated output
before overwriting it.

```bash
(cd cao_mcp_apps && npm ci && npm run build:all)
```

Set `CAO_APPS_ARTIFACTS` in your working shell to the absolute bundle directory.
A source build writes to
`src/cli_agent_orchestrator/ext_apps/apps_static` in that checkout. A separate
installed MCP executable can read it through `CAO_MCP_APPS_STATIC_DIR`.

```bash
for view in dashboard agent event-stream graph; do
  test -s "$CAO_APPS_ARTIFACTS/$view.html" || exit 1
  printf '%s.html\n' "$view"
done
```

**What you should see** is exit 0 and four lines, in order: `dashboard.html`,
`agent.html`, `event-stream.html`, `graph.html`. If Node or npm is unavailable
and the files are missing, stop the host portion and report it as pending.
The HTTP checks can be run independently.

## 5. The user sets the host credential if auth is enabled

> **User step.** If CAO has auth enabled, use your host's private environment
> configuration to provide `CAO_AUTH_LOCAL_TOKEN` to the host and both
> stdio children. In local-token mode, use the shared token configured on the
> API server. In IdP mode, use a service JWT with the CAO scopes the host tools
> need. Restart the host after the change. Use your own authenticated HTTP client
> for the route checks. The GET AG-UI stream takes `access_token` in the query
> string. `/events` and the run-plane POST use the Authorization bearer header.
> Share only status codes, event types and tool success.

**What you should see** from the user is confirmation that the name is configured
for both children, or that auth is off. On an enabled deployment, the user
confirms successful read access after the host reconnects in step 7.
`access_token query parameter required when auth is enabled` is the GET stream's
HTTP 401 detail when that query parameter is missing.

## 6. Register both stdio servers with the host

With the user's OK, merge the following entries into the host configuration.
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
For JSON-based hosts, check the merged file without printing its contents.

```bash
python3 -m json.tool '<host config path>' >/dev/null
```

**What you should see** is exit 0 and no output. The reconnect check below
confirms actual tool discovery.

## 7. Restart, reconnect and check the MCP Apps stream and CORS

Set `CAO_AGUI_ENABLED` to `true` in the API server's launch environment.
MCP Apps also enables AG-UI. To use AG-UI by itself, keep `apps.enabled` off
and set the dedicated flag. For a separate browser origin, add the exact
origin to the server's comma-separated `CAO_CORS_ORIGINS`. Preserve any
existing entries. With the user's OK, follow
[Restart the server and wait for health](snippets.md#restart-the-server-and-wait-for-health).
Restart or reconnect the outside host so it spawns fresh stdio children.
For an in-session CAO connection, follow
[Reconnect your MCP connection](snippets.md#reconnect-your-mcp-connection).

On trusted loopback with auth off, run:

```bash
events_status=$(curl -s -N --max-time 2 -o /dev/null -w '%{http_code}' "$BASE/events") || [ "$?" -eq 28 ]
printf '%s\n' "$events_status"
test "$events_status" = 200
```

Set `BROWSER_ORIGIN` to the agreed origin and `OTHER_ORIGIN` to a value with
one changed component and absent from the allowlist and defaults. Use an
actual AG-UI preflight. The origin strings are public browser addresses.

```bash
for origin in "$OTHER_ORIGIN" "$BROWSER_ORIGIN"; do
  curl -sS --max-time 5 -D - -o /dev/null -X OPTIONS "$BASE/agui/v1/run" \
    -H "Origin: $origin" -H 'Access-Control-Request-Method: POST' \
    -H 'Access-Control-Request-Headers: content-type,authorization'
done
```

**What you should see** is `server answers` from the restart check and
`200` from `/events` (curl exit 28 is normal for this bounded open stream).
The mismatched preflight returns HTTP 400 without `access-control-allow-origin`.
The matched one returns HTTP 200 and `access-control-allow-origin` equal to
`BROWSER_ORIGIN`. The MCP host lists `render_dashboard`, `render_agent_view`
and `render_graph_view` for the `cao` child and `list_sessions` for
`cao-ops-mcp`. If you enabled only AG-UI, `/events` still returns 404.

## 8. Install the AG-UI extra if needed

Use the following read-only input. The empty message list and absence of
`resume` let the run plane return a snapshot without launching a provider or
answering an approval.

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
install method the user confirms. Then
[restart and wait for health](snippets.md#restart-the-server-and-wait-for-health)
with the user's OK and recheck the live interpreter.

```bash
"$CAO_PY" -c 'from cli_agent_orchestrator.services.agui.run_plane import AG_UI_AVAILABLE; print(AG_UI_AVAILABLE); raise SystemExit(not AG_UI_AVAILABLE)'
```

**What you should see** is `recorded` for the uv tool receipt and `True`
from the interpreter check. An already working run plane needs no reinstall.
Repeat the receipt and run-plane checks after updating CAO.

## 9. Smoke test the host and both AG-UI endpoints

On trusted loopback with auth off, check that the ambient stream sends its
first event. With auth on, the user runs the equivalent check from step 5.

```bash
curl -sS -N --max-time 5 "$BASE/agui/v1/stream?maxSeconds=1"
```

Repeat the POST in step 8. In the host, call `render_dashboard` with `{}`
and confirm the rendered dashboard shows the same fleet as the operations
`list_sessions` tool called with `{}`. Then call `render_graph_view` with
`{"provider":"memory"}` and confirm the graph view renders. An empty memory
store can produce an empty graph. Keep any live fleet or graph data in the
user's approved host.

**What you should see** is a first ambient `data:` frame whose JSON `type`
is `RUN_STARTED`. The POST prints `200` and the frame types `RUN_STARTED`,
`STATE_SNAPSHOT` and `RUN_FINISHED` in order for the no-prompt run. Verify
that `RUN_STARTED` and `RUN_FINISHED` both carry the submitted `threadId` and
`runId`. In the host, expect a rendered `ui://cao/dashboard`, a successful
`list_sessions` response with `success: true` and a `sessions` list, and a
rendered `ui://cao/graph`. Record each result before declaring setup complete.

## 10. Undo

With the user's OK, restore the original CAO install and add-ons if step 8
changed them. Restore the host config backup or remove only the added entries,
then restart the host. Ask the user to remove any host credential configuration
they added. Restore the original server launch environment. Stop the server
and [restore settings.json](snippets.md#back-up-settingsjson), then
[restart and wait for health](snippets.md#restart-the-server-and-wait-for-health).
Discard a disposable build checkout or restore any generated output you
preserved from before step 4. Dependency caches may remain.

**What you should see** is `server answers`, the original tool receipt and
matching backup contents where backups existed. If both surfaces started
disabled, repeat step 2 and expect both HTTP 404 responses. If the extra
started absent on an already enabled server, expect `NOT recorded` for the
tool receipt and the original HTTP 501 on the run plane.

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

**Can the agent do the whole setup?** The user supplies the OKs and handles
credentials. Final rendering requires access to a SEP-1865 UI-capable host.

**What leaves this machine?** Package installs can fetch dependencies, and the
Git operations example fetches CAO from GitHub. Connected clients receive
fleet data. The graph view can also show memory data to its host.

## Report to the user

Report the settings path, the checks and status codes, the host's tool and
view results, the AG-UI event types, whether the extra was recorded, and any
user steps still pending. Include the backup locations and Undo steps.
