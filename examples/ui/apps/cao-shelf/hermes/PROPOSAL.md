# Proposal: Hermes parity with the Kiro Crew CAO Shelf App

Status: design. No code has changed. Every claim cites a file and line; **[UNVERIFIED]** marks
anything the author could not confirm in source.

**Targets.** The Hermes desktop app and dashboard as of 2026-12-19.
CAO **2.5.4 and current main** (the same CAO the Kiro Crew App targets).
shelf-core **0.2.0** (`apps/cao-shelf/shelf-core/`).

**Companion files.** Kiro Crew design record:
[`examples/ui/apps/cao-shelf/kiro-crew/PROPOSAL.md`](../kiro-crew/PROPOSAL.md).
Shared API contract: [`shelf-core/api-contract.md`](../../../../../apps/cao-shelf/shelf-core/api-contract.md).
Schemas: [`shelf-core/schemas/`](../../../../../apps/cao-shelf/shelf-core/schemas/).

---

## 1. Feature inventory

Every feature the Kiro Crew App has today, with the Kiro Crew implementation, the Hermes
mechanism and the gap.

| # | Feature | Kiro Crew implementation | Hermes mechanism today | Gap or risk |
|---|---------|--------------------------|------------------------|-------------|
| 1 | **Shelf page** (tiers, cards, counts) | `ui/src/App.tsx:67-296`, route `/apps/cao-shelf` | `desktop/plugin.js:67-191`, route `/cao-shelf` | Parity in structure. Hermes page lacks tier toggles, nav badge, live region, stale dimming. |
| 2 | **Ask conductor** | `ui/src/components/AskForm.tsx:1-82`, POST `/api/sessions/{name}/ask` | `desktop/plugin.js:202-216`, POST `/sessions/{name}/ask` | Parity. Both call `Actions.ask` (`shelf-core/cao_shelf/actions.py:285-314`). |
| 3 | **Answer terminal** | `ui/src/components/AnswerBox.tsx:1-201`, polls `/api/terminals/{id}/prompt` | `desktop/plugin.js:309-483`, polls `/terminals/{id}/prompt` | Parity. Both call `Actions.prompt` and `Actions.answer` (`actions.py:356-491`). |
| 4 | **Start session** | `ui/src/components/StartDialog.tsx:1-172`, POST `/api/sessions` | `desktop/plugin.js:568-662`, POST `/sessions` | Parity. Both call `Actions.start` (`actions.py:516-573`). Hermes Start dialog has no relay option (feature 12 is missing). |
| 5 | **Stop / cleanup** | `ui/src/components/StopDialog.tsx:1-156`, POST `/api/stop/plan`, POST `/api/stop/execute` | `desktop/plugin.js:485-566`, same POST routes | Parity. Both call `Actions.stop_plan` and `Actions.stop_execute` (`actions.py:576-691`). |
| 6 | **History drawer** (per card) | `ui/src/components/HistoryDrawer.tsx:1-86`, GET `/api/sessions/{name}/history`, GET `.../history/{id}/rows` | **Missing.** | Backend routes exist in Hermes (`plugin_api.py:251-254`) but no UI reads them. |
| 7 | **All history** panel | `ui/src/components/AllHistory.tsx:1-47`, GET `/api/history` | **Missing.** | Backend route missing from `plugin_api.py`. shelf-core `Poller.history_all` (`poller.py`) is ready. |
| 8 | **Settings panel** | `ui/src/components/Settings.tsx:1-86`, GET/PUT `/api/config` | **Missing.** | Backend routes exist (`plugin_api.py:226-242`) but no UI. |
| 9 | **Tier toggles** (per-tier show/hide) | `ui/src/components/TierToggles.tsx:1-52`, localStorage `cao-shelf:tiers` | **Missing.** Hermes page has only a stale toggle (`plugin.js:86-87`). | |
| 10 | **Nav badge** (NEEDS YOU count) | `ui/src/App.tsx:245-248`, `useNavBadge()` from `@kirocrew/app-sdk` | **Missing.** Hermes registers nav at `plugin.js:675-679` but sets no badge. | Hermes `@hermes/plugin-sdk` exports `Badge` (`plugin.js:2`). Check whether the SDK lets a plugin set a nav badge dynamically. **[UNVERIFIED]** |
| 11 | **Stale dimming and banner** | `ui/src/App.tsx:117-134`, CSS `opacity: 0.66`, snapshot age | **Missing.** | |
| 12 | **Remote control** (relay chat) | `agents/cao-remote-control.json` (62 lines), `ui/src/components/RelayDialog.tsx`, `RelayControls.tsx`, `ui/src/chat.ts`; backend: `shelf-core/cao_shelf/relays.py` (850+ lines), `gateway.py` (283 lines); routes: GET/POST `/api/relays`, POST `.../end`, POST `.../takeover` (`http.py:210-220`) | **Missing entirely.** `plugin_api.py` imports neither `relays` nor `gateway` (line 48-53). `plugin.js` has no relay UI. | The largest gap. See section 3. |
| 13 | **Remote control agent** | `agents/cao-remote-control.json`: 5 tools, bash/fs deny, `includeMcpJson: false`, `disabledTools` for 14 ops tools | **No agent.** | On Hermes the equivalent is a locked-down profile. See section 3. |
| 14 | **Relay risk disclosure** | `relays.py:87-115` (`RISK`, `RISK_DETAIL`), shown in `RelayDialog.tsx:51-105` | **Missing.** | The same `RISK` and `RISK_DETAIL` text must be shown word for word. |
| 15 | **Relay state machine** | `relays.py:330-860`: attach, end, takeover, reconcile, orphaned, needs_reattach, watch thread | **Missing.** | shelf-core `Relays` class already exists. It calls `GatewayClient`, which speaks Kiro Crew's gateway only. See section 2. |
| 16 | **Proxy signature auth** | `shelf-core/cao_shelf/auth.py:77-127` (v1 + v2 nonce), checked in `http.py:279-302` | Hermes `auth_middleware` checks dashboard session token (`plugin_api.py:1-17 docstring`). `plugin_api.py` does not use `auth.py`. | No gap: Hermes authentication is host-provided. The Hermes API is not exposed outside the dashboard session. |
| 17 | **Body checks** (JSON, 64 KiB, content-type) | `http.py:283-319` | `plugin_api.py:156-198` (`_read_capped`, `_body`) | Parity. Same 64 KiB limit, same error codes. |
| 18 | **`app.json` manifest** | `kiro-crew/app.json` (25 lines): agents, permissions, `mcpTools: wait`, `sessionApproval` | `hermes/plugin.yaml` (5 lines), `dashboard/manifest.json` (10 lines) | Hermes manifest has no agent, permission or MCP-tool declarations. Those mechanisms do not exist in the Hermes plugin system. |
| 19 | **`install.sh`** (531 lines) | Finds kirocrew, validates version, builds UI, stages, installs, trusts, enables, consent | **Missing.** The Hermes README describes 6 manual symlink steps. | See section 5. |
| 20 | **Uninstall and purge** | `install.sh --uninstall [--purge-data]` | Manual removal (README lines 285-305) | See section 5. |
| 21 | **Unit tests** (backend) | `kiro-crew/tests/` (8 files, 60+ tests): manifest, agent prompt, install.sh, server entry, guards | `hermes/tests/test_hermes_api.py` (356 lines, 51 tests), `test_hermes_backend_location.py` (32 lines, 1 test) | Hermes tests cover routes and body checks. Missing: relay routes, all-history route, agent/profile validation. |
| 22 | **E2E tests** | `kiro-crew/e2e/` (14 Playwright journeys against an isolated rig) | **Missing.** | See section 6. |
| 23 | **Data files** | `data/config.json`, `data/ledger.json`, `data/relays.json` (all 0600) | `plugin-data/cao-shelf/config.json`, `plugin-data/cao-shelf/ledger.json` | Missing: `relays.json` (follows from missing relay feature). |
| 24 | **Live region** (accessibility) | `ui/src/App.tsx:239-244`, `aria-live="polite"` announces NEEDS YOU entries | **Missing.** | |

---

## 2. shelf-core reuse

### 2.1 What shelf-core already serves

Every Hermes backend route delegates to a shelf-core module. The table shows the route, the
shelf-core call, and the proof that Hermes already uses it.

| Hermes route | shelf-core call | Hermes proof |
|---|---|---|
| GET `/shelf` | `Poller.shelf(since)` | `plugin_api.py:212-215` |
| GET `/status` | `Poller.status()` | `plugin_api.py:218-223` |
| GET `/config` | `ConfigStore.get()` | `plugin_api.py:226-229` |
| PUT `/config` | `ConfigStore.update(body)` | `plugin_api.py:232-242` |
| GET `/profiles` | `Actions.profiles()` | `plugin_api.py:245-248` |
| GET `/sessions/{name}/history` | `Poller.history(name)` | `plugin_api.py:251-254` |
| GET `/terminals/{id}/prompt` | `Actions.prompt(tid)` | `plugin_api.py:257-260` |
| POST `/sessions/{name}/ask` | `Actions.ask(name, body)` | `plugin_api.py:263-265` |
| POST `/terminals/{id}/answer` | `Actions.answer(tid, body)` | `plugin_api.py:268-270` |
| POST `/sessions` | `Actions.start(body)` | `plugin_api.py:273-275` |
| POST `/stop/plan` | `Actions.stop_plan(body)` | `plugin_api.py:278-280` |
| POST `/stop/execute` | `Actions.stop_execute(body)` | `plugin_api.py:283-285` |

### 2.2 Routes the Hermes backend does not expose yet

These routes exist in shelf-core's HTTP table (`http.py:197-222`) but are absent from
`plugin_api.py`:

| Route | shelf-core handler | What to add in `plugin_api.py` |
|---|---|---|
| GET `/history` (all history) | `Poller.history_all()` via `_h_history_all` (`http.py:140-141`) | One `@router.get("/history")` calling `runtime()[2].history_all()`. |
| GET `/sessions/{name}/history/{id}/rows` | `Poller.history_rows(name, tid)` via `_h_history_rows` (`http.py:134-137`) | One `@router.get(...)` calling `runtime()[2].history_rows(name, tid)`. |
| GET `/relays` | `Relays.list()` via `_h_relays` (`http.py:172-173`) | Needs the `Relays` class wired in `plugin_api.py`. |
| POST `/relays` | `Relays.create(body)` via `_h_relay_create` (`http.py:176-177`) | Same. |
| POST `/relays/{id}/end` | `Relays.end(rid, body)` via `_h_relay_end` (`http.py:180-181`) | Same. |
| POST `/relays/{id}/takeover` | `Relays.takeover(rid, body)` via `_h_relay_takeover` (`http.py:184-185`) | Same. |

### 2.3 Logic in `plugin_api.py` that duplicates shelf-core

| Concern | Hermes code | shelf-core code | How to remove the duplicate |
|---|---|---|---|
| Body size limit (`MAX_BODY_BYTES = 64 * 1024`) | `plugin_api.py:58` | `http.py:41` | Import the constant from `cao_shelf.http` or keep it (a single int is fine). |
| `?since` validation (ASCII digits, 1-12) | `plugin_api.py:147-153` | `http.py:102-108` | Same regex, same error. Keep both: the FastAPI version reads `request.query_params`, the stdlib version reads `urllib.parse.parse_qs`. The logic is 4 lines. |
| JSON body validation (content-type, parse, dict check) | `plugin_api.py:160-198` | `http.py:314-319` | Different frameworks (async streaming vs. `rfile.read`). No shared code possible. |
| Config update + ledger + wake | `plugin_api.py:232-237` | `http.py:123-127` | Identical sequence. Extract a `config_update(config, ledger, poller, body)` helper into shelf-core. |
| Error envelope mapping | `plugin_api.py:113-119` | `http.py:260-262` | Both map `ShelfError` to `{status, envelope()}`. The FastAPI version returns `JSONResponse`; the stdlib version calls `_send`. No duplication. |

**Conclusion.** The Hermes backend has almost no duplicated logic. The only candidate for
extraction is the config-update sequence (3 lines). The body checks differ because FastAPI is
async and the shelf-core HTTP server is sync.

### 2.4 shelf-core changes needed

| Change | Purpose | Kiro Crew behaviour preserved by |
|---|---|---|
| **A. Gateway interface.** Extract an abstract base from `GatewayClient` (`gateway.py:73-258`) with methods `available`, `create_slot`, `set_mode`, `post_message`, `delete_slot`, `slot_rows`. Keep the current class as `KiroCrewGateway(ChatGateway)`. Add `HermesGateway(ChatGateway)`. | `Relays` calls `GatewayClient` for chat operations. Hermes chats use `session.create` and `prompt.submit`, not Kiro Crew's `/api/chat/slots`. | Existing `test_cao_shelf_relays.py` and `test_cao_shelf_gateway.py` (both use the current `GatewayClient` unchanged, now named `KiroCrewGateway`). |
| **B. `ops_target_from_manifest` flexibility.** `relays.py:36` calls `ops_target_from_manifest(path)` which reads `app.json`. Hermes has no `app.json`. Add a fallback that accepts a plain string (the MCP server command) so the caller can pass it directly. | The relay agent prompt references `@cao-shelf:ops` tools. On Hermes the MCP server name differs. | No existing test references the new code path; add a unit test. |
| **C. Relay text constants stay in shelf-core.** `RISK` (`relays.py:87-93`), `RISK_DETAIL` (`relays.py:94-115`), `HANDSHAKE` (`relays.py:51-59`), `SETUP_TEMPLATE` (`relays.py:61-68`), `ENDED_TEMPLATE` (`relays.py:69-74`), `CHOICE_REPLIES` (`relays.py:120-128`). | Both hosts show identical text. | `test_cao_shelf_agent_prompt.py` checks the agent prompt against these constants word for word; it still passes. |
| **D. `Relays.__init__` accepts a `ChatGateway` (the interface from change A), not `GatewayClient`.** | Hermes passes its own gateway implementation. | Type-compatible. The existing tests inject the same object through the same interface. |

### 2.5 How the Kiro Crew HTTP route table relates to Hermes

The Kiro Crew backend is a single entry point: `kiro-crew/backend/server.py` calls
`cao_shelf.http.main()` (`server.py:28`), which builds an `App` (`http.py:46-90`) and starts
a `ThreadingHTTPServer` (`http.py:385-399`).

The Hermes backend is a FastAPI router (`plugin_api.py:55`) mounted by the Hermes plugin host at
`/api/plugins/cao-shelf/`. It wires the same shelf-core objects (`ConfigStore`, `Ledger`,
`Poller`, `Actions`) through `_build()` (`plugin_api.py:77-92`).

**Do not mount `cao_shelf.http` in FastAPI.** The two HTTP layers are fundamentally different:
shelf-core's `http.py` is a synchronous `BaseHTTPRequestHandler` with its own signature
verification, while FastAPI is ASGI. The Hermes adapter (`plugin_api.py`) is thin (285 lines)
and already delegates every business call to shelf-core. Adding relay routes requires about
30 lines of new route handlers in `plugin_api.py`, not an adapter layer.

---

## 3. Remote control on Hermes

### 3.1 The Kiro Crew guarantee

On Kiro Crew the relay agent (`agents/cao-remote-control.json`) has these hard restrictions,
all enforced in code by Kiro Crew's App sandbox:

| Restriction | Kiro Crew enforcement |
|---|---|
| **5 tools only** (4 `cao-ops-mcp` + `wait`) | `allowedTools` in agent JSON (line 13-18); Kiro Crew strips all others before the model sees them. |
| **14 ops tools disabled** | `disabledTools` in agent JSON (line 44-58); Kiro Crew strips them from the MCP server's list. |
| **No bash** | `toolsSettings.execute_bash.denyByDefault: true, allowedCommands: []` (line 27-30). |
| **No file writes** | `toolsSettings.fs_write.fallbackAction: deny, allowedPaths: []` (line 31-34). |
| **No user MCP servers** | `includeMcpJson: false` (line 25); only `mcpServers` declared in the agent JSON are loaded. |
| **Trust mode `normal`** | `GatewayClient.set_mode(slot, "normal")` (`gateway.py:217-225`); requires `sessionApproval` consent in dashboard. |
| **Network: loopback only** | `app.json` permissions: `"network": false` (line 23). |

### 3.2 The Hermes equivalent: a locked-down relay profile

Hermes has no per-agent `allowedTools` or `toolsSettings` sandbox. Tool restrictions are
profile-wide, applied at session creation time by `_load_enabled_toolsets()` and
`_load_disabled_toolsets()` in `tui_gateway/agent_factory.py:412-485`. This is enforced at
the gateway level: the model never sees restricted tools.

**Design: create a dedicated Hermes profile `cao-relay` with these constraints:**

| Constraint | How to enforce | Kiro Crew parity |
|---|---|---|
| **Only the 4 `cao-ops-mcp` tools** | Profile `config.yaml`: set `platform_toolsets.cli` to an empty list `[]` (explicitly saved empty = zero built-in tools, `agent_factory.py:457-458`). Declare only the `cao-ops-mcp-server` as the profile's sole MCP server. | Parity: the model sees only the 4 enabled ops tools. |
| **14 ops tools disabled** | Profile MCP server declaration: list the 14 tool names in `disabledTools` (gateway honours `gateway_disabled_tools` per connector, `tools/connectors/gateway/wire.py:362`). | Parity. |
| **No bash, no file writes** | `platform_toolsets.cli: []` removes all built-in tools (bash, fs_write, Read, etc.). The relay profile has no coding tools. | Parity. |
| **No user MCP servers** | The relay profile is created with no MCP servers except `cao-ops-mcp`. It does not inherit the default profile's servers. `--isolated-auth` on `hermes profile create` prevents login sharing. | Parity. |
| **No `wait` tool** | Hermes has no built-in `wait` tool like `@kirocrew-core/wait`. **[UNVERIFIED]** whether a simple MCP server that sleeps for N seconds can be added to the relay profile as a substitute. Without it the relay agent polls `get_terminal_status` without delays, consuming more model calls. | **Gap.** See section 8, open question 2. |

### 3.3 How a relay chat is created and bound

On Kiro Crew, `Relays._attach()` (`relays.py:538-628`) calls `GatewayClient.create_slot()`,
which POSTs to `/api/chat/slots` on the Kiro Crew gateway. The slot is a named chat on the
`cao-remote-control` agent.

On Hermes, the equivalent is:

1. The Hermes backend calls `HermesGateway.create_slot(name, title)`.
2. `HermesGateway` calls `session.create` (JSON-RPC, `tui_gateway/contracts/sessions.py:150-151`)
   with the `cao-relay` profile, an idempotency key, and a title.
3. The gateway creates a session on the locked-down profile. The session ID is the slot key.
4. `HermesGateway.set_mode(slot, "normal")` is a no-op on Hermes (there is no trust-mode gate).
   **Risk:** on Kiro Crew, `set_mode("normal")` requires `sessionApproval` consent in the
   dashboard. On Hermes there is no equivalent consent gate. The risk disclosure and
   `acknowledge_risk: true` in the API request are the only protection. See section 8, open
   question 3.
5. `HermesGateway.post_message(slot, text)` calls `prompt.submit`
   (`tui_gateway/contracts/prompt_voice.py:84-85`) with the setup text. The `_turn_author` internal
   field (line 52) may allow marking it as an app-authored turn. **[UNVERIFIED]** whether
   `_turn_author` is exposed to plugin code or only to internal gateway callers.
6. `HermesGateway.delete_slot(slot)` deletes the session.
7. `HermesGateway.slot_rows(slot)` reads the session's messages. **[UNVERIFIED]** whether
   Hermes exposes a REST endpoint to read a session's message rows (the equivalent of Kiro
   Crew's `GET /api/chat/slots/{slot}`). If not, the `HermesGateway` must use an internal
   gateway call or a WebSocket subscription.

### 3.4 The app-authored brief

The setup message (`relays.py:61-68`, `SETUP_TEMPLATE`) and the relay-ended message
(`relays.py:69-74`, `ENDED_TEMPLATE`) are posted as app-authored turns on Kiro Crew
(`gateway.py:227-233`, `turnActor: app`). The relay agent reads them but the user did not type
them.

On Hermes, `prompt.submit` with `_turn_author` set to an app identifier may achieve this.
**[UNVERIFIED].** If not, the backend posts them as regular user turns. The relay agent prompt
already says "This message was posted by the CAO Shelf app, not typed by the owner", so the
agent can still identify them. **Risk:** the model may count them toward context, and the user
sees them in the session history as their own messages.

### 3.5 How replies come back

On Kiro Crew, `Relays._watch()` periodically calls `GatewayClient.slot_rows()` to read the
chat's newest rows. It calls `analyse_rows()` (`relays.py:287-326`) to count not-relayed turns
and detect permission-pending state. This drives the `not_relayed` and `permission_pending`
fields on the shelf view.

On Hermes, `HermesGateway.slot_rows()` reads the relay session's messages. The same
`analyse_rows()` function processes them. **Requirement:** the row format from Hermes must
carry `role`, `content`, and a `meta.mid` field (or equivalent unique row ID) so
`analyse_rows` can track `judged_through`. **[UNVERIFIED]** whether Hermes session messages
include a stable row ID.

### 3.6 The full relay state machine on Hermes

The state machine in `Relays` (`relays.py:330-860`) is host-agnostic except for the
`GatewayClient` calls. With the `ChatGateway` interface (section 2.4, change A), the same
state machine runs on both hosts:

| State transition | shelf-core code | Hermes difference |
|---|---|---|
| **Attach** (`attaching` → `active`) | `relays.py:538-628`: create slot, post setup, set mode | `HermesGateway.create_slot` creates a session on the `cao-relay` profile. `set_mode` is a no-op. |
| **End relay** (`active` → `ended`) | `relays.py:677-698`: delete chat or post ended message | `HermesGateway.delete_slot` deletes the session, or `post_message` posts the ended text. |
| **Take over** | `relays.py:700-718`: new relay attaches, old ends | Same logic, different gateway. |
| **Orphaned** (session gone) | `relays.py:750, 762-769`: reconcile detects CAO `not_found` | Same: `Poller` reads CAO, `reconcile_views` fires. |
| **Needs reattach** (conductor changed) | `relays.py:756, 772-784`: reconcile detects `conductor_id` moved | Same. |
| **Chat gone** (slot deleted) | `relays.py:844-845`: watch thread detects `not_found` on slot read | On Hermes, the relay session may be deleted by the user outside the app. `HermesGateway.slot_rows` raises `not_found`. Same handling. |
| **Re-attach** (from `needs_reattach`) | The agent's job, not enforced in code (`relays.py:14-15`). | Same. |

### 3.7 The risk text

The relay risk text the user acknowledges must be `relays.RISK` (`relays.py:87-93`) and
`RISK_DETAIL` (`relays.py:94-115`) word for word.

Hermes-specific additions:

* **`RISK_DETAIL` paragraph 1 (kas backend):** does not apply to Hermes. Hermes has no "kas"
  backend. The paragraph must still be shown for completeness (the user may switch hosts), but a
  Hermes-specific note should say: "On Hermes, the relay profile has only the four CAO tools.
  Built-in tools (shell, files, web) are removed at the profile level."
* **`RISK_DETAIL` paragraph 2 (claude backend):** partially applies. The relay profile removes
  built-in tools, but a host plugin could still add an MCP server. The paragraph must be shown
  with a Hermes-specific note.
* **`RISK_DETAIL` paragraph 3 (host plugins):** applies as-is.

### 3.8 Guarantees that differ from Kiro Crew

| Guarantee | Kiro Crew | Hermes | Risk |
|---|---|---|---|
| **Tool allowlist enforced by host sandbox** | Yes (`allowedTools`, `disabledTools`, `toolsSettings` in agent JSON). | Profile-level only. No per-session override. If the user modifies the `cao-relay` profile config after install, the relay may gain tools. | Medium. Mitigate: the installer validates the profile config at install time; the backend checks the profile's tool count before attaching. |
| **`wait` tool** | `@kirocrew-core/wait` pauses the chat for 60-1800 s without a model call. | No built-in equivalent. **[UNVERIFIED]** | High. Without `wait`, the relay agent calls `get_terminal_status` in a tight loop, consuming model calls. See open question 2. |
| **`sessionApproval` consent gate** | Kiro Crew refuses `set_mode("normal")` without dashboard consent. | No equivalent. | Low. The API-level `acknowledge_risk: true` check (`relays.py:200-207`) still fires. The risk disclosure in the UI is the user's consent. |
| **`includeMcpJson: false`** | The user's `mcp.json` servers are excluded from the agent. | The relay profile has no MCP servers except `cao-ops-mcp`. But a Hermes host plugin can add servers to every profile. | Low-medium. Same risk exists on Kiro Crew (paragraph 3 of `RISK_DETAIL`). |
| **Network isolation (`"network": false`)** | Kiro Crew blocks outbound connections from the agent. | No network isolation on Hermes profiles. The `cao-ops-mcp-server` connects to CAO on loopback, but the relay session process itself is not sandboxed. | Low. The relay profile has no tools that make outbound connections (no `WebFetch`, no `shell`). |
| **App-authored turns** | `turnActor: app` marks setup/ended messages as not from the user. | **[UNVERIFIED]** whether Hermes supports this. If not, messages appear as user turns. | Low. The relay agent's prompt identifies them by their format. |

---

## 4. UI

### 4.1 Option A: Hermes `ui/` in React + TypeScript, built into `desktop/plugin.js`

The current Hermes desktop plugin (`desktop/plugin.js`, 681 lines) is plain JavaScript with
`jsx`/`jsxs` calls from `react/jsx-runtime`. It imports `@hermes/plugin-sdk` components
(`Badge`, `Button`, `Dialog`, `Input`, `StatusDot`, `Textarea`, etc.) and React hooks.

**How to reach Kiro Crew page features:**

| Feature | Implementation |
|---|---|
| History drawer | New component using `Dialog` or a details element. Calls GET `/sessions/{name}/history` and `.../history/{id}/rows`. |
| All history | New panel component. Calls GET `/history` (needs new backend route). |
| Settings panel | New component using `Dialog`, `Input`. Calls GET/PUT `/config`. |
| Tier toggles | Store in `localStorage('cao-shelf:tiers')`. Render toggle buttons per tier. |
| Nav badge | Use `Badge` from `@hermes/plugin-sdk` on the nav registration. **[UNVERIFIED]** whether the SDK supports dynamic badge updates on `SIDEBAR_NAV_AREA` items. If not, poll and re-register. |
| Stale dimming | CSS: `opacity: 0.66` on stale cards, `opacity: 1` on hover/focus. |
| Live region | `aria-live="polite"` div that announces NEEDS YOU entries. |
| Remote control | New `RelayDialog` and `RelayControls` components. `RelayDialog` shows `RISK` and `RISK_DETAIL` text from a new GET `/relays/risk` route (or hard-coded from shelf-core constants). |

**Cost:** approximately 400-500 new lines of JS in `desktop/plugin.js`, bringing it to
~1100-1200 lines. The file stays plain JS (no build step beyond what Hermes already does for
desktop plugins).

**Risk to Kiro Crew:** none. The Kiro Crew UI is unchanged.

### 4.2 Option B: shared host-neutral component set in `shelf-core/ui/`

Build a single React component library in `shelf-core/ui/` used by both hosts through a small
host adapter (API client, chat launcher, nav badge, theme).

**Cost:**

* Extract the 24 Kiro Crew `ui/src/` files into `shelf-core/ui/src/`.
* Write a Kiro Crew adapter that maps `@kirocrew/app-sdk` calls to the shared API.
* Write a Hermes adapter that maps `@hermes/plugin-sdk` calls to the shared API.
* Rebuild the Kiro Crew bundle from the shared source.
* Maintain two adapters and one shared codebase.

**Risk to Kiro Crew:** high. The Kiro Crew UI works today and has 14 e2e journey tests. Moving
it into a shared library changes every import, every test fixture and every build. A regression
in the shared code breaks both hosts. The two SDKs (`@kirocrew/app-sdk` and
`@hermes/plugin-sdk`) have different component sets, different theming, and different
lifecycle hooks.

### 4.3 Recommendation: Option A

Option A is cheaper and carries no risk to the working Kiro Crew App. The Hermes plugin stays
a single `plugin.js` file with no build step. The two hosts share all business logic through
shelf-core (Python), and each has its own thin UI layer that uses its native SDK. The UI code
is 1000-1200 lines per host, not worth the coupling cost of a shared library.

If the two UIs later diverge so little that the maintenance cost of two copies exceeds the
coupling cost, revisit Option B at that time. Today it is premature.

---

## 5. Install, trust, uninstall

### 5.1 `install.sh` for Hermes

A script `apps/cao-shelf/hermes/install.sh` with these steps:

1. **Find `hermes` on PATH.** Verify `hermes --version` succeeds. No minimum version yet
   (the plugin SDK is not versioned independently). **[UNVERIFIED]** whether `hermes --version`
   exists.
2. **Find `cao-ops-mcp-server` on PATH.** Resolve to absolute path. Exit 6 if missing.
3. **Validate `--cao-url`.** Same loopback check as the Kiro Crew installer
   (`cao.validate_cao_url`, `cao.py:48-84`). Default `http://127.0.0.1:9889`.
4. **Create the `cao-relay` profile** (for remote control).
   ```
   hermes profile create cao-relay --no-skills --isolated-auth
   ```
   Configure the profile:
   * Set `platform_toolsets.cli: []` (zero built-in tools).
   * Add `cao-ops-mcp-server` as the sole MCP server, with `CAO_API_HOST` and `CAO_API_PORT`
     from the CAO URL, and `disabledTools` for the 14 disabled ops tools.
   * **[UNVERIFIED]** whether `hermes profile create` accepts `--no-skills` and
     `--isolated-auth` flags on current Hermes.
5. **Link the plugin.**
   ```
   ln -sfn <abs-path>/apps/cao-shelf/hermes ~/.hermes/plugins/cao-shelf
   ```
6. **Link the desktop plugin.**
   ```
   mkdir -p ~/.hermes/desktop-plugins/cao-shelf
   ln -sfn <abs-path>/apps/cao-shelf/hermes/desktop/plugin.js \
           ~/.hermes/desktop-plugins/cao-shelf/plugin.js
   ```
7. **Enable the plugin.**
   ```
   hermes plugins enable cao-shelf
   ```
8. **Print next steps.** Tell the user to reload desktop plugins in the Hermes app
   (Ctrl+K → "Reload desktop plugins").

### 5.2 What the user must do by hand

* Open the Hermes desktop app and reload plugins after install.
* **[UNVERIFIED]** whether Hermes auto-detects new desktop plugins without a reload.

### 5.3 Uninstall

```
install.sh --uninstall [--purge-data]
```

1. `hermes plugins disable cao-shelf`
2. Remove symlinks: `~/.hermes/plugins/cao-shelf`, `~/.hermes/desktop-plugins/cao-shelf`
3. If `--purge-data`: remove `~/.hermes/plugin-data/cao-shelf/`
4. Optionally remove the `cao-relay` profile:
   `hermes profile delete cao-relay`

### 5.4 Flags

| Flag | Purpose |
|---|---|
| `--cao-url URL` | CAO address (env: `CAO_SHELF_CAO_URL`). Default `http://127.0.0.1:9889`. |
| `--relay-model ID` | Model for the relay profile (env: `CAO_SHELF_RELAY_MODEL`). |
| `--dry-run` | Print commands, run none. |
| `--uninstall` | Disable and remove. |
| `--purge-data` | With `--uninstall`: delete `plugin-data/cao-shelf/`. |

### 5.5 Exit codes

| Code | Meaning |
|---|---|
| 0 | Done |
| 2 | Usage error (hermes missing, shelf-core missing, bad cao_url, bad relay_model) |
| 5 | hermes command failed |
| 6 | `cao-ops-mcp-server` not found |

---

## 6. Tests and end-to-end

### 6.1 Unit tests

Extend `hermes/tests/test_hermes_api.py` with:

| New test area | What to test |
|---|---|
| **All-history route** | GET `/history` delegates to `Poller.history_all()`. |
| **History-rows route** | GET `/sessions/{name}/history/{id}/rows` delegates to `Poller.history_rows()`. |
| **Relay routes** | GET `/relays`, POST `/relays`, POST `/relays/{id}/end`, POST `/relays/{id}/takeover` delegate to `Relays` methods. Body validation, error envelopes. |
| **`HermesGateway` unit tests** | Each method: `create_slot`, `set_mode`, `post_message`, `delete_slot`, `slot_rows`. Mock the Hermes gateway HTTP/JSON-RPC layer. |
| **Relay profile validation** | The installer creates a profile with zero built-in tools and only the ops MCP server. A test checks the profile config after install. |

### 6.2 shelf-core tests (unchanged)

The existing shelf-core tests (`shelf-core/tests/`, 13 files) cover:

* Relay state machine: `test_cao_shelf_relays.py`
* Gateway calls: `test_cao_shelf_gateway.py`
* Contract compliance: `test_cao_shelf_contract.py`
* All other modules

These tests use injected `GatewayClient` instances. After change A (section 2.4), they inject
the same object through the `ChatGateway` interface. No test changes.

### 6.3 Page tests

Test the Hermes desktop plugin (`desktop/plugin.js`) with jsdom + React:

| Journey | What to test |
|---|---|
| Read shelf | Tier grouping, card structure, stale toggle |
| Ask | Message delivery status |
| Answer | Prompt tail, suggested buttons, re-check |
| Start | Profile list, form validation |
| Stop | Plan, acknowledge working, execute |
| History drawer | Open, closed helpers, rows |
| Settings | Open, change `cao_url`, validate |
| Tier toggles | Toggle, persist in localStorage |
| Relay dialog | Risk text matches `RISK` word for word, acknowledge checkbox |
| Relay controls | Badge, open chat, end relay |

### 6.4 End-to-end

An e2e check against a real Hermes in an isolated home, modelled on the Kiro Crew e2e rig
(`examples/ui/apps/cao-shelf/kiro-crew/e2e/rig/`).

**Rig setup:**

```
export HERMES_HOME=$TMPDIR/cao-shelf-e2e-hermes
export CAO_HOME_DIR=$TMPDIR/cao-shelf-e2e-cao
```

* Start a scratch CAO on a free port (the Kiro Crew rig's `cao.sh` pattern: own `CAO_HOME_DIR`,
  `mock_cli`, free port).
* Start the Hermes dashboard server in the isolated `HERMES_HOME` (not `~/.hermes`).
  **[UNVERIFIED]** whether `hermes webapp` or `hermes dashboard` accepts `HERMES_HOME` and
  `--port`. If not, start `plugin_api.py` directly with a test FastAPI app (the existing
  `test_hermes_api.py` does this with `TestClient`; the e2e version binds a real port).
* Install the CAO Shelf plugin into the isolated home.
* Seed test sessions with `seed_cao.py` (from the Kiro Crew rig, or a copy).

**Journeys** (map to Kiro Crew e2e journeys):

| Hermes journey | Kiro Crew equivalent |
|---|---|
| H1: Read shelf | J1: tiers, waiting helper, approve/deny buttons |
| H2: Ask conductor | J2: message, processing/completed/idle |
| H3: History drawer | J3: closed helpers, rows |
| H4: Start session | J5: dialog, profile, working directory |
| H5: Stop one | J6: plan, terminals, red button |
| H6: Cleanup stale | J7: 25 oldest, back-dated `last_active` |
| H7: CAO killed | J8: banner, dims, actions disabled |
| H8: Remote control | J9: relay setup, messaging, status checks, end relay |
| H9: Settings | (new) change `cao_url`, poll interval |

**Browser automation:** Playwright against the Hermes dashboard, if it serves the desktop
plugin page on an HTTP route. If the dashboard is Electron-only, test the backend routes
directly (the Kiro Crew rig's `dev_server.py` pattern) and test the page with jsdom.

**Safety:** the rig never touches `~/.hermes`. The `HERMES_HOME` is under `$TMPDIR` and is
removed after the run.

---

## 7. Phases

Small PRs in order. Each PR has its own checks.

| Phase | PR | Contents | Checks |
|---|---|---|---|
| **0** | shelf-core: gateway interface | Change A (section 2.4): extract `ChatGateway` from `GatewayClient`, rename to `KiroCrewGateway`. Change D: `Relays.__init__` accepts `ChatGateway`. | All existing shelf-core tests pass. Kiro Crew `make check` passes. |
| **1** | shelf-core: `ops_target` flexibility | Change B (section 2.4): `ops_target_from_manifest` accepts a plain string. | New unit test. Existing tests pass. |
| **2** | Hermes backend: missing routes | Add `/history`, `/sessions/{name}/history/{id}/rows` to `plugin_api.py`. | New route tests in `test_hermes_api.py`. |
| **3** | Hermes backend: relay routes | Implement `HermesGateway(ChatGateway)`. Add relay routes to `plugin_api.py`. Wire `Relays` in `_build()`. | New `HermesGateway` unit tests. New relay route tests. |
| **4** | Hermes UI: history, settings, toggles | Add History drawer, All history, Settings panel, Tier toggles, nav badge, stale dimming, live region to `plugin.js`. | Page tests (jsdom). |
| **5** | Hermes UI: remote control | Add `RelayDialog`, `RelayControls` to `plugin.js`. Risk text from shelf-core constants. | Page tests. Manual test on a real Hermes. |
| **6** | Hermes installer | `install.sh`: find hermes, find ops-mcp, create relay profile, link plugin, enable. Uninstall. | `shellcheck install.sh`. Install test on an isolated `HERMES_HOME`. |
| **7** | E2E rig and journeys | Isolated rig, seed data, Playwright or backend-only journeys H1-H9. | E2E suite green. |
| **8** | Docs | Update `examples/ui/apps/cao-shelf/hermes/README.md` to match the Kiro Crew README's depth. Update `docs/feature-map/` for the Hermes app. | README review. Feature-map entry matches new behaviour. |

---

## 8. Open questions

| # | Question | Context | Options |
|---|---|---|---|
| 1 | **How does `HermesGateway` create a session on a specific profile?** | `session.create` (`sessions.py:150`) takes a `profile` parameter. Is this accessible from a plugin's Python code, or only from the gateway's internal callers? | (a) The plugin calls the Hermes REST API (`POST /api/sessions`?) or JSON-RPC. (b) The plugin imports an internal gateway module. (c) The plugin shells out to `hermes session create --profile cao-relay`. |
| 2 | **Is there a `wait` tool on Hermes?** | The Kiro Crew relay agent uses `@kirocrew-core/wait` to pause for 60-1800 s without a model call. Without it the relay agent polls in a tight loop. | (a) Write a tiny MCP server (`cao-shelf-wait`) that sleeps for N seconds and add it to the relay profile. (b) Accept the higher model-call cost. (c) Find a Hermes built-in that pauses a session. |
| 3 | **Should the installer require an explicit consent step for remote control?** | On Kiro Crew, `sessionApproval: true` in `app.json` forces a dashboard consent. On Hermes there is no equivalent gate. | (a) The installer prints the risk text and requires `--accept-relay-risk` to create the relay profile. (b) The UI shows the risk on first relay creation and stores consent in `config.json`. (c) Both. |
| 4 | **Can `prompt.submit` mark a turn as app-authored?** | The `_turn_author` field (`prompt_voice.py:52`) is internal. If not exposed, setup and ended messages appear as user turns. | (a) Ask the Hermes team to expose `_turn_author` for plugins. (b) Accept that messages appear as user turns (the agent prompt already identifies them by format). |
| 5 | **Does `HermesGateway.slot_rows` have a REST endpoint?** | The Kiro Crew gateway has `GET /api/chat/slots/{slot}`. Hermes may expose session messages only through WebSocket. | (a) Use the Hermes REST API if it exists. (b) Use the WebSocket `events` stream. (c) Poll a REST endpoint for session history. |
| 6 | **Does the Hermes desktop plugin SDK support dynamic nav badges?** | The Kiro Crew App uses `useNavBadge()`. Hermes `@hermes/plugin-sdk` exports `Badge` but it is unknown whether a registered `SIDEBAR_NAV_AREA` item can carry a live badge. | (a) Test it. (b) If not supported, skip the badge or use a workaround (page title, notification). |
| 7 | **Can the e2e rig start a Hermes dashboard on Linux with `HERMES_HOME`?** | The Kiro Crew rig starts an isolated Kiro Crew. Hermes may require a desktop app (Electron) that cannot run headless on Linux CI. | (a) Start the dashboard (FastAPI) server directly, without the Electron shell. (b) Use the backend-only test pattern (the existing `test_hermes_api.py` TestClient approach, with a real CAO behind it). |
| 8 | **Does `hermes profile create` accept `--no-skills` and `--isolated-auth`?** | These flags appear in the profile command help. **[UNVERIFIED]** on the current Hermes version. | Verify on a test `HERMES_HOME` before writing the installer. |
