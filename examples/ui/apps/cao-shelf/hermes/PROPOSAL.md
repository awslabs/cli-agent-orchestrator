# Proposal: Hermes parity with the Kiro Crew CAO Shelf App

Status: design. No code has changed. Every Hermes claim cites a file and line, or the command
that confirmed it.

**Targets.** Hermes Agent v1.0.3 (confirmed: `hermes --version` → `v1.0.3+158.g851cb2d`).
CAO **2.5.4 and current main.** shelf-core **0.2.0** (`apps/cao-shelf/shelf-core/`).

**Companion files.** Kiro Crew design record:
[`examples/ui/apps/cao-shelf/kiro-crew/PROPOSAL.md`](../kiro-crew/PROPOSAL.md).
Shared API contract: [`shelf-core/api-contract.md`](../../../../../apps/cao-shelf/shelf-core/api-contract.md).
Schemas: [`shelf-core/schemas/`](../../../../../apps/cao-shelf/shelf-core/schemas/).

---

## 1. Feature inventory

| # | Feature | Kiro Crew file:line | Hermes file:line | Gap |
|---|---------|---------------------|------------------|-----|
| 1 | Shelf page (tiers, cards, counts) | `ui/src/App.tsx:67-296` | `desktop/plugin.js:67-191` | Hermes page lacks tier toggles, nav badge, live region, stale dimming. |
| 2 | Ask conductor | `ui/src/components/AskForm.tsx:1-82` | `desktop/plugin.js:202-216` | Parity. Both call `Actions.ask` (`cao_shelf/actions.py:285-314`). |
| 3 | Answer terminal | `ui/src/components/AnswerBox.tsx:1-201` | `desktop/plugin.js:309-483` | Parity. Both call `Actions.answer` (`actions.py:443-491`). |
| 4 | Start session | `ui/src/components/StartDialog.tsx:1-172` | `desktop/plugin.js:568-662` | Parity. No relay option on Hermes. |
| 5 | Stop / cleanup | `ui/src/components/StopDialog.tsx:1-156` | `desktop/plugin.js:485-566` | Parity. |
| 6 | History drawer | `ui/src/components/HistoryDrawer.tsx:1-86` | Backend route exists (`plugin_api.py:251-254`). No UI. | UI missing. |
| 7 | All history | `ui/src/components/AllHistory.tsx:1-47` | Backend route missing. shelf-core ready. | Route + UI missing. |
| 8 | Settings panel | `ui/src/components/Settings.tsx:1-86` | Backend routes exist (`plugin_api.py:226-242`). No UI. | UI missing. |
| 9 | Tier toggles | `ui/src/components/TierToggles.tsx:1-52` | Only a stale toggle (`plugin.js:86-87`). | Per-tier toggles missing. |
| 10 | Nav badge | `App.tsx:245-248`, `useNavBadge()` | Registered at `plugin.js:675-679`, no badge. | `SidebarNavContribution` has no badge field (see §4.5). |
| 11 | Stale dimming | `App.tsx:117-134` | Missing. | CSS + snapshot logic missing. |
| 12 | Remote control | `agents/cao-remote-control.json`, `relays.py:330-860`, `gateway.py:73-258`, `http.py:210-220` | Missing entirely. `plugin_api.py:48-53` imports neither `relays` nor `gateway`. | Largest gap. See §3. |
| 13 | Remote-control agent | `agents/cao-remote-control.json:6-11` (5 tools, bash/fs deny) | No agent. | A locked-down profile replaces it. See §3. |
| 14 | Relay risk disclosure | `relays.py:87-115` | Missing. | Same text, word for word. |
| 15 | Relay state machine | `relays.py:330-860` | Missing. | shelf-core owns the machine. See §2.4. |
| 16 | Proxy signature auth | `auth.py:77-127`, `http.py:279-302` | Hermes `auth_middleware` (`plugin_api.py:1-17` docstring). | No gap: host-provided auth. |
| 17 | Body checks | `http.py:283-319` | `plugin_api.py:156-198` | Parity. Same 64 KiB limit. |
| 18 | Manifest | `app.json` (25 lines) | `plugin.yaml` (5 lines), `manifest.json` (10 lines) | Different host mechanisms; no gap. |
| 19 | Installer | `install.sh` (531 lines) | Missing. Manual symlinks only. | See §5. |
| 20 | Uninstall | `install.sh --uninstall` | Manual. | See §5. |
| 21 | Unit tests | `kiro-crew/tests/` (8 files, 60+ tests) | `hermes/tests/` (2 files, 52 tests) | Missing relay, all-history, profile tests. |
| 22 | E2E tests | `kiro-crew/e2e/` (14 Playwright journeys) | Missing. | See §6. |
| 23 | Data files | `data/{config,ledger,relays}.json` | `plugin-data/cao-shelf/{config,ledger}.json` | `relays.json` follows relay work. |
| 24 | Live region | `App.tsx:239-244` | Missing. | Accessibility gap. |

---

## 2. shelf-core reuse

### 2.1 Routes Hermes already delegates to shelf-core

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

### 2.2 Routes to add

| Route | shelf-core handler | Lines to add |
|---|---|---|
| GET `/history` | `Poller.history_all()` (`http.py:140-141`) | ~3 |
| GET `/sessions/{name}/history/{id}/rows` | `Poller.history_rows()` (`http.py:134-137`) | ~3 |
| GET `/relays` | `Relays.list()` (`http.py:172-173`) | ~3 |
| POST `/relays` | `Relays.create(body)` (`http.py:176-177`) | ~4 |
| POST `/relays/{id}/end` | `Relays.end(rid, body)` (`http.py:180-181`) | ~4 |
| POST `/relays/{id}/takeover` | `Relays.takeover(rid, body)` (`http.py:184-185`) | ~4 |

### 2.3 Duplicated logic in `plugin_api.py`

The only candidate for extraction is the config-update sequence (`plugin_api.py:232-237` vs.
`http.py:123-127`): update config, set ledger flag, wake poller. Three lines. The body checks
differ because FastAPI is async (`plugin_api.py:160-198`) and the shelf-core HTTP server is
sync (`http.py:314-319`).

### 2.4 shelf-core changes

| Change | Purpose | Kiro Crew preserved by |
|---|---|---|
| **A. Gateway interface.** Extract `ChatGateway` base from `GatewayClient` (`gateway.py:73-258`): methods `available`, `create_slot`, `set_mode`, `post_message`, `delete_slot`, `slot_rows`. Current class becomes `KiroCrewGateway(ChatGateway)`. | `Relays` calls the gateway. Hermes uses the api_server REST API, not Kiro Crew's `/api/chat/slots`. | Existing `test_cao_shelf_relays.py` and `test_cao_shelf_gateway.py` inject the same object through the same interface. |
| **B. `ops_target` flexibility.** `relays.py:36` reads `app.json`. Hermes has no `app.json`. Accept a plain string. | On Hermes the MCP server address is set at profile creation, not in an `app.json`. | New unit test; no existing test touches this path. |
| **C. Text constants stay in shelf-core.** `RISK` (`relays.py:87-93`), `RISK_DETAIL` (`relays.py:94-115`), `HANDSHAKE` (`relays.py:51-59`), templates, `CHOICE_REPLIES` (`relays.py:120-128`). | Both hosts show identical text. | `test_cao_shelf_agent_prompt.py` checks these word for word. |
| **D. `Relays.__init__` accepts `ChatGateway`, not `GatewayClient`.** | Hermes passes `HermesGateway`. | Type-compatible; same test objects. |

### 2.5 Do not mount `cao_shelf.http` in FastAPI

The two HTTP layers differ fundamentally: `http.py` is a synchronous `BaseHTTPRequestHandler`
with its own signature verification; FastAPI is ASGI. The Hermes adapter (`plugin_api.py`,
285 lines) already delegates every business call to shelf-core. The relay routes add about
20 lines of route handlers.

---

## 3. Remote control on Hermes

### 3.1 The Kiro Crew guarantee

| Restriction | Kiro Crew enforcement |
|---|---|
| 5 tools only | `allowedTools` in `cao-remote-control.json:13-18`. |
| 14 ops tools disabled | `disabledTools` in `cao-remote-control.json:44-58`. |
| No bash | `toolsSettings.execute_bash.denyByDefault: true` (line 27-30). |
| No file writes | `toolsSettings.fs_write.fallbackAction: deny` (line 31-34). |
| No user MCP servers | `includeMcpJson: false` (line 25). |
| Trust mode `normal` | `GatewayClient.set_mode` (`gateway.py:217-225`), requires `sessionApproval`. |
| Loopback only | `app.json:23`: `"network": false`. |

### 3.2 The Hermes equivalent: a locked-down relay profile

Hermes restricts tools at the profile level, enforced at session creation time. The function
`_load_enabled_toolsets()` (`tui_gateway/agent_factory.py:412-463`) reads
`platform_toolsets.cli` from the profile's `config.yaml`. An explicitly saved empty list `[]`
is a fail-closed zero-tool state: the model sees no built-in tools
(`agent_factory.py:457-458`). `_select_tool_names()`
(`tools/toolsets.py:648-669`) assembles the final tool set. `agent.disabled_toolsets` subtracts
names last (`toolsets.py:665-667`).

Per-MCP-server tool filtering is enforced by `_make_tool_filter()` at
`tools/mcp/handlers.py:1201-1210`: the `tools.exclude` field on a server declaration is a
blacklist of exact names or fnmatch globs, applied before registration
(`handlers.py:1236-1249`).

A profile with `platform_toolsets.cli: []` and no MCP servers except one configured server
gives the model exactly that server's filtered tools. Plugin tools registered from the
default profile do not appear, because plugin tools are scoped to their registering profile
(`tools/registry.py:564-571`, `801-805`).

| Constraint | How to enforce | Evidence |
|---|---|---|
| Only 4 ops tools | `platform_toolsets.cli: []` (zero built-in tools). One MCP server: `cao-ops-mcp-server` with the 14 disabled tools in `tools.exclude`. | `agent_factory.py:457-458`, `mcp/handlers.py:1201-1249`. |
| No bash, files, web | `platform_toolsets.cli: []` removes all built-ins. | `toolsets.py:648-669`. |
| No user MCP servers | Relay profile created with `--isolated-auth --no-skills`. No other servers declared. | `hermes profile create --help` confirmed `--isolated-auth` and `--no-skills` flags. |
| Wait tool | The cao-shelf plugin registers its own `wait` tool via `PluginContext.register_tool()` (`plugins_context.py:302-307`). The tool's handler calls `time.sleep(seconds)`. `execution_timeout` on the `ToolEntry` (`tools/registry.py:168`) allows blocking for up to 1800 s. `deadline_floor` (`registry.py:176-179`) lets the tool declare its own floor. The wait tool is scoped to the relay profile (`registry.py:564-571`, `801-805`). | Plugin tools DO work in a zero-built-in profile: they are merged independently of `platform_toolsets`. |

### 3.3 How a relay session is created

The plugin backend (`plugin_api.py`) calls the Hermes api_server REST API on loopback.
The api_server listens on `127.0.0.1:8642` by default
(`gateway/platforms/api_server.py:171-172`), configurable via `platforms.api_server.port` in
`config.yaml` or env `API_SERVER_PORT` (`api_server.py:176-186`). Multi-profile support:
`/p/<profile>/` prefix routes to a named profile (`api_server.py:5`, `29-40`, `44-46`).

**Relay attach sequence:**

1. `HermesGateway.create_slot(name, title)` → `POST /p/cao-relay/api/sessions`
   (`api_server.py:1557`, `2568-2618`) with `{"title": title, "source": "cao-shelf-relay",
   "id": name}`. Returns the session ID as the slot key.
2. `HermesGateway.set_mode(slot, "normal")` → no-op. Hermes has no trust-mode gate. The
   `acknowledge_risk: true` check in the shelf-core API (`relays.py:200-207`) is the consent.
3. `HermesGateway.post_message(slot, text)` → `POST /p/cao-relay/api/sessions/{id}/chat`
   (`api_server.py:1564`, `2999-3045`) with `{"message": text}`. This call blocks until the
   agent's turn ends (up to 600 s). The setup message is not marked as app-authored: Hermes
   rejects `_turn_author` from external callers with error 4124
   (`tui_gateway/methods_prompt.py:886-888`). The relay agent prompt already identifies setup
   messages by their format (`relays.py:61-68`).
4. `HermesGateway.slot_rows(slot)` → `GET /p/cao-relay/api/sessions/{id}/messages`
   (`api_server.py:1561`, `2711-2714`). Returns transcript rows with `role`, `content`, and an
   `id` field usable as the row ID for `analyse_rows()`.
5. `HermesGateway.delete_slot(slot)` → `DELETE /p/cao-relay/api/sessions/{id}`
   (`api_server.py:2673`).

**Authentication.** The api_server requires a Bearer token (`API_SERVER_KEY`, configured in the
profile or env). The plugin backend reads this key from the relay profile's config. The
loopback connection never leaves the machine.

### 3.4 App-authored turns

Hermes rejects `_turn_author` from REST clients: the `prompt.submit` handler at
`methods_prompt.py:886-888` returns error 4124 ("turn author is stamped by the gateway, never
by a client"). Only in-process gateway code (bot relay handlers at
`tui_gateway/methods_bot_relay.py`) can set it.

**Consequence.** Setup and ended messages appear as user-authored turns in the relay session.
The relay agent identifies them by their fixed format text (`SETUP_TEMPLATE` at
`relays.py:61-68`, `ENDED_TEMPLATE` at `relays.py:69-74`). The model sees them as user turns,
which costs slightly more context but does not break the protocol.

### 3.5 Row reading and `analyse_rows()`

`GET /api/sessions/{id}/messages` (`api_server.py:2711-2714`) returns transcript rows. Each row
carries an `id` field (the message row ID). `analyse_rows()` (`relays.py:287-326`) uses
`meta.mid` for Kiro Crew rows; `HermesGateway.slot_rows()` maps the Hermes `id` field into
the same position so `analyse_rows` can track `judged_through`.

### 3.6 State machine

The state machine in `Relays` (`relays.py:330-860`) is host-agnostic except for the
`ChatGateway` calls. With change A (§2.4), every transition runs identically on both hosts.

| Transition | shelf-core code | Hermes difference |
|---|---|---|
| Attach (`attaching` → `active`) | `relays.py:538-628` | `HermesGateway.create_slot` calls `POST /p/cao-relay/api/sessions`. `set_mode` is a no-op. |
| End relay (`active` → `ended`) | `relays.py:677-698` | Same: delete session or post ended text. |
| Take over | `relays.py:700-718` | Same logic, different gateway. |
| Orphaned | `relays.py:762-769` | Same: poller detects CAO `not_found`. |
| Needs reattach | `relays.py:772-784` | Same: conductor ID changed. |
| Chat gone | `relays.py:844-845` | Same: `slot_rows` returns `not_found`. |

### 3.7 Risk text

Show `relays.RISK` (`relays.py:87-93`) and `RISK_DETAIL` (`relays.py:94-115`) word for word.
Add a Hermes-specific paragraph after the three `RISK_DETAIL` paragraphs: "On Hermes, the
relay runs on a dedicated profile (`cao-relay`) with zero built-in tools. Only the four CAO
tools reach the model. This profile has no shell, file, web or browser tools."

### 3.8 Guarantees that differ from Kiro Crew

| Guarantee | Kiro Crew | Hermes | Mitigation |
|---|---|---|---|
| Tool sandbox scope | Per-agent (`allowedTools`, `toolsSettings`). | Per-profile (`platform_toolsets.cli: []`, MCP `tools.exclude`). Enforced at `toolsets.py:648-669` and `mcp/handlers.py:1236-1249`. | Profile config is set by the installer and checked before each attach. A modified profile is detected. |
| `sessionApproval` consent | Kiro Crew dashboard gate. | None. | The `acknowledge_risk: true` check (`relays.py:200-207`) fires on every create. The UI shows the full risk disclosure. |
| App-authored turns | `turnActor: app` on setup/ended messages. | Not supported: Hermes error 4124 (`methods_prompt.py:886-888`). Messages appear as user turns. | The relay agent prompt identifies them by their format. No protocol break. |
| Network isolation | `"network": false` in `app.json`. | No network sandbox. | The relay profile has zero built-in tools. No `WebFetch`, no `shell`. The only outbound connection is `cao-ops-mcp-server` to CAO on loopback. |
| Nav badge (NEEDS YOU count) | `useNavBadge()` from `@kirocrew/app-sdk`. | Not possible: `SidebarNavContribution` (`apps/desktop/src/app/routes.ts:151-159`) has no `badge` field. Only the built-in Inbox item shows a badge (`chat/sidebar/nav-items.tsx:96-98`). | Show the count in the page header. The user sees it when they open the page. |

---

## 4. UI

### 4.1 Per-module classification of Kiro Crew `ui/src/`

| File | Lines | Host-neutral | Host-bound | Classification |
|------|-------|-------------|------------|----------------|
| `types.ts` | 395 | 395 | 0 | NEUTRAL: generated from schemas, no imports. |
| `format.ts` | 29 | 29 | 0 | NEUTRAL: pure date/age formatting functions. |
| `chat.ts` | 69 | 50 | 19 | MIXED: relay text is neutral; `useChatLauncher` import is host-bound. |
| `context.ts` | 24 | 24 | 0 | NEUTRAL: React context, state interface. |
| `styles.ts` | 178 | 178 | 0 | NEUTRAL: CSS string, uses only CSS variables. |
| `sdk.d.ts` | 86 | 0 | 86 | BOUND: `@kirocrew/app-sdk` type declarations. |
| `api.ts` | 110 | 0 | 110 | BOUND: wraps `useAppApi()` from `@kirocrew/app-sdk`. |
| `hooks/useShelf.ts` | 108 | 75 | 33 | MIXED: poll loop, backoff, visibility are neutral; SDK client is host-bound. |
| `components/AllHistory.tsx` | 46 | 37 | 9 | MIXED: data logic neutral, UI kit host-bound. |
| `components/AnswerBox.tsx` | 189 | 142 | 47 | MIXED: answer state machine neutral, UI host-bound. |
| `components/AskForm.tsx` | 81 | 61 | 20 | MIXED: message handling neutral, UI host-bound. |
| `components/Button.tsx` | 22 | 0 | 22 | BOUND: Kiro Crew `Btn` wrapper. |
| `components/Chip.tsx` | 40 | 34 | 6 | MIXED: `statusText()` neutral, `Badge` host-bound. |
| `components/HistoryDrawer.tsx` | 85 | 68 | 17 | MIXED. |
| `components/kit.tsx` | 27 | 0 | 27 | BOUND: host kit compatibility layer. |
| `components/RelayControls.tsx` | 125 | 88 | 37 | MIXED: relay state neutral, chat hook host-bound. |
| `components/RelayDialog.tsx` | 162 | 113 | 49 | MIXED: takeover logic neutral, Modal host-bound. |
| `components/Section.tsx` | 13 | 13 | 0 | NEUTRAL. |
| `components/SessionCard.tsx` | 165 | 124 | 41 | MIXED: display logic neutral, Card/Badge host-bound. |
| `components/Settings.tsx` | 85 | 68 | 17 | MIXED: form state neutral, Input host-bound. |
| `components/StartDialog.tsx` | 171 | 128 | 43 | MIXED: validation neutral, Modal/Select host-bound. |
| `components/StopDialog.tsx` | 155 | 116 | 39 | MIXED: outcome logic neutral, Modal host-bound. |
| `components/TierToggles.tsx` | 51 | 46 | 5 | MIXED: tier counting neutral, Button host-bound. |
| **TOTAL** | **2,665** | **1,789 (67%)** | **876 (33%)** | |

### 4.2 What moves to `shelf-core/ui/`

A shared package at `apps/cao-shelf/shelf-core/ui/` with no host SDK imports:

| Shared module | Source | Lines | Purpose |
|---|---|---|---|
| `types.ts` | `kiro-crew/ui/src/types.ts` | 395 | Generated TypeScript interfaces from `schemas/`. |
| `format.ts` | `kiro-crew/ui/src/format.ts` | 29 | `fmtAge()`, `ageSince()`, `hours()`. |
| `styles.css` | `kiro-crew/ui/src/styles.ts` | 178 | CSS stylesheet, host-agnostic CSS variables. |
| `chat.ts` | `kiro-crew/ui/src/chat.ts` (neutral part) | 50 | Relay explanation text, `SENTENCES` error map. |
| `context.ts` | `kiro-crew/ui/src/context.ts` | 24 | `ShelfCtx` interface and React context. |
| `logic/shelf.ts` | Extracted from `App.tsx`, `SessionCard.tsx`, `Chip.tsx` | ~80 | `caoProblem()`, `statusText()`, `tagVariant()`, tier logic. |
| `logic/answers.ts` | Extracted from `AnswerBox.tsx`, `AskForm.tsx` | ~70 | Answer state machine, delivery status mapping. |
| `logic/stops.ts` | Extracted from `StopDialog.tsx` | ~40 | Outcome mapping, working-session detection. |
| `logic/relays.ts` | Extracted from `RelayControls.tsx`, `RelayDialog.tsx` | ~50 | Relay state helpers, error text. |
| `hooks/useShelf.ts` | `kiro-crew/ui/src/hooks/useShelf.ts` (neutral part) | ~75 | Poll loop, backoff, visibility; takes `apiFn` adapter. |
| `Section.tsx` | `kiro-crew/ui/src/components/Section.tsx` | 13 | Fully portable, no host dependency. |
| **TOTAL** | | **~1,004** | |

### 4.3 What stays host-specific

Each host keeps ~600-700 lines:

* **API client adapter**: Kiro Crew wraps `useAppApi()`; Hermes wraps `pluginCtx.rest()`.
* **UI components**: `Button`, `Card`, `Modal`, `Dialog`, `Input`, `Select`, `Badge`, `Toggle`
  come from each host's SDK.
* **Navigation**: Kiro Crew uses `useNavBadge()`, `useChatLauncher()`. Hermes uses
  `ctx.register()` with `SIDEBAR_NAV_AREA` and `ROUTES_AREA`.
* **Top-level `App`**: wires components, context provider, host lifecycle.

### 4.4 How the Kiro Crew bundle stays equivalent

The shared package is imported by the Kiro Crew build (`ui/package.json` gains a local
`"shelf-core-ui": "file:../../shelf-core/ui"` dependency). The existing `ui/scripts/inputs_hash.py`
hashes all source files; moving code into a local dependency keeps those files in the hash
tree. `npm run build` produces the same `bundle/index.mjs`. The 14 e2e journey tests and
`bundle-drift` check (`Makefile`) run against the rebuilt bundle.

Risk: a change to a shared module can break the Kiro Crew bundle. Mitigation: `make check`
runs the Kiro Crew e2e and bundle-drift checks in CI on every PR that touches `shelf-core/ui/`.

### 4.5 Nav badge on Hermes

`SidebarNavContribution` (`apps/desktop/src/app/routes.ts:151-159`) accepts `codicon`, `label`,
`path` and `tier`. No `badge` or `count` field. The sidebar renderer at
`chat/sidebar/nav-items.tsx:96-98` only renders `InboxNavBadge` for the built-in Inbox item
and returns `null` for all others.

A nav badge is not possible today. Show the NEEDS YOU count in the page header instead (the
Hermes page already has a header area at `plugin.js:98-110`).

### 4.6 Bundle loading

The desktop plugin loader at `apps/desktop/src/contrib/runtime-loader.ts:334-371` rewrites
bare specifiers. Only `react`, `react/jsx-runtime`, `react/jsx-dev-runtime` and
`@hermes/plugin-sdk` are allowed (`runtime-loader.ts:345-350`). The SDK shims are installed as
globals at `apps/desktop/src/sdk/runtime.ts:26-39` and exposed through blob URLs
(`runtime.ts:41-56`, `61-70`). A pre-built ESM `plugin.js` with external imports for these
four specifiers loads correctly.

### 4.7 Recommendation

**Option C: shared host-neutral logic in `shelf-core/ui/`, host-specific UI in each host.**

| Part | Shared (shelf-core/ui/) | Per-host |
|------|-------------------------|----------|
| Lines | ~1,004 | ~600-700 each |
| Content | Types, format, CSS, relay/answer/stop/shelf logic, poll hook, context, Section | API adapter, SDK components, navigation, top-level App |

This follows the user's rule "utilise as much as from shelf-core". It shares 67% of the UI
code (1,004 of 1,789 neutral lines) without touching the Kiro Crew host-bound components.
The Kiro Crew bundle rebuilds from the same code path.

**Fallback.** If the shared package introduces a regression that the e2e tests catch, back out
the extraction and keep two copies: 1,789 duplicated lines across two hosts, with the shelf-core
Python backend still shared. The cost is ~1,000 lines of JS duplication.

---

## 5. Install, trust, uninstall

### 5.1 `install.sh` for Hermes

Confirmed by running `hermes profile create --help` and `hermes --version`:

1. **Find `hermes` on PATH.** `hermes --version` succeeds (confirmed: prints
   `Hermes Agent v1.0.3+158.g851cb2d`).
2. **Find `cao-ops-mcp-server` on PATH.** Resolve to absolute path. Exit 6 if missing.
3. **Validate `--cao-url`.** Same loopback check as Kiro Crew (`cao.validate_cao_url`,
   `cao.py:48-84`). Default `http://127.0.0.1:9889`.
4. **Create the `cao-relay` profile.**
   ```
   hermes profile create cao-relay --no-skills --isolated-auth
   ```
   Flags confirmed: `hermes profile create --help` shows `--no-skills` ("Create an empty profile
   with no bundled skills") and `--isolated-auth` ("Copy the logins once instead of sharing
   the default profile's").
   Then configure `~/.hermes/profiles/cao-relay/config.yaml`:
   * `platform_toolsets.cli: []`
   * `mcp_servers.cao-ops: {command: <abs-path>, args: [], env: {CAO_API_HOST, CAO_API_PORT},
     tools: {exclude: [<14 names>]}}`
5. **Link the plugin.** `ln -sfn ... ~/.hermes/plugins/cao-shelf`
6. **Link the desktop plugin.** `ln -sfn ... ~/.hermes/desktop-plugins/cao-shelf/plugin.js`
7. **Enable.** `hermes plugins enable cao-shelf`
8. **Print next steps.** Reload desktop plugins in the Hermes app (Ctrl+K → "Reload desktop
   plugins"). Desktop plugins do not auto-reload: the reconcile endpoint
   (`web_routers/desktop_plugins.py`) must be triggered by the user or on app launch.

### 5.2 Uninstall

```
install.sh --uninstall [--purge-data]
```
1. `hermes plugins disable cao-shelf`
2. Remove symlinks.
3. `hermes profile delete cao-relay`
4. If `--purge-data`: remove `~/.hermes/plugin-data/cao-shelf/`.

### 5.3 Flags

| Flag | Purpose |
|---|---|
| `--cao-url URL` | CAO address (env: `CAO_SHELF_CAO_URL`). Default `http://127.0.0.1:9889`. |
| `--relay-model ID` | Model for the relay profile (env: `CAO_SHELF_RELAY_MODEL`). |
| `--dry-run` | Print commands, run none. |
| `--uninstall` | Disable and remove. |
| `--purge-data` | With `--uninstall`: delete `plugin-data/cao-shelf/`. |

### 5.4 Exit codes

| Code | Meaning |
|---|---|
| 0 | Done |
| 2 | Usage (hermes missing, shelf-core missing, bad cao_url) |
| 5 | hermes command failed |
| 6 | `cao-ops-mcp-server` not found |

---

## 6. Tests and end-to-end

### 6.1 Unit tests

| New test area | What to test |
|---|---|
| All-history route | Delegates to `Poller.history_all()`. |
| History-rows route | Delegates to `Poller.history_rows()`. |
| Relay routes (6) | Each route delegates to `Relays`. Body validation, error envelopes. |
| `HermesGateway` | Each method: mock api_server, check URL, auth header, body, error mapping. |
| Wait tool | `register_tool` registers it. `execution_timeout` allows 1800 s. `deadline_floor` returns `seconds` argument. |
| Relay profile validation | Profile config has `platform_toolsets.cli: []` and one MCP server with the 14 excluded tools. |

### 6.2 shelf-core tests (unchanged)

Existing tests use injected `GatewayClient`. After change A they inject through `ChatGateway`.
No test file changes.

### 6.3 Page tests

jsdom + React tests for `desktop/plugin.js`. Same 10 journeys listed in the feature inventory.

### 6.4 End-to-end

Rig modelled on the Kiro Crew e2e rig. Confirmed by `hermes dashboard --help`:

```
export HERMES_HOME=$(mktemp -d)
```

`hermes dashboard` supports `--port PORT` (default 9119, `0` for auto) and `--host HOST`
(default `127.0.0.1`). Confirmed: `hermes dashboard --help` shows these flags.

The rig starts a scratch CAO and an isolated Hermes dashboard. `--skip-build` skips the web UI
build step for headless CI. Playwright loads the dashboard URL and navigates to `/cao-shelf`.

**Journeys:** H1-H9, mapping to Kiro Crew J1-J9 (see §1 table).

**Safety:** `HERMES_HOME` is under `$TMPDIR`. The rig never touches `~/.hermes`.

---

## 7. Phases

| Phase | PR | Contents | Checks |
|---|---|---|---|
| 0 | shelf-core: gateway interface | Changes A, D (§2.4). | Existing shelf-core + Kiro Crew tests pass. |
| 1 | shelf-core: `ops_target` + shared UI | Change B. Create `shelf-core/ui/` with extracted modules (§4.2). | New unit test. Kiro Crew `make check` (bundle-drift, e2e). |
| 2 | Hermes backend: missing routes | Add `/history`, history rows, relay routes to `plugin_api.py`. Wire `HermesGateway` and `Relays`. Register `wait` tool. | New route + gateway + wait-tool tests. |
| 3 | Hermes UI: parity | History drawer, All history, Settings, Tier toggles, stale dimming, live region, remote control dialog. Import shared modules from `shelf-core/ui/`. | Page tests (jsdom). |
| 4 | Hermes installer | `install.sh`: find hermes, create relay profile, link, enable, uninstall. | `shellcheck`. Install test on isolated `HERMES_HOME`. |
| 5 | E2E rig and journeys | Isolated rig, seed data, Playwright H1-H9. | E2E suite green. |
| 6 | Docs | Update README to match Kiro Crew depth. Update feature-map. | Review. |

---

## 8. Decisions for the user

These are product or risk choices, not fact questions.

| # | Decision | Recommendation | Trade-off |
|---|----------|----------------|-----------|
| 1 | **Consent step for remote control.** Kiro Crew requires `sessionApproval` in the dashboard. Hermes has no equivalent gate. Should the installer require `--accept-relay-risk`, or should the UI show the risk on first relay creation? | Both. The installer prints the risk and requires `--accept-relay-risk` to create the relay profile. The UI shows the risk again on each relay creation (`acknowledge_risk: true` in the API, `relays.py:200-207`). | Without a flag, a user who runs `install.sh` without reading creates a relay profile they did not intend. With both gates, the user sees the risk twice: once at install, once at first use. |
| 2 | **Relay model default.** Kiro Crew uses `"model": "auto"`. Should Hermes default to the same, or to a cheaper model (for example `claude-haiku-4.5`)? | Default to `auto`, with `--relay-model` override. This matches Kiro Crew. The user can pass `--relay-model claude-haiku-4.5` to save cost. | `auto` may cost more than necessary for a relay that only forwards messages. |
| 3 | **Show all three `RISK_DETAIL` paragraphs, or only the Hermes-applicable one?** The first paragraph is about the kas backend, which Hermes does not have. The second is about the claude backend. The third is about host plugins (applies to both). | Show all three, plus a Hermes-specific fourth paragraph (§3.7). The user may switch hosts; seeing all risks lets them compare. | Longer disclosure dialog. |
