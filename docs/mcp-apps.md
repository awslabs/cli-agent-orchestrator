# MCP Apps — host-rendered fleet UI

CAO can expose a **sandboxed, host-rendered UI** (the
[MCP Apps](https://modelcontextprotocol.io/extensions/apps/overview) extension,
SEP-1865) so an operator can **observe and steer a CAO fleet from inside any
MCP App-capable host** — ChatGPT, Claude / Claude Desktop, VS Code (GitHub
Copilot), Microsoft 365 Copilot, Goose, Postman, MCPJam, Archestra.AI (see the
[client support matrix](https://modelcontextprotocol.io/extensions/client-matrix)
for the authoritative, up-to-date list). It
supports four single-file HTML views plus a lightweight topology widget, driven by
a small set of MCP tools and backed by `cao-server`'s event ring buffer.

Here, and in the [AG-UI docs](agui.md#the-stream), the **fleet** is the sessions
and terminals one `cao-server` can see. A *runner* is where a terminal executes:
each terminal in the dashboard snapshot carries a `runner_id`, `null` for a
local terminal.

The whole surface is **default-off and behavior-preserving**: with
`CAO_MCP_APPS_ENABLED` unset, nothing is registered and CAO behaves byte-for-byte
as it does today (localhost-only on `127.0.0.1:9889`).

## Demo

| Dashboard | Agent detail | Live event stream |
|---|---|---|
| ![dashboard](media/mcp-apps-dashboard.png) | ![agent](media/mcp-apps-agent.png) | ![event stream](media/mcp-apps-event-stream.png) |

Full motion walk-through: [`media/mcp-apps-demo.webm`](media/mcp-apps-demo.webm)
(dashboard → agent detail → live event stream updating from pushed events).

These are captured by [`cao_mcp_apps/scripts/record-demo.mjs`](../cao_mcp_apps/scripts/record-demo.mjs):
it boots the e2e host harness (`e2e/server.mjs`) — which serves the **real built
view bundles** inside an MCP-host iframe with live host data over the same
postMessage/SSE contract a host uses — drives an operator flow, and records it.
Regenerate with `cd cao_mcp_apps && npm run build:all && node scripts/record-demo.mjs`
(the recorder also emits an optimized `mcp-apps-demo.gif` when a gif-capable
ffmpeg/gifski is on the machine). The recorder picks a free port, so it never
sits on `9889`; set `DEMO_PORT` to choose one. It refuses to start while anything
answers on `9889`, so a live `cao-server` cannot end up in a recording. A true in-host render (Claude Desktop / Cursor /
Goose) can't be captured headlessly, so this harness is a faithful stand-in.

## Enabling

The steps below use a CAO checkout. From its root, [build the views](#building-the-frontend)
and run `uv sync` to install the checkout's executables in `.venv/bin/`.
Building the views here does not add them to a separate `uv tool` installation.

Start the API server in its own terminal and leave it running:

```bash
export CAO_MCP_APPS_ENABLED=true   # default: false
uv run cao-server                  # FastAPI + /events on :9889
```

The MCP server is a separate stdio process. Your MCP host starts it when it
connects, so do not also run `uv run cao-mcp-server` in a second terminal.

### Connect an MCP host

Add this entry to the host's configuration. The example uses the
`mcpServers` JSON shape accepted by desktop hosts that launch local stdio
servers.

```json
{
  "mcpServers": {
    "cao": {
      "command": "/absolute/path/to/checkout/.venv/bin/cao-mcp-server",
      "env": {
        "CAO_MCP_APPS_ENABLED": "true",
        "CAO_MCP_APPS_STATIC_DIR": "/absolute/path/to/checkout/src/cli_agent_orchestrator/ext_apps/apps_static"
      }
    }
  }
}
```

Replace both occurrences of `/absolute/path/to/checkout` with the output of
`pwd` at the checkout root. The static directory points the child process at
the four HTML files you built. If you use a separate `cao-mcp-server`
executable, keep that directory override unless its installation already
includes the views. Other hosts may use `servers` or their own UI for adding
a local stdio server. Use the same executable and environment there, then
restart or reconnect the host.

Both processes need the setting: the `env` entry enables the MCP tools and
resources for the host-launched process, while `cao-server` needs the variable
for its event endpoints. Exporting it in the API server's terminal does not
configure a host launched from the desktop.

Once connected, the host should show `render_dashboard`, `render_agent_view`
and `render_graph_view` beside CAO's other tools, plus the `ui://cao/*`
resources listed under [Surfaces](#surfaces). Calling `render_dashboard` with
`cao-server` running returns a fleet snapshot, including when there are no
sessions. If the render tools are missing, check that the host's child process
received `CAO_MCP_APPS_ENABLED=true`. If the tools appear without the views,
check the directory the host passes in `CAO_MCP_APPS_STATIC_DIR`. It should
contain `dashboard.html`, `agent.html`, `event-stream.html` and `graph.html`.
Rebuild missing files and reconnect.

The surface is packaged as the built-in **`mcp_apps` event plugin** (discovered via the
`cao.plugins` entry-point group). On MCP server startup the event plugin's
`on_mcp_server` hook registers the tools, the `ui://cao/*` resources, the topology
widget, and the capability advertisement — all best-effort, so an older FastMCP
build or a missing frontend build degrades gracefully (logged, never fatal).

## Surfaces

| Surface | URI | What it shows |
|---|---|---|
| Dashboard | `ui://cao/dashboard` | Sessions, terminals, provider status, fleet overview; the mutation entry point. |
| Agent detail | `ui://cao/agent` | One terminal: status, recent output tail, inbox depth, sub-agents. |
| Event stream | `ui://cao/event-stream` | Compact, app-only governance ticker of normalized fleet events. |
| Knowledge graph | `ui://cao/graph` | The memory graph opened by `render_graph_view`. |
| Topology widget | `cao://widget/topology` | Vanilla-JS live event view; also served at `/widgets/topology/` as a build-free fallback for hosts/older clients that don't render the full React views. |

## MCP tools (`mcp_server/app_tools.py`)

- `render_dashboard` / `render_agent_view` — return a snapshot the host renders in
  the matching `ui://cao/*` view.
- `render_graph_view` — opens the [knowledge graph](knowledge-graph-viewing.md) in the host.
- `cao_fetch_history` — fetches normalized events from `cao-server` over HTTP via
  `GET /events/history` (its ring buffer, and the durable journal for the time before
  the server's last start; see [History across a restart](#history-across-a-restart))
  rather than reading the MCP server process's memory (app-only; used for iframe
  re-hydration after a re-mount). Passes on the `incomplete` key when the server
  sets it. Returns an error if `cao-server` is unreachable, if MCP Apps is disabled (HTTP 404), if
  authorization is rejected (HTTP 401 or 403), or if an invalid `kind` is passed
  (HTTP 400).
- `subscribe_events` — returns the live SSE endpoint descriptor. Its `base_url` is
  the server's address; a wildcard bind (`CAO_API_HOST=0.0.0.0`) is reported as
  `127.0.0.1`. The view's CSP allows only `127.0.0.1:9889` and `localhost:9889`
  (`connectDomains` in `ext_apps/apps.py`), so the stream is reachable only on port
  9889: with any other `CAO_API_PORT` a CSP-enforcing host blocks it.
- `submit_command` — the **single mutation choke point**: classifies the command
  kind, applies a scope pre-check, and routes to a real Backplane HTTP endpoint.

Tools whose `visibility` omits `"model"` (`cao_fetch_history`, `subscribe_events`,
`submit_command`) are left out of `tools/list`, and `tools/call` rejects them as
unknown tools for every client, including MCP App hosts. FastMCP 3 applied this
filter itself; FastMCP 4 leaves it to the host and agent CLIs do not apply it, so
`register_app_tools` adds a middleware that keeps it.

Each rendering tool carries a `_meta.ui` annotation. The **spec-standard** tool
fields are `resourceUri` + `visibility`; the spec-standard *resource* fields are a
structured `csp`, `permissions`, `domain`, and `prefersBorder`, with MIME
`text/html;profile=mcp-app`, per the stable
[2026-01-26 spec](https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/2026-01-26/apps.mdx)
(SEP-1865, Status: Stable). `preferredFrameSize` and `requiredScopes` are
**CAO-specific** additions to `_meta.ui`, not part of the spec schema — the spec
sizes views via the host's `containerDimensions` and the View's
`ui/notifications/size-changed` notification instead, and CAO declares **no
elevated `permissions`** (camera/microphone/geolocation/clipboard) by design.

## Architecture & data flow

```
lifecycle events ─▶ event_log_publisher (observer plugin)
                      │  normalize to 6 primitives
                      ▼
                 event_log_service (500-event / 24h ring buffer)
                      │
        ┌─────────────┴─────────────┐
        ▼                           ▼
   sse_bus (/events, drop-on-slow)   cao_fetch_history (/events/history)
        │                           │
        ▼                           ▼
   iframe live stream          iframe backfill on re-mount
        ▲
   render_dashboard / render_agent_view  ── snapshot + RFC-6902 JSON Patch deltas
        │
   submit_command ─▶ scope pre-check ─▶ Backplane mutation endpoint (HTTP-only)
```

- **Semantic vocabulary** (`services/event_primitives.py`): lifecycle events
  normalize to `{launch, handoff, a2a_delegation, file_mod, completion, error}`
  (plus `other`).
- **Snapshot + diff** (`services/ui_state_service.py`): pure projection + RFC-6902
  JSON Patch so the iframe applies incremental updates.
- **SSE fan-out** (`services/sse_bus.py`): a bounded per-subscriber queue;
  drop-on-slow so one stalled iframe never back-pressures the orchestrator.
  Cross-thread publishes are marshalled onto each subscriber's loop with
  `call_soon_threadsafe` (an `asyncio.Queue` is not thread-safe).

## Capability negotiation

When enabled, the server advertises the `io.modelcontextprotocol/ui` extension on
the `initialize` handshake so MCP App hosts discover the surface
(`ext_apps/sep2133.py`). The extension is negotiated through the standard MCP
[extensions capability mechanism](https://modelcontextprotocol.io/extensions/overview#negotiation)
(`capabilities.extensions["io.modelcontextprotocol/ui"]` carrying the REQUIRED
`mimeTypes: ["text/html;profile=mcp-app"]`); the installed MCP SDK exposes only
`experimental`, so CAO advertises there and `client_supports_mcp_apps` accepts
**either** location (forward-compatible). `negotiate_capabilities` offers the
pull-model equivalent.

## Security

- **HTTP-only boundary.** Every `mcp_server` module reaches state only through the
  FastAPI REST/SSE surface (no direct `clients.tmux` / `clients.database`
  imports); an AST guard test (`test/test_http_only_boundary.py`) enforces it.
- **Sandbox.** Views are JIT-free (no `eval` / `new Function`) so they run under a
  strict host CSP with `allowUnsafeEval:false`; a CI scan fails the build on
  violations.
- **Authorization (default-off).** A generic OAuth 2.1 / RFC 9728 layer
  (`security/auth.py`) maps tokens to the `{cao:read, cao:write, cao:admin}`
  taxonomy. With `AUTH0_DOMAIN` / `CAO_AUTH_JWKS_URI` unset, every path returns
  the full scope set and nothing is enforced. When enabled, mutating endpoints
  require `cao:write`/`cao:admin` and `delete_session` requires `cao:admin`
  (enforced via the `require_any_scope` dependency), and the read-only event
  endpoints (`/events`, `/events/history`) require at least `cao:read`.
  Token validation pins the **issuer** (`iss`, against the configured
  authorization server) and the **audience** (`aud`) in addition to the RS256
  signature and `exp` — audience falls back to the PRM resource id
  (`API_BASE_URL`) so it is never silently unverified when auth is on. See
  [Key decisions & deferred hardening](#key-decisions--deferred-hardening).
- **Event endpoints are part of the default-off surface.** `/events` and
  `/events/history` (and the observer that feeds them) expose fleet metadata
  (terminal ids, session names, routing/launch/kill topology). They return
  **404 unless `CAO_MCP_APPS_ENABLED` is set**, and the `event_log_publisher`
  observer no-ops while disabled — so a CAO with the surface off retains no
  fleet event ring and exposes no event timeline. (The durable
  [event store](event-store.md) is a separate setting and keeps recording; it is
  served through `/events/history` only while the surface is on.)
- **Default posture.** With `CAO_MCP_APPS_ENABLED=true` but no credential configured
  (no IdP and no `CAO_AUTH_LOCAL_TOKEN`), the surface (including `submit_command`
  mutations) inherits CAO's unauthenticated, localhost-only trust model — keep it on
  a trusted loopback host and configure an IdP or a standalone `CAO_AUTH_LOCAL_TOKEN`
  before exposing it more widely; the server logs a startup warning in this state.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `CAO_MCP_APPS_ENABLED` | `false` | Master switch for the entire surface. |
| `CAO_MCP_APPS_STATIC_DIR` | — | Override the built `apps_static/` location. |
| `AUTH0_DOMAIN` / `CAO_AUTH_JWKS_URI` | — | Enable the auth layer (IdP mode). |
| `CAO_AUTH_AUDIENCE`, `CAO_AUTH_ISSUER` | — | Token audience / issuer for validation + PRM (IdP mode). |
| `CAO_AUTH_LOCAL_TOKEN` | — | Set alone: enables the auth layer as a shared-secret bearer every caller must present. Set with an IdP: the service JWT the MCP server forwards on its internal calls to the CAO API (see H3 below). Required for auth-enabled mutation in both modes. |

### Auth-enabled mutation (`CAO_AUTH_LOCAL_TOKEN`)

When the auth layer is enabled, the MCP server reaches Backplane state over
loopback HTTP to the FastAPI app, and those mutation endpoints now *enforce*
scope. The internal hop therefore needs a credential, which is always
`CAO_AUTH_LOCAL_TOKEN`; the MCP server attaches it as
`Authorization: Bearer <token>` on its internal `submit_command` / read calls.

- **IdP mode** (`AUTH0_DOMAIN` / `CAO_AUTH_JWKS_URI` set): provision a **machine
  token** from the same IdP, scoped with the permissions the surface needs
  (`cao:write` / `cao:admin`), and set it as `CAO_AUTH_LOCAL_TOKEN`.
- **Local-token mode** (`CAO_AUTH_LOCAL_TOKEN` set, no IdP): the variable is the
  credential itself. Export the same value in the environment of `cao-server`
  and of every client that must reach it; a match grants the full scope set.

If auth is enabled but `CAO_AUTH_LOCAL_TOKEN` is unset, `submit_command` returns
a structured, actionable error (`{"success": false, "error": "auth enabled but
CAO_AUTH_LOCAL_TOKEN is not set: …"}`) rather than surfacing a raw `401`. With
auth disabled (the default) no header is attached and behavior is unchanged.

## Building the frontend

Build all four HTML views from the checkout root and keep the shell there:

```bash
(cd cao_mcp_apps && npm ci && npm run build:all)
```

The build writes to `src/cli_agent_orchestrator/ext_apps/apps_static/`.
Hatch includes those files in a wheel only if they exist at packaging time.
Installing from a fresh Git checkout does not run the frontend build.
The committed `ext_apps/static/` topology widget works without that build.

## Key decisions & deferred hardening

This surface landed via PR [#332](https://github.com/awslabs/cli-agent-orchestrator/pull/332).
A review pass (Copilot + a manual audit) drove the following decisions; they are
recorded here because they shape how the MCP Apps surface should evolve.

**Applied in this surface**

- **The whole surface is gated on `CAO_MCP_APPS_ENABLED`, end to end.** Beyond the
  tools/resources/widget, the `event_log_publisher` observer and the `/events`
  + `/events/history` HTTP endpoints are *also* gated, so "default-off" means
  *zero retention and zero exposure* of fleet metadata, not just "no UI". Any new
  surface (endpoint, event-plugin hook, background task) MUST honor this flag.
- **Auth, when enabled, verifies issuer and audience** (not just signature/expiry),
  with audience defaulting to the PRM resource id. New protected resources should
  reuse `security/auth.py` (`get_current_scopes` / `require_any_scope`) rather than
  re-deriving validation.
- **Reads require `cao:read`; mutations require `cao:write`/`cao:admin`.** Keep the
  taxonomy meaningful: gate every new MCP-Apps-reachable read on at least
  `cao:read` and every mutation on write/admin.
- **H3 — internal MCP→API auth (resolved).** When auth is enabled the MCP server
  forwards `CAO_AUTH_LOCAL_TOKEN` as a bearer on its loopback calls to the FastAPI
  mutation endpoints, so `submit_command` succeeds end to end; a missing local
  token yields a structured, actionable error instead of a raw `401`. See
  [Auth-enabled mutation](#auth-enabled-mutation-cao_auth_local_token).
- **H4 — complete scope coverage (resolved).** Every mutating route (flows,
  workflows, memory, terminal lifecycle, settings, profile install, run-step) now
  carries a `require_any_scope` dependency — `cao:write` for create/update/run and
  `cao:admin` for destructive deletes — so an auth-enabled `cao:read` token is
  `403`'d across the whole API. A route-coverage guard test
  (`test/api/test_scope_coverage.py`) fails if a future mutating route is added
  without a scope dependency.
- **JWKS robustness.** The JWKS cache forces a single refresh + retry on an
  unknown `kid` (key rotation no longer waits out the 1 h TTL), and bounds
  reuse-on-unreachable to a 24 h staleness cap so it fails closed rather than
  trusting indefinitely-stale keys.
- **Event-history input hardening.** `/events/history` clamps `limit` to
  `[0, RING_CAPACITY]` and validates each `kinds` token against the closed event
  vocabulary (unknown kinds → `400`).
- **Event history after a restart** is read from the durable journal; see
  [History across a restart](#history-across-a-restart).

## History across a restart

`GET /events/history` answers from the 500-event, 24-hour ring buffer in the
`cao-server` process, so a restart empties the ring. Since issue #1770 it also reads
the durable [event store](event-store.md) for the time **before the current server
process started**, and the ring for everything after. The response body, its
filters (`limit`, `since`, `kinds`), its newest-last order and its scopes and errors
are unchanged.

Which kinds survive a restart:

| Kind shown | Survives | From journal row |
|---|---|---|
| `launch` (session or terminal started) | yes | `session.created`, `terminal.created` |
| `completion` (session or terminal ended) | yes | `session.ended`, `terminal.ended` |
| `handoff` / `a2a_delegation` (a message sent through the inbox and pasted) | yes, inbox messages only | `message.delivered` or `message.read`, with sender, receiver and type from its `message.queued` row |
| `other`: UI cards (`agent_ui`) and refused components | no, live only | not recorded |
| `file_mod`, `error` | no | not recorded |
| Status changes | no, live only | not recorded |
| Assignments, needs-you, task and store rows | not shown | recorded, but the ring never showed them |

Things a client can rely on:

- **No event twice.** The ring holds only events this process appended, so the journal is read
  only for rows strictly older than the process start (`event_log_service.STARTED_AT`). The two
  sources mint different ids and write at different moments, so no id links them.
  Events from the journal have `detail.source == "journal"` and keep the journal row's own id,
  which is the same on every call; ring events keep theirs. Resuming by event id after a
  restart is not possible across the two: that needs one shared id, which is not built.
- **Newest last, newest `limit`.** Journal events come first. If the ring alone fills `limit`,
  the journal is not read and the answer is the ring's, as before.
- **Overflow.** If more than 500 events arrived since the start, the oldest are gone from the ring
  and are not read back from the journal. With a `kinds` filter the ring cannot fill, the
  answer can hold events from before the restart, then a gap, then the ring.
- **Session name.** The journal's terminal rows have none. It comes from the terminal's launch
  record, matched by time, because a later terminal can reuse a terminal id. A launch saves its
  record before its agent starts, so the event's record is the newest one created by the event's
  time. When there is no such record, or it ended more than 60 seconds before the event, or the
  record is from an older version that saved it just after the event and the id was reused within
  60 seconds, `session_name` is `null` (and a completion's `agent_name` is `null`): it is not
  guessed. A launch that failed to start has its own record and only names its own events.
- **A message with no queued row** (pruned) is left out. A message an `assign` pastes as a
  worker's first prompt, and the task message of a `handoff`, do not go through the inbox, so
  they are not in the journal and are not replayed. A message to a terminal shows
  `orchestration_type: null` when the inbox row had none.
- **Same 24-hour window** as the ring, and metadata only: no message text.
- **Journal off** (`CAO_EVENTS_ENABLED=false`) or nothing recorded from before the start:
  the answer is exactly the ring's.
- **A journal that cannot be read** is not an empty history. The answer is the ring's events
  plus `"incomplete": "journal_unreadable"` (HTTP 200), and the server logs a warning. The key is
  absent otherwise.

`/agui/v1/stream` (GET, in both framings, and POST) still replays from the ring only; POST
replays only when `forwardedProps.cao.since` is given. The legacy `/events` stream is live only
and replays nothing.

## See also

- `examples/ui/mcp-apps/` — a worked enable-and-drive example.
- [Kiro Crew](kiro-crew.md) — the CAO Shelf, a standing Kiro Crew page that complements `ui://cao/dashboard`.
- `skills/cao-mcp-apps/SKILL.md` — operator playbook.
- **Authoritative spec & sources of truth:**
  - [MCP Apps — Overview](https://modelcontextprotocol.io/extensions/apps/overview) ·
    [Build an MCP App](https://modelcontextprotocol.io/extensions/apps/build)
  - [Extensions overview](https://modelcontextprotocol.io/extensions/overview) ·
    [capability negotiation](https://modelcontextprotocol.io/extensions/overview#negotiation) ·
    [client support matrix](https://modelcontextprotocol.io/extensions/client-matrix)
  - Stable spec **2026-01-26** (SEP-1865, Status: Stable):
    [`specification/2026-01-26/apps.mdx`](https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/2026-01-26/apps.mdx)
  - SDK [`@modelcontextprotocol/ext-apps`](https://www.npmjs.com/package/@modelcontextprotocol/ext-apps)
    (v1.7.4) · [API reference](https://apps.extensions.modelcontextprotocol.io/api/index.html) ·
    [repo](https://github.com/modelcontextprotocol/ext-apps)
  - Provenance / discussion: [SEP-1865 PR #1865](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/1865)

## Open follow-ups

Small items noted during the MCP Apps security review. Resolved items are marked;
open items are tracked here for visibility.

- **`pause`/`resume` gestures.** Open (frontend). `TaskControl` renders these
  buttons but `submit_command` returns `unsupported` (no Backplane route); hide or
  disable them in `cao_mcp_apps/` until routes exist.
- **`topology.js` reconnect.** Open (frontend). Reconnect with capped backoff after
  a dropped SSE stream; add a restrictive CSP / `frame-ancestors` to
  `topology.html`.
- **Unused `requires_scopes` decorator.** Open. `security/decorators.py` is not
  wired into the production tool path (the `submit_command` choke point does its
  own inline scope pre-check) — wire it or remove it.
- **Reserved primitives.** Open. `file_mod` and `error` are in the `PRIMITIVES`
  vocabulary but `normalize_kind` never emits them; document as reserved or wire
  producing events.
- **`submit_command` audit trail (optional).** Open enhancement. The choke point
  does not emit an audit record today; add one if an audit trail is desired.
