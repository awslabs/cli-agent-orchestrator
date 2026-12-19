# Proposal: Hermes parity with the Kiro Crew CAO Shelf App

Status: design. Code changed so far: `ChatGateway` ABC extracted from `GatewayClient`
(change A, §2.4) and `Relays.__init__` takes `ChatGateway` (change D). Every Hermes
claim cites a file and line, or the command that confirmed it.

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
| 12 | Remote control | `agents/cao-remote-control.json`, `relays.py:330-939`, `gateway.py:80-318`, `http.py:210-220` | Missing entirely. `plugin_api.py:48-53` imports neither `relays` nor `gateway`. | Largest gap. Dashboard WebSocket transport (§3.2 Option W), not api_server REST. |
| 13 | Remote-control agent | `agents/cao-remote-control.json:6-11` (5 tools, bash/fs deny) | No agent. | A locked-down profile replaces it (§3.3). |
| 14 | Relay risk disclosure | `relays.py:87-115` | Missing. | Host-specific text: Kiro Crew keeps its `RISK`/`RISK_DETAIL`; Hermes gets its own `HERMES_RISK`/`HERMES_RISK_DETAIL` (§3.7). |
| 15 | Relay state machine | `relays.py:330-939` | Missing. | shelf-core owns the machine. See §2.4. |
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
| **A. Gateway interface.** Extract `ChatGateway` ABC from `GatewayClient` (`gateway.py`): methods `create_slot`, `set_mode`, `post_message`, `delete_slot`, `slot_rows`. `GatewayClient(ChatGateway)` stays the Kiro Crew implementation; `available()` stays on `GatewayClient` only (`Relays` never calls it). Hermes implements `HermesGateway(ChatGateway)` using the dashboard WebSocket (§3.2 Option W). | `Relays` calls the gateway through `ChatGateway`. Hermes drives the relay profile's gateway through the dashboard `/api/ws` (§3.2), not Kiro Crew's `/api/chat/slots`. | Existing `test_cao_shelf_relays.py` and `test_cao_shelf_gateway.py` inject the same object through the same interface. |
| **B. `ops_target` already accepts a plain string.** `Relays.__init__` takes `ops_target: Optional[str]` (`relays.py:340`). The Kiro Crew `app.json` read is in `ops_target_from_manifest()` (`relays.py:919`), called from `http.py:89` — outside `Relays`. Hermes passes the ops server address directly. `test_cao_shelf_relays.py:341` already tests this. No shelf-core change needed. | On Hermes the MCP server address comes from the profile's `config.yaml:mcp_servers`, not from an agent manifest. | Existing test covers it; no new test needed. |
| **C. Text constants stay in shelf-core.** `RISK` / `RISK_DETAIL` (`relays.py:87-115`) are the Kiro Crew text. Hermes gets its own `HERMES_RISK` / `HERMES_RISK_DETAIL` written from Hermes facts (§3.7, phase 5). `HANDSHAKE` (`relays.py:51-59`), templates, `CHOICE_REPLIES` (`relays.py:120-128`) are shared. | Each host shows its own risk text; protocol texts are shared. | `test_cao_shelf_agent_prompt.py` checks the shared texts word for word. |
| **D. `Relays.__init__` accepts `ChatGateway`, not `GatewayClient`.** | Hermes passes `HermesGateway`. | Type-compatible; same test objects. |
| **E. `START` gains optional `model`.** Add `"model": Field("str", nullable=True, max_len=128, pattern=MODEL_ID_PATTERN)` to `actions.py:203-211` and to `schemas/actions.schema.json:158-197`. `CaoWriter.create_session()` (`actions.py:139-162`) passes `model` as a query parameter to `POST /sessions`. CAO validates it with `_validate_model_id()` (`api/main.py:632-650`, regex `MODEL_ID_RE` at `constants.py:1282`) and records it on the terminal (`models/terminal.py:139`). | The Start dialog (shared UI, both hosts) exposes the field. The Hermes relay reads the conductor's model from CAO at attach time (§3.10). Kiro Crew's relay model is unchanged (§3.10.7). | New unit test. Kiro Crew Start dialog and e2e gain the field in phase 1. |
| **F. `startup()` and live rollback retry failed cleanup.** `Relays.startup()` (`relays.py:873-886`) currently drops every `attaching` record unconditionally, even when `delete_slot` fails. The live attach rollback (`relays.py:601-611`) does the same: when `delete_slot` fails during `_attach`, it logs a warning and removes the record. In both cases, if the gateway is down, the stored Hermes session becomes untracked. Fix: move the half-made record to a new `cleanup_pending` state instead of removing it. Both `startup()` and the live rollback call `delete_slot`; on success, the record is removed. On failure (`ShelfError`), the record stays in `cleanup_pending` and is retried on the next `check()` pass (alongside the existing slot and CAO checks). The watch thread picks it up and retries the delete until the gateway answers. `list()` hides `cleanup_pending` records (like it hides `attaching`). The live rollback still re-raises the original exception so the caller sees the attach failure. This is a shared shelf-core change — it also changes Kiro Crew's behaviour: a failed chat delete during attach or startup is kept and retried instead of silently forgotten. | On Hermes a half-made relay is a live gateway session that continues to consume resources if not deleted. On Kiro Crew it is a dangling chat. Both should be cleaned up. | Tests that must change: `test_start_up_pass_drops_half_made_relays_and_their_chats` (`test_cao_shelf_relays.py:568`) — Kiro Crew startup test via `RelayRig`; `test_startup_drops_record_when_delete_fails_today` (`test_cao_shelf_chat_gateway.py`) — characterisation test of today's drop-on-failure behaviour via `FakeChatGateway`. Both must assert the record stays in `cleanup_pending` when `delete_slot` fails and is retried on the next pass. New test: live attach rollback with failed delete → record stays `cleanup_pending` → restart → successful retry → no record. New test: startup with a gateway-down fake, verify record survives in `cleanup_pending`, then gateway-up, verify `check()` removes it. Phase 5 (the phase that changes `relays.py`). |

### 2.5 Do not mount `cao_shelf.http` in FastAPI

The two HTTP layers differ fundamentally: `http.py` is a synchronous `BaseHTTPRequestHandler`
with its own signature verification; FastAPI is ASGI. The Hermes adapter (`plugin_api.py`,
285 lines) already delegates every business call to shelf-core. The relay routes add about
20 lines of route handlers.

---

## 3. Remote control on Hermes

### 3.1 The Kiro Crew guarantee

The relay chat's restrictions depend on the Kiro Crew backend.

| Restriction | Kiro Crew enforcement | Backend scope |
|---|---|---|
| 4 CAO + 1 wait tool | `allowedTools` in `cao-remote-control.json:13-18`. | **kas backend only.** On the claude backend the chat also has the owner's Claude Code plugins, user-level MCP servers, and other Claude Code built-ins (Read, WebFetch, sub-agents, scheduled tasks, worktrees) (`relays.py:101-110`). |
| 14 ops tools disabled | `disabledTools` in `cao-remote-control.json:44-58`. | Both backends. |
| No bash | `toolsSettings.execute_bash.denyByDefault: true` (line 27-30). | Both backends; on the claude backend, if the Claude Code sandbox is enabled and `sandbox.autoAllowBashIfSandboxed` is true, sandboxed shell commands run despite this refusal (`relays.py:105-107`). |
| No file writes | `toolsSettings.fs_write.fallbackAction: deny` (line 31-34). | Both backends. |
| No user MCP servers | `includeMcpJson: false` (line 25). | **kas backend only.** On the claude backend, user MCP servers are reachable (`relays.py:102-103`). On both backends, a host plugin can add an MCP server to every agent (for example a credentials server) (`relays.py:111-114`). |
| Trust mode `normal` | `GatewayClient.set_mode` (`gateway.py:277-285`), requires `sessionApproval`. | Both backends. |
| Loopback only | `app.json:23`: `"network": false`. | Both backends. |

### 3.2 Transport choice: dashboard WebSocket, not the api_server

Four transports were evaluated. The dashboard WebSocket is the chosen transport.

**Option R (REST api_server) — rejected.** The api_server platform starts only when a usable
`API_SERVER_KEY` (≥16 characters) is configured (`gateway/config.py:653-662`,
`api_server.py:3836-3865`). It is OFF by default. The `/p/<profile>/` prefix routes to named
profiles (`api_server.py:3901-3905`), but every route is also registered unprefixed:

```
for method, path, handler in self._http_route_table():
    self._app.router.add_route(method, path, handler)
    self._app.router.add_route(method, f"/p/{{profile}}{path}", handler)
```
(`api_server.py:3903-3905`)

A request to `/v1/chat/completions`, `/api/sessions`, or `/v1/runs` WITHOUT a `/p/<profile>/`
prefix is dispatched to the **default profile** (`api_server.py:1-6`,
`api_server_profile_prefix.py:56-83`). The key is shared: `_expected_api_key()` at
`api_server.py:1387-1402` returns `self._api_key` (the launch profile's key) for the default
profile. Per-profile keys exist only for `/p/<profile>/` paths: a secondary profile fails
closed with 401 if it has no scoped `API_SERVER_KEY` (`api_server.py:1414-1424`).

Enabling the api_server so the CAO Shelf plugin can drive relay sessions therefore exposes
every endpoint on the default profile — `POST /v1/chat/completions` (tool execution),
`POST /api/sessions` (session creation), `POST /v1/runs` (agent runs) — to any process on the
machine that knows the key. The Kiro Crew App adds no equivalent local attack surface: its
proxy signature auth (`auth.py:77-127`) is per-request and never unlocks the host's own tools.

**Option I (in-process gateway calls) — insufficient.** `PluginContext` runs in the gateway
process and offers `inject_message()` (`plugins_context.py:433-440`) and `dispatch_tool()`
(`plugins_context.py:574-583`). However, `inject_message` queues into sessions of the
**plugin's own profile** (`plugins_injection.py:57-67`): the manager's immutable home is the
plugin's profile. It cannot create or manage sessions on a different profile (like
`cao-relay`). The plugin backend has no cross-profile session-create or prompt-submit API.
The state machine runs on the dashboard backend (§3.6) and must survive a closed page — the
backend Python process keeps the `Relays` poller alive, but it cannot drive the relay agent's
sessions through in-process calls alone.

**Option D (desktop SDK) — rejected.** The desktop plugin has
`host.requestProfile(route, method, params)` (`sdk/profile-request.ts:26-82`,
`sdk/index.ts:1262-1268`), which sends a JSON-RPC call to any served profile's gateway through
the live WebSocket. No api_server, no key on disk. But `host.requestProfile` runs in the
desktop page — when the page is closed, RPCs cannot reach the relay profile's gateway. The
shelf-core `ChatGateway` interface is synchronous: `Relays._attach` needs the slot key from
`create_slot` inline under `_op_lock`, and the watch thread calls `slot_rows` in-band. A
queued call cannot return a key or rows. Option D does not fit the interface.

**Option W (dashboard WebSocket) — chosen.** The dashboard web server
(`hermes_cli/web_server.py`) serves the gateway JSON-RPC at `/api/ws`
(`web_routers/chat_ws.py:669-741`). It runs in the same process that mounts the plugin's
`dashboard/plugin_api.py`. The connection accepts an internal credential
(`_close_unless_sidecar_allowed(ws, allow_internal=True, ...)`, line 671) or a session token
(`_ws_auth_reason`, `web_server_chat.py:204-367`). The internal credential is a
process-lifetime token (`dashboard_auth/ws_tickets.py:74-81`) that never reaches the browser
(`ws_tickets.py:7-10`). The identity carries `profile_scope: 'host'` (lines 707-710: "The
dashboard gate authorizes the whole host…so its socket may select any served sibling too"),
so a `?profile=cao-relay` query parameter selects the relay profile
(`web_server_session_relay.py:502-513`).

With `dashboard.sessions=gateway` (the default; `web_server_session_relay.py:11-12, 42-66`),
the relay routes each `/api/ws` socket to the target profile's gateway through a bidirectional
pipe (`web_server_session_relay.py:605-689`). Calls are synchronous request/response:
`prompt.submit` returns an `AdmissionReceipt` (`session_contract.py:54-62`) once the
   submission is admitted; `prompt.receipt` (`canonical.py:45-60`) with
   `include_result: true` polls until the admission reaches a terminal status and returns
   the turn result. The bidirectional pipe relays each RPC synchronously (line 667-680).
`SessionRelay` starts a keeper task at lifespan entry (`web_server_app.py:170-179`) and runs
for the entire lifetime of the `hermes serve` / `hermes dashboard` process, independent of
whether the desktop page is open.

**Prerequisite 1: gateway sessions mode.** `sessions_mode()`
(`web_server_session_relay.py:42-66`) returns `gateway` or `legacy`. When absent or null,
the default is `gateway` — EXCEPT on a Hermes Cloud host (`hosted_by_nous_cloud()` →
`legacy`). An explicit `off`/`false`/`no`/`0`, an unknown value, or an unreadable config
all resolve to `legacy`. In legacy mode `/api/ws` is served by the in-process legacy
dispatcher (`chat_ws.py:683-741`), which uses the `tui_gateway/methods_*` contract — a
different JSON-RPC contract that rejects `turn_author` (error 4124,
`methods_prompt.py:886-888`) and uses different method names. Supporting both contracts
doubles the test surface for no user benefit: legacy mode is a Cloud/migration fallback.
At startup, `HermesGateway.__init__` calls `sessions_mode()` and raises
`relay_host_unsupported` when the result is `legacy`: *"Remote control requires
dashboard.sessions=gateway (the default). The current mode is legacy."* The rest of the
page keeps working.

**Prerequisite 2: in-process plugin.** The credential is a process-lifetime token; only
code that runs inside the dashboard process can call `internal_ws_credential()`. A hosted
plugin process (`plugins.isolation: host`) sets `HERMES_PLUGIN_HOST_PROCESS=1`
(`plugin_host.py:179-180`); `isolation_mode()` (`plugin_isolation.py:107-117`) reads
that env var and returns `ISOLATION_IN_PROCESS` or `ISOLATION_HOST`. A callability
check on `internal_ws_credential()` alone is not sufficient: in a hosted process the
function may be importable but the token it mints is process-local and the dashboard
rejects it. At startup, `HermesGateway.__init__` checks `isolation_mode()` and refuses
when the result is not `ISOLATION_IN_PROCESS` (`plugin_isolation.py:36`). This covers
the hosted-process case and the secondary-profile case
(`web_server_plugin_profiles.py:71-82`, which loads the plugin in a child process).
When the check fails it raises `relay_host_unsupported`: *"Remote control requires
the cao-shelf plugin to run in the launch profile's dashboard process
(plugins.isolation: in_process)."* The rest of the page (shelf, ask, answer, history,
settings) keeps working. The installer documents this requirement: cao-shelf must be
installed in the launch (default) profile with the default `in_process` isolation mode.

The plugin backend drives the relay through this WebSocket:

1. Connect to `ws://127.0.0.1:<port>/api/ws?profile=cao-relay&internal=<credential>`.
   The plugin's Python process already knows the port (the web server it runs inside) and
   the internal credential (`ws_tickets.py:74-81`). Each connection starts with an empty
   subscription map (`gateway/session_controls.py:198`).
1b. **Resume persisted relay sessions.** `prompt.submit` refuses an unsubscribed session
   with `permission_denied` (`session_controls.py:1003-1006`). `session.create` subscribes
   the new session internally (it calls `self.resume(ref, {})` at
   `session_controls.py:641`), but after a reconnect or a dashboard restart the backend
   must call `session.resume` for every persisted relay session (active, `needs_reattach`,
   and `cleanup_pending` records that hold a session id) before it posts or reads.
   Params: `CanonicalResumeParams` (`canonical_sessions.py:63-73`):
   `{session_id}`. Result: `CanonicalSnapshot` (`canonical_sessions.py:157-178`).
   Registered at `canonical_sessions.py:385`. If `session.resume` returns `not_found`, the
   session is gone — treat as chat gone (the existing `_check_slots` path). Other errors:
   retry on the next `check()` pass.
2. `session.create` → creates a session on the relay profile. Returns the session ID as the
   slot key. Synchronous.
3. `prompt.submit` → posts a message. Returns an `AdmissionReceipt`
   (`session_contract.py:54-62`) with `admission_id` and `status`. The receipt confirms
   admission, not a completed turn. Params: `CanonicalSubmitParams`
   (`canonical_sessions.py:257-286`). Result: `CanonicalSubmitResult`
   (`canonical_sessions.py:296-299`), which is `AdmissionStatus | CanonicalVoiceStopped`.
   Registered at `canonical_sessions.py:391`.
4. `prompt.receipt` → observes the admitted turn until it reaches a terminal status.
   Params: `PromptReceiptParams` (`canonical.py:45-48`): `{session_id, admission_id,
   include_result: true}`. Result: `PromptReceiptResult` (`canonical.py:51-56`): extends
   `AdmissionStatus` with `result` and `usage`. Registered at `canonical.py:59`.
5. `session.transcript` → reads transcript rows for `analyse_rows()`. Params:
   `StoredTranscriptParams` (`canonical_stored_reads.py:15-24`): `{session_id, cursor,
   limit, order}`. Result: `StoredTranscriptResult` (`canonical_stored_reads.py:39-58`):
   `{session_id, rows: StoredTranscriptRow[], next_cursor, reset}`. Registered at
   `canonical_stored_reads.py:61`.
6. `session.detach` → drops the WebSocket subscription only; the stored session stays.
   Params: `SessionDetachParams` (`canonical.py:390-393`): `{session_id,
   subscription_id, end_reason}`. Result: `SessionDetachResult` (`canonical.py:396-399`):
   `{session_id, subscription_id, detached}`. A stale `subscription_id` answers
   `detached=false`. Used to unsubscribe from events, NOT to delete the session.
7. `session.mutate operation=delete` → deletes the session and its data. Params:
   `SessionMutateParams` (`canonical.py:86-99`): `{session_id, request_id,
   expected_revision, operation: 'delete', payload: {}, expected_generation}`.
   `expected_generation` is required for delete
   (`persistence/sqlite/authority/_mutation.py:56`:
   `operation in {'delete', …} and expected_generation is None → invalid_params`).
   The store compares `expected_generation` with the row's `runtime_generation`
   (`persistence/sqlite/authority/_mutation.py:81`), which the snapshot exposes as
   `execution_generation` (`canonical_sessions.py:172`,
   `gateway/session_controls.py:1049`). The backend reads `expected_revision` and
   `expected_generation` from the creation snapshot (`CanonicalSnapshot.revision`,
   `.execution_generation`). The gateway calls
   `ending_run_on_delete()` (`session_mutations.py:322-324`) before the commit, then
   `emit_session_deleted()` and `collect_retired_media()` after. The fencing fields
   guard against a concurrent mutation — if the session changed since the backend last
   read it, the delete fails with a revision mismatch and the backend retries with a
   fresh read. Used to remove the relay session at relay end, at first-turn failure
   cleanup (§3.10.3), and at model-restore failure (§3.10.4).
8. `session.mutate operation=model` → restores the conductor's model (§3.10.4). Params:
   `SessionMutateParams` (`canonical.py:86-99`): `{session_id, request_id,
   expected_revision, operation: 'model', payload: {model: <conductor_model>},
   expected_generation}`. `expected_generation` is required for model
   (`persistence/sqlite/authority/_mutation.py:56`; also `session_mutations.py:176`:
   `operation in _POLICY → expected_generation required`). The backend reads both
   fencing fields from the last snapshot (`CanonicalSnapshot.revision`,
   `.execution_generation`). Result: `SessionMutateResult` (`canonical.py:102-109`).
9. `session.info` → reads the relay session's current model for switch detection
   (§3.10.4). Params: `CanonicalSessionInfoParams` (`canonical.py:159-160`):
   `{session_id}`. Result: `CanonicalSessionInfo` (`canonical.py:198-231`), which
   includes `model: str | None` (line 202). Registered at `canonical.py:233`.

**Exposure.** No new listener, no new key. The dashboard gate the plugin already runs behind
protects the WebSocket. The internal credential authenticates as `server-internal`
(`ws_tickets.py:28-29`), not as a user. The relay profile's gateway enforces its own tool lock
(§3.3). The only new surface is the WebSocket connection from the plugin backend to itself,
on the same loopback port the plugin's REST routes already use.

The plugin's Python code already runs in the same process as the credential
(`internal_ws_credential()` at `ws_tickets.py:74-81`; upgrade auth at
`web_server_chat.py:273-294`, called by the server itself at `web_server_chat.py:621-623`).
It gains nothing it could not already do — the credential grants the same rights the plugin
backend already has by being in-process. The credential never leaves the process: the plugin
must not log it, store it on disk, or return it over REST. A contract test (phase 5) greps
the plugin's source for the credential variable name and asserts it appears only in the
adapter import and the WebSocket connect call, never in a `log.*`, `json.dumps`, file write,
or HTTP response body.

**Coupling risk.** `internal_ws_credential()`, `consume_internal_credential()`, and
`_ws_auth_reason` (`web_server_chat.py:204-367`) are the three private Hermes names the
adapter imports. The `?internal=` upgrade-auth query parameter (`web_server_chat.py:288-298`)
is the protocol detail that carries the credential on the WebSocket URL. None of these are
part of the plugin SDK. The docstring says the credential is "only passed to a spawned child
via its environment" (`ws_tickets.py:76`). A Hermes update can rename or remove them. Read at
Hermes commit `851cb2d820`.

Mitigation: one adapter module (`hermes_gateway_adapter.py`) owns every internal import. At
startup it checks the three names it needs (`internal_ws_credential`,
`consume_internal_credential`, `_ws_auth_reason`). A contract test imports the adapter in an
isolated process and asserts the names resolve. When any name is missing (import fails or
attribute absent), `HermesGateway.create_slot` and every other method raise
`relay_host_unsupported` (a new `ShelfError` code). The relay card shows *"Remote control is
not available: this Hermes version does not expose the internal gateway API the plugin
needs."* The rest of the page (shelf, ask, answer, history, settings) keeps working. See §8
decision 5 for the upstream ask.

**Result.** The backend owns every relay call synchronously. `ChatGateway` stays synchronous.
The desktop page does not need to be open for any relay operation. The only event that still
needs the page open is the user chatting with the relay agent (§3.9): `host.openSession`
navigates the UI.

### 3.3 The Hermes equivalent: a locked-down relay profile

Hermes restricts tools at the profile level, enforced at session creation time. The function
`_load_enabled_toolsets()` (`tui_gateway/agent_factory.py:412-463`) reads
`platform_toolsets.cli` from the profile's `config.yaml`. An explicitly saved empty list `[]`
is a fail-closed zero-tool state: the model sees no built-in tools
(`agent_factory.py:452-459`, comment: "An explicitly saved list that resolves to nothing…is
an explicit zero-tool state, not 'no filter': fail closed with [] instead of None").
`_select_tool_names()` (`tools/toolsets.py:648-669`) assembles the final tool set.
`agent.disabled_toolsets` subtracts names last (`toolsets.py:665-667`).

Per-MCP-server tool filtering is enforced by `_make_tool_filter()` at
`tools/mcp/handlers.py:1201-1210`. Both `tools.include` (allowlist) and `tools.exclude`
(blocklist) accept exact names or fnmatch globs. When `tools.include` is set, only
matching tools are registered; `include` takes precedence over `exclude`
(`handlers.py:1236-1249`). The relay profile uses `tools.include` with the four allowed
tool names — an allowlist that stays correct if `cao-ops-mcp-server` adds tools later.

#### 3.3.1 What a fresh relay profile gets

`hermes profile create cao-relay --no-skills --isolated-auth` creates a fresh profile
(`profile_provision.py:225-310`). The provisioning flow:

1. **Core create.** `profiles.create_profile()` (`profiles.py:1341`) creates the directory
   under `~/.hermes/profiles/cao-relay/`.
2. **Bundled skills.** `seed_profile_skills()` runs, but `--no-skills` writes a
   `.no-bundled-skills` marker (`profiles.py:1354-1361`, `1460`). Only essential skills are
   seeded; the rest are skipped.
3. **Default plugins.** `ensure_defaults(homes=[path])` (`profile_provision.py:258-269`)
   installs catalog plugins marked `default: true` in the official/verified tier
   (`default_plugins.py:97-100`). These may include a **memory provider** and **platform
   plugins** (models, tools, hooks). Each default plugin that registers tools adds those tools
   to the profile's scope.

**This is the gap.** A fresh profile receives every default catalog plugin. If any default
plugin registers tools, those tools appear in the relay profile's model context even though
`platform_toolsets.cli: []` removes all built-in tools. Plugin tools are merged independently
of `platform_toolsets`: `register_tool()` (`plugins_context.py:302-345`) writes to the
profile's scoped slot in the registry (`registry.py:564-586`), and the merged tool set
(`registry.py:579: entries = {**self._tools, **self._scoped_tools[…]}`) includes them.

The installer must therefore:

1. **Disable every default plugin in the relay profile** except `cao-shelf`.
   The installer lists each default plugin by name in `plugins.disabled`, because
   `plugin_listed()` (`plugin_identity.py:71-76`) uses exact `entry in identity` matching —
   a `"*"` only matches a plugin literally named `*`, not a wildcard.
   Alternatively, `plugins.enabled: [cao-shelf]` with no `disabled` list may suffice if
   `gate_manifest()` (`plugins_discovery.py:317-321`) skips unlisted plugins for a profile
   that has an explicit `enabled` list. **This must be proven in phase 4** (§7, phase 4).

2. **Confirm the cao-shelf plugin registers exactly one tool (`wait`) in the relay profile.**
   The plugin's `register()` function must check whether it is running in the relay profile
   (by reading the profile name or a config flag) and register only the `wait` tool there,
   not the full dashboard tool set.

3. **Confirm that `memory.provider: none` removes memory tools.**
   `CORE_MEMORY_PROVIDER_SENTINELS` at `memory_provider.py:44` includes `"none"` as a
   sentinel that selects the **built-in** memory store, not "no memory". The built-in store
   may register its own tools (search, save). **This must be proven in phase 4** (§7, phase 4):
   run a relay profile with `memory.provider: none` and verify no memory tools appear.

4. **Confirm that bundled in-process plugins and default catalog plugins do not add tools.**
   A fresh profile receives default catalog plugins (`default_plugins.py:97-100`). Each
   default plugin that calls `register_tool()` adds tools to the profile's scope. The phase 4
   proof must enumerate every tool visible to the relay profile after provisioning.

#### 3.3.2 Tool lock enforcement

| Constraint | How to enforce | Evidence |
|---|---|---|
| Zero built-in tools | `platform_toolsets.cli: []` in relay profile config. | `agent_factory.py:452-459`. |
| Only 4 ops MCP tools | One MCP server: `cao-ops` with `tools.include: [send_session_message, get_terminal_status, read_session_output, get_session_info]`. An allowlist: only the four named tools are registered; a tool added to `cao-ops-mcp-server` later stays unavailable until the allowlist is updated. | `mcp/handlers.py:1201-1210` (`_make_tool_filter`): include wins over exclude. Phase 4 proof: start a session, assert the fifth ops tool is not visible. |
| No other MCP servers | Relay profile has no other server declarations in `config.yaml:mcp_servers`. `--isolated-auth` copies logins once instead of sharing (`profile_provision.py:71`, `536-559`), so no ambient MCP servers leak from the default profile. | Profile isolation by directory. |
| Only `cao-shelf` plugin | `plugins.enabled: [cao-shelf]` with each default plugin listed in `plugins.disabled`. | `plugin_identity.py:71-76` (exact match). Phase 4 proof: confirm `enabled`-only suffices or list each name. |
| Plugin registers only `wait` | The plugin's `register()` detects the relay profile and registers only the wait tool, not dashboard routes or other tools. | Design requirement (§3.3.1 step 2). |
| No memory tools | `memory.provider: none` in relay profile config. | Phase 4 proof: confirm this removes memory tools, not just selects the built-in store (`memory_provider.py:44`). |
| No bash, files, web | `platform_toolsets.cli: []` removes all built-ins. | `toolsets.py:648-669`. |

**Target tool list (model-visible names):** `mcp__cao_ops__send_session_message`,
`mcp__cao_ops__get_terminal_status`, `mcp__cao_ops__read_session_output`,
`mcp__cao_ops__get_session_info` (MCP tools prefixed by `mcp_prefixed_tool_name()`,
`tools/mcp/schema.py:182-188`; server `cao-ops` → `cao_ops`), plus `wait` (plugin tool,
keeps its registered name, `plugins_context.py:302-345`). Five tools total.

#### 3.3.3 Tool lock proof status

The tool lock was NOT proven by running Hermes. It is deferred to **phase 4** (§7), which
runs `PROOF` as a required test inside the isolated e2e rig built by phase 3 (§6.5).
The proof must:

1. Create a relay profile with the installer inside a desktop-rig-isolated environment (§6.5).
2. Start a session on that profile and enumerate every tool the model sees.
3. Assert exactly five **model-visible** tool names: `mcp__cao_ops__send_session_message`,
   `mcp__cao_ops__get_terminal_status`, `mcp__cao_ops__read_session_output`,
   `mcp__cao_ops__get_session_info` (MCP tools are prefixed `mcp__<server>__<tool>` by
   `mcp_prefixed_tool_name()` at `tools/mcp/schema.py:182-188`; server name `cao-ops`
   sanitises to `cao_ops`), plus bare `wait` (plugin tools keep their registered name,
   `plugins_context.py:302-345`).
4. Assert that a sixth tool (e.g., an ops tool not in the `tools.include` allowlist) is
   NOT visible, to confirm the allowlist holds the boundary.
5. Confirm `plugins.disabled` behaviour: does `plugins.enabled: [cao-shelf]` alone suffice,
   or must each default plugin be listed by name? (`plugin_identity.py:71-76` uses exact
   matching, not glob.)
6. Confirm `memory.provider: none` removes memory tools, not just selects the built-in store
   (`memory_provider.py:44`: `"none"` is in `CORE_MEMORY_PROVIDER_SENTINELS`).
7. Enumerate bundled in-process plugins and default catalog plugins; confirm none add tools.

Setting `HERMES_HOME` to a temp dir does not fully isolate a process: profile enumeration
reads the platform default root (`profiles.py:293-303`, `hermes_constants.py:357-369`), and
without `HERMES_GATEWAY_LOCK_DIR` set to an isolated dir, the process discovers the live
gateway's lock file (`gateway/status.py:320-336`). See §6.5 for the isolation method required.

### 3.4 App-authored turns

#### 3.4.1 Kiro Crew vs Hermes: `turnActor` does not exist in Hermes

On Kiro Crew, `GatewayClient.post_message` posts via `/api/chat` and the platform writes
`turnActor: "app"` on the row (`gateway.py:288` comment, test fixture
`cao_shelf_support.py:665`). `_is_app_turn()` (`relays.py:248-250`) checks
`meta.get("turnActor") == "app"`.

On Hermes, `turnActor` does not exist. `session.transcript` returns
`StoredTranscriptRow` → `TranscriptMessage` (`common.py:171-189`), whose fields are:
`role`, `text`, `content`, `tool_call_id`, `timestamp`, `row_id`, `display_kind`,
`display_metadata`, `name`, `context`, `args`, `labels`, `reasoning`. No `turnActor`.

The canonical gateway does accept `turn_author` in `CanonicalSubmitParams`
(`canonical_sessions.py:281`; `session_controls.py:1010`), and `admit_cli_turn()`
(`session_cli_turn.py:25-33`) validates and commits it. But it stores the author only in
the admission row's `cli_turn_v1` field (`session_cli_turn.py:62`), never on the
transcript message row. Transcript rows do not surface `turn_author`.

#### 3.4.2 What the backend posts

Every backend-posted `prompt.submit` (setup, ended, model-restore notices) sets three
things:

1. **`display_kind: 'hidden'`** — an allowed submission field
   (`session_controls.py:1009`). `admit_display()` (`session_display.py:26-41`) commits it
   as `display_v1: {kind: 'hidden'}`. The persistence layer writes it to the user message
   row: `persist_user_display_kind` (`session_display.py:98`, `run_turn.py:206`,
   `run_turn_persistence.py:106`). The stored `StoredTranscriptRow` carries
   `display_kind: 'hidden'` (`common.py:183`). Semantic: "model-facing text no client may
   render as a user bubble" (`session_display.py:3-4`).

2. **Text starts with `[CAO-SHELF-NOTICE]`.** A fixed marker line at the start of every
   protocol turn. The model sees this text in the conversation context.

3. **`turn_author: {id: "app:cao-shelf", name: "cao-shelf", is_bot: true}`** — a valid
   `CanonicalTurnAuthor` (`canonical_sessions.py:241-244`: `id`, `name`, `is_bot`).
   `parse_turn_author()` (`turn_author.py:59-84`) requires `id` or `name` (line 75-76:
   returns `None` when both are `None`). The committed author is stored in the admission's
   `cli_turn_v1` (`session_cli_turn.py:62`), NOT on the transcript row. It serves as an
   audit record, not as row-level metadata.

#### 3.4.3 Annotation rule: both the hidden kind AND the marker

`display_kind: 'hidden'` alone does not mean "posted by CAO Shelf". Hermes also uses it
for Desktop goal control, inline-preview decisions, and first-run kickoffs
(`session_display.py:3-4`), and for on-screen-empty interruption placeholders
(`conversation_loop.py:342`; that row is `role: assistant`, so the user-role check
excludes it regardless). Onboarding sends `display_kind: 'hidden'` too
(`session_onboarding.py:98-99`), but onboarding creates its own chat through
`onboarding.start` (`session_onboarding.py:1-9`), never through the relay session, so its
hidden turns do not appear in the relay transcript.

**Rule.** `HermesGateway.slot_rows()` marks a row `meta.turnActor = "app"` only when ALL
THREE conditions hold:

1. `role == 'user'`
2. `display_kind == 'hidden'`
3. The row's text starts with the exact string `[CAO-SHELF-NOTICE]`

**Why the pair is trusted.**

- The owner typing in the Hermes chat composer cannot set `display_kind: 'hidden'`. The
  Desktop composer sends it only for goal-control/kickoff flows (`session_display.py:3-5`).
  A message the user types in the relay session's chat composer arrives through
  `openGatewayForProfile` (`sdk/index.ts:881`) with no `display_kind`.
- Hermes's own hidden user turns (goal control, kickoffs) do not carry the
  `[CAO-SHELF-NOTICE]` marker. They carry goal-specific text that the Desktop writes
  (`session_display.py:3-4`).
- Neither condition alone is sufficient: `display_kind: 'hidden'` without the marker is a
  Hermes platform turn; the marker without `hidden` is an owner message.

**Hidden row WITHOUT the marker in the relay chat.** If the owner makes a goal-control
turn in the relay session (through the Desktop's goal UI), the row has
`display_kind: 'hidden'` but no `[CAO-SHELF-NOTICE]`. `slot_rows()` does NOT annotate it
as an app turn. `_is_app_turn()` returns `False`. `_not_forwarded()` (`relays.py:270-272`)
then counts it as an owner turn that was not relayed. This is acceptable: the owner made
the turn in the relay chat, so it reached the relay agent directly — it does not need
forwarding, and `_not_forwarded` correctly reports it as "not relayed via
`send_session_message`". The watch cycle proceeds normally.

**Visible row WITH the marker.** If the owner types `[CAO-SHELF-NOTICE]` in the relay
chat composer, the row has no `display_kind: 'hidden'` (the composer does not set it).
`slot_rows()` does NOT annotate it as an app turn. The relay agent sees the text in the
conversation and the BACKEND NOTICES rule (§3.4.4) tells it not to forward. This is
harmless: the owner chose not to relay the message. (The marker is a protocol convention,
like the `[REMOTE-CONTROL]` tag, not a secret.)

**How `slot_rows()` works.** `slot_rows()` reads the transcript via `session.transcript`
(`canonical_stored_reads.py:61`). For each row that passes all three checks, it sets
`meta.turnActor = "app"` before returning the row to `analyse_rows()`. This makes
`_is_app_turn()` (`relays.py:248-250`) work the same way on both hosts: the check is
`meta.get("turnActor") == "app"` on both. The annotation is applied by the gateway
adapter, not by the transcript itself.

#### 3.4.4 Non-forwarding: the relay prompt rule

The model sees hidden user turns as plain text in the conversation context — `display_kind`
is row metadata, not part of the message body the model reads. The relay agent cannot read
row metadata. It reads the `[CAO-SHELF-NOTICE]` marker in the turn's body.

The backend handles setup and ended notices before the relay agent produces a response:
`_is_app_turn()` returns `True`, so `_not_forwarded()` returns `False` and the state
machine never counts them as owner turns. The agent's response to these notices is
discarded by the watch cycle (it is not forwarded). The BACKEND NOTICES prompt rule is a
secondary defence for any other maintenance notice the backend may post in the future —
it tells the agent not to relay or tool-call for such turns. It does not govern setup or
ended turns, which are handled by the state machine before the agent's reply matters.

The relay prompt template (§5.1 step 6) adds this rule after the UNTRUSTED TEXT paragraph:

> BACKEND NOTICES. A user message that starts with [CAO-SHELF-NOTICE] is a backend notice,
> not a message from the owner. Do not tag it, do not relay it, and do not call any tool
> for it. Reply with its text only.

The BACKEND NOTICES paragraph is a Hermes-only host part (`{backend_notices}` in the
template, §5.1 step 6). The Kiro Crew render leaves it empty because Kiro Crew's
`turnActor: "app"` already prevents forwarding at the platform level — the prompt rule
would be redundant there.

#### 3.4.5 Backend-posted turns inventory

All turns the backend posts into the relay session via `prompt.submit`:

| Turn | `display_kind` | `turn_author` | Text starts with |
|---|---|---|---|
| Setup message (at attach) | `hidden` | `{id: "app:cao-shelf", name: "cao-shelf", is_bot: true}` | `[CAO-SHELF-NOTICE]` |
| Ended message (at relay end) | `hidden` | same | `[CAO-SHELF-NOTICE]` |
| Model-restore notice (§3.10.4) | `hidden` | same | `[CAO-SHELF-NOTICE]` |

No other backend-posted turns exist. Each is covered by the three-condition check in
`slot_rows()` (for `_is_app_turn()`) and by the text marker in the relay prompt (for
non-forwarding).

Phase 5 tests:
1. **Hidden + marker → app turn.** Post a setup message via `prompt.submit` with
   `display_kind: 'hidden'`, `turn_author`, and text starting with `[CAO-SHELF-NOTICE]`.
   Read back the rows with `slot_rows()`. Verify the posted row has
   `display_kind: 'hidden'` on the `StoredTranscriptRow`, that `slot_rows()` annotated it
   with `meta.turnActor = "app"`, and that `_not_forwarded()` returns `False` for it.
2. **Hidden without marker → not app turn.** Post a `display_kind: 'hidden'` user turn
   whose text does NOT start with `[CAO-SHELF-NOTICE]` (simulates a goal-control turn).
   Verify `slot_rows()` does NOT annotate it with `meta.turnActor = "app"`.
   `_is_app_turn()` returns `False`. `_not_forwarded()` counts it as an owner turn that
   was not relayed; the watch cycle proceeds.
3. **Visible + marker → not app turn.** Post a user turn without `display_kind: 'hidden'`
   whose text starts with `[CAO-SHELF-NOTICE]` (simulates the owner typing the marker).
   Verify `slot_rows()` does NOT annotate it. The relay agent sees the BACKEND NOTICES
   prompt rule and does not forward it (no `send_session_message` call).
4. **Sequence.** Post setup, then the readiness reply (model's first response), then the
   first owner message. Verify `analyse_rows()` identifies: the setup as an app turn
   (not counted as an owner message), the readiness reply as an assistant turn, and the
   owner message as a user turn (counted as an owner message).
5. **Model-restore not forwarded.** Post a model-restore notice (hidden + marker). Verify
   the relay agent does not forward it to the conductor.

### 3.5 Row reading and `analyse_rows()`

The dashboard WebSocket RPC `session.transcript` (`canonical_stored_reads.py:61`) returns
`StoredTranscriptResult` with `rows: StoredTranscriptRow[]` (`canonical_stored_reads.py:27-36`).
Each `StoredTranscriptRow` extends `TranscriptMessage` (`common.py:171-189`) with `row_kind`
and optional `compacted_messages`.

`analyse_rows()` (`relays.py:287-326`) expects each row dict to have:

| Key | Used by | Source in `TranscriptMessage` |
|---|---|---|
| `role` | turn grouping, `_not_forwarded`, `_is_app_turn` | `role` (direct). Values: `"user"`, `"assistant"`, `"tool"`, `"permission"`. |
| `content` | `_not_forwarded` owner text, `_names_forward_tool` substring search | `text` when present, else `content`. On a tool row, `text` is the display string; `content` is the raw result JSON. `_names_forward_tool` (`relays.py:242-245`) does `json.dumps([row.get("content"), _meta_of(row)])` and searches for `FORWARD_TOOLS` substrings (`send_session_message`, `get_terminal_status`). |
| `meta.mid` | `_row_id`, `judged_through` tracking | `str(row_id)`. Hermes `row_id` is an int (`common.py:182`); convert to a string so `ROW_ID_RE` (`relays.py:130`) matches. |
| `meta.turnActor` | `_is_app_turn` | Annotated by `slot_rows()` per the three-condition rule (§3.4.3). Not a `TranscriptMessage` field. |
| `meta.resolved` | `permission_pending` check | `display_metadata.resolved` on permission rows, when present. |
| `meta` (tool name) | `_names_forward_tool` substring search | Hermes tool rows carry `name` (e.g., `mcp__cao_ops__send_session_message`) as a separate field (`common.py:185`), not inside `content`. `slot_rows()` copies `name` into `meta.name` so the `json.dumps` in `_names_forward_tool` includes it in the search blob. Without this, a forwarded turn whose tool row has `content: "ok"` and `name: mcp__cao_ops__send_session_message` would be missed and an owner turn incorrectly counted as not relayed. |

**`HermesGateway.slot_rows()` mapping rule.** For each `StoredTranscriptRow` / `TranscriptMessage`:

```python
mapped = {
    "role": row.role,
    "content": row.text if row.text is not None else (
        json.dumps(row.content) if row.content is not None else ""
    ),
    "meta": {},
}
if row.row_id is not None:
    mapped["meta"]["mid"] = str(row.row_id)
if row.name is not None:
    mapped["meta"]["name"] = row.name
if row.display_metadata and isinstance(row.display_metadata, dict):
    if "resolved" in row.display_metadata:
        mapped["meta"]["resolved"] = row.display_metadata["resolved"]
# Three-condition annotation (§3.4.3):
if (row.role == "user"
    and row.display_kind == "hidden"
    and isinstance(mapped["content"], str)
    and mapped["content"].startswith("[CAO-SHELF-NOTICE]")):
    mapped["meta"]["turnActor"] = "app"
```

Phase 5 tests with Hermes-shaped rows (in `test_hermes_gateway.py`):

1. **Forwarded turn not counted.** Build rows: owner `user` turn, then `tool` row with
   `name="mcp__cao_ops__send_session_message"` and `content="ok"`, then `assistant` reply.
   Map through `slot_rows()`. Run `analyse_rows()`. Assert `not_relayed == 0`: the tool
   row's `meta.name` contains `send_session_message`, so `_names_forward_tool` returns
   `True` and the turn is not counted.
2. **Unforwarded turn counted.** Build rows: owner `user` turn, then `assistant` reply
   with no tool row. Map through `slot_rows()`. Run `analyse_rows()`. Assert
   `not_relayed == 1`: no forward tool call, so the turn is counted.

### 3.6 State machine

The state machine in `Relays` (`relays.py:330-939`) is host-agnostic except for the
`ChatGateway` calls. With change A (§2.4), every transition runs identically on both hosts.

| Transition | shelf-core code | Hermes difference |
|---|---|---|
| Attach (`attaching` → `active`) | `relays.py:538-628` | `HermesGateway.create_slot` calls `session.create` via the dashboard WebSocket (§3.2 Option W). `set_mode` is a no-op. |
| End relay (`active` → `ended`) | `relays.py:677-698` | Same: delete session or post ended text. |
| Take over | `relays.py:700-718` | Same logic, different gateway. |
| Orphaned | `relays.py:762-769` | Same: poller detects CAO `not_found`. |
| Needs reattach | `relays.py:772-784` | Same: conductor ID changed. |
| Chat gone | `relays.py:844-845` | Same: `slot_rows` returns `not_found`. |

### 3.7 Risk text

Risk text is host-specific. shelf-core keeps one `RISK` and one `RISK_DETAIL` per host.

**Kiro Crew.** The existing `relays.RISK` (`relays.py:87-93`) and `RISK_DETAIL`
(`relays.py:94-115`) stay byte-for-byte the same. They name both backends (kas, claude) and
host-added servers.

**Hermes.** A separate `HERMES_RISK` and `HERMES_RISK_DETAIL`, written from Hermes facts
only. The Hermes text does not mention kas, claude backends, Kiro Crew's wait tool, or
`autoAllowBashIfSandboxed`. It describes the relay profile (`cao-relay`), its zero built-in
tools, the four CAO MCP tools, the `wait` tool from the cao-shelf plugin, and the fact that
default catalog plugins and memory providers are disabled (pending phase 4 proof). The text
is written in phase 5 alongside the relay routes and gateway implementation.

### 3.8 Guarantees that differ from Kiro Crew

| Guarantee | Kiro Crew | Hermes | Mitigation |
|---|---|---|---|
| Tool sandbox scope | Per-agent (`allowedTools`, `toolsSettings`). | Per-profile (`platform_toolsets.cli: []`, MCP `tools.include` allowlist of 4 raw tool names, `plugins.enabled: [cao-shelf]` with each default plugin listed by name in `plugins.disabled`). Enforced at `toolsets.py:648-669`, `mcp/handlers.py:1201-1210` (`_make_tool_filter`: include wins over exclude), and `web_server_plugin_profiles.py:1-9`. A `"*"` in `plugins.disabled` only matches a plugin literally named `*`, not a wildcard (`plugin_identity.py:71-76`); the installer must list each default plugin by its exact name (§3.3.1 step 1). | Profile config is set by the installer and checked before each attach. A modified profile is detected. |
| Default plugin tools | Not applicable (Kiro Crew agent config is self-contained). | A fresh profile receives default catalog plugins, which may register tools. | Installer sets `plugins.enabled: [cao-shelf]` and disables each default plugin by name (§3.3.1). Phase 4 proof confirms the tool list. |
| `sessionApproval` consent | Kiro Crew dashboard gate. | None. | Both: installer `--accept-relay-risk` AND UI `acknowledge_risk: true` on every create (`relays.py:200-207`). Decided in §8. |
| App-authored turns | `turnActor: app` on setup/ended messages. | `turnActor` does not exist in Hermes transcript rows (`common.py:171-189`). `HermesGateway.slot_rows()` annotates a row as `meta.turnActor = "app"` only when `role == 'user'` AND `display_kind == 'hidden'` AND the text starts with `[CAO-SHELF-NOTICE]` (§3.4.3). `display_kind: 'hidden'` alone is not sufficient: Hermes uses it for goal control, kickoffs, and interruption placeholders too. Non-forwarding: the `[CAO-SHELF-NOTICE]` text marker + BACKEND NOTICES rule in the relay prompt (§3.4.4). | Same `_is_app_turn()` check on both hosts after the three-condition annotation. |
| Network isolation | `"network": false` in `app.json`. | No network sandbox. | The relay profile has zero built-in tools. No `WebFetch`, no `shell`. The only outbound connection is `cao-ops-mcp-server` to CAO on loopback. |
| Nav badge (NEEDS YOU count) | `useNavBadge()` from `@kirocrew/app-sdk`. | Not possible: `SidebarNavContribution` (`apps/desktop/src/app/routes.ts:151-159`) has no `badge` field. Only the built-in Inbox item shows a badge (`chat/sidebar/nav-items.tsx:96-98`). | Show the count in the page header. The user sees it when they open the page. |
| Sessions mode | Not applicable (Kiro Crew has its own backend). | Requires `dashboard.sessions=gateway` (the default). In `legacy` mode (`sessions_mode()` at `web_server_session_relay.py:42-66`: Cloud host, explicit off, unknown value, or unreadable config), `/api/ws` serves the legacy `tui_gateway/methods_*` contract, which rejects `turn_author` and uses different method names. | Startup check raises `relay_host_unsupported` in legacy mode (§3.2 prerequisite 1). |
| Transport | In-process proxy signature auth (Kiro Crew App's own process). | Dashboard WebSocket (§3.2 Option W) — backend connects to its own process's `/api/ws` with the internal credential (`ws_tickets.py:74-81`). No new listener, no stored key. The credential is a private Hermes internal (read at commit `851cb2d820`); a Hermes update can remove it. | One adapter module owns the internal imports; missing names raise `relay_host_unsupported` and remote control is disabled while the rest of the page keeps working. Contract test checks the names resolve. See §3.2 and §8 decision 5. |
| Page-closed relay | Kiro Crew App runs its own process; relay survives a closed page. | The dashboard WebSocket runs for the lifetime of the `hermes serve` / `hermes dashboard` process, independent of the desktop page (`web_server_app.py:170-179`). All relay RPCs work with the page closed. Only the user chatting with the relay agent needs the page open (§3.9). | No queueing needed. The relay is fully operational whenever the dashboard process is running. |

### 3.9 How the user chats with the relay agent

In Kiro Crew, the user types into the relay chat in the Kiro Crew chat UI.

On Hermes, the desktop plugin opens the relay session in the Hermes chat UI:

```typescript
host.openSession(relaySessionId, {
  profile: 'cao-relay',
  workspaceMode: 'bots'
})
```
(`sdk/index.ts:767-838`)

`host.openSession` navigates without switching the app's chrome context
(`keepAllProfilesScope` defaults `true`, `sdk/index.ts:760-766`): the relay profile's
gateway is dialed in the background while the sidebar and REST endpoint stay on the launch
(default) profile. The user sees the relay agent's session in the main chat composer and types
there. Messages reach the relay profile's gateway through the WebSocket dialed by
`openGatewayForProfile` (`sdk/index.ts:881`).

### 3.10 Relay model: the CAO session defines it

The model the relay chat runs on is not a property of the relay profile or the installer. It
comes from the CAO session the relay attaches to. The relay never picks its own model.

#### 3.10.1 Start: the shared Start dialog adds an optional model field

Both hosts show the same Start dialog (shelf-core shared UI, §4.2). It gains an optional
**model** selector. When the user picks a model, shelf-core passes it to CAO as the `model`
query parameter of `POST /sessions` (`api/main.py:5021`). CAO validates the value with
`_validate_model_id()` (`api/main.py:632-650`, regex `MODEL_ID_RE =
r"^[A-Za-z0-9._:/-]+$"` at `constants.py:1282`, max 128 chars) and records it on the
terminal (`models/terminal.py:139`: `model: Optional[str]`). When the field is blank, the
conductor session uses the terminal agent's configured model — but a relay cannot attach to
a conductor that has no model (§3.10.2).

#### 3.10.2 Relay on Hermes: the conductor's model is required

At attach (and at re-attach after a conductor change), the backend reads the conductor
terminal's `model` from CAO (`GET /terminals/{id}` → `terminal.model`). If the field is
absent or empty, the backend refuses the attach with `relay_model_missing` (HTTP 409):
*"The conductor session has no model; start the session with a model."* No relay session is
created.

When the conductor has a model, the backend passes it to the Hermes relay session through
the dashboard WebSocket (§3.2 Option W): `session.create` (`canonical_sessions.py:384`)
with `CanonicalCreateParams` (`canonical_sessions.py:22-60`) including `model` (line 31)
and `provider` (line 32). Result: `CanonicalSnapshot`. On the shelf-core
side, `create_slot` gains an optional `model` parameter (interface evolution of change A,
§2.4). `Relays` reads the conductor's model from CAO and passes it to `create_slot`.

The canonical `session.create` path (`gateway/session_controls.py:577-641`) calls
`stage_local_session()` (`session_local.py:323`), which builds the session policy via
`build_policy()` and stores the model in `policy.model`. It does NOT call
`model_override_conflict()` — that guard exists only in the legacy
`tui_gateway/methods_session.py:229-344` path, which the canonical gateway never
invokes. The canonical path accepts any model string the client sends and defers
validation to the first turn.

Two outcomes at creation time:

1. **Model accepted.** The session is created. The model is stored in the frozen policy
   (`session_local.py:346-367`; `run_turn_prepare.py:285-293`: session model >
   channel > global config). The first turn will validate it against the provider.

2. **No model, no profile default.** `stage_local_session()` falls through to
   `_resolve_gateway_model()` (`session_local.py:367`). If the result is still `None`,
   the session is created with no model — but the first turn will fail because no
   provider can resolve an empty model. The backend pre-empts this: the
   `relay_model_missing` check (above) refuses the attach before `session.create` is
   called.

Since the canonical path performs no pre-creation model validation, the first turn is
the validation point. See §3.10.3 for what happens when the provider rejects the model.

**No-fallback policy.** `route_runtime(policy, frozen, model, key, *, fallback=True)`
(`session_worker_construct.py:155-193`) walks the session's fallback chain on an
`AuthError` unless `fallback=False`. A setup turn that succeeds on a fallback model
runs a different model from the conductor's. The relay profile prevents this:
`fallback_providers: []` in the profile's `config.yaml` (§5.1 step 5). An explicit
`[]` disables fallback regardless of inheritance (`fallback_config.py:243-244`:
`scoped_fallback_chain` returns `None` for declared `[]`). The frozen policy stores
this at session creation (`session_local.py:346-367`), and
`resolve_runtime_with_fallback` (`runtime_provider.py:1494`) finds an empty chain, so
the primary `AuthError` is re-raised without trying another provider.

On canonical gateway turns, `usage` contains only `{input_tokens, output_tokens,
total_tokens}` (`run_turn_runner.py:1233-1234`). `usage.runtime` is added only by
`_settle_api_runtime_lock` (`run_turn_runner.py:172-186`) when `api_runtime_locked()`
is not None, which is an api_server (REST) turn — not our path. So the backend
cannot verify the served model from the receipt. The guarantee is the profile-level
`fallback_providers: []` and the session model from `session.info`, which returns the
frozen policy model. Proving that the turn actually ran on that model (not a provider
alias or redirect) requires a phase 4 live run against a real provider. The phase 5
test verifies the config-level guarantee: configure a usable alternate provider
alongside a primary that rejects the model → `relay_setup_failed`, not silently
attached on the alternate.

#### 3.10.3 First-turn failure: provider rejects the model

The canonical `session.create` accepts any model string (§3.10.2). The provider validates
it at the first turn. If the model does not exist or the provider cannot serve it, the
turn fails.

The first turn is the setup message. The backend posts it through the dashboard WebSocket
(§3.2 Option W): `prompt.submit` (`canonical_sessions.py:391`) returns an
`AdmissionReceipt`; `prompt.receipt` (`canonical.py:59`) with `include_result: true`
observes the admission until it reaches a terminal status. If the provider returns HTTP
404, the error classifier maps it to `FailoverReason.model_not_found`
(`error_classifier.py:54,626`, `_status_404` at `:1409-1420`). The nonretryable
rejection path (`turn_recovery.py:1181-1183`) writes `failure_reason:
classified.reason.value` — the string `"model_not_found"` — into the turn result,
and `stamp_failure` (`turn_failure_copy.py:46-50`) persists it. The copy template
at `turn_failure_copy.py:234-237` supplies the user-visible text.

The backend polls `prompt.receipt` with `include_result: true` until the receipt
reaches `status == 'terminal'` (`gateway/session_controls.py:1058-1077`). When the
status is terminal and a result was saved, the reply carries `result` (the structured
turn result) and `usage` (`PromptReceiptResult`, `canonical.py:51-56`). The result
lives under the `result` key of the receipt response (`session_controls.py:1075`),
not at the top level. A failed turn has `result.failed == true`,
`result.failure_reason` (the machine-readable code), `result.failure_retryable`
(bool), and `result.error` (str) (`gateway/session_results.py:17-21`,
`agent/turn_failure_copy.py:46-50`).

**Setup receipt deadline.** The receipt poll has a total deadline of 120 seconds
(configurable via `apps.cao-shelf.setup_timeout_s`, default 120). `_attach` holds
`_op_lock` (`relays.py:548`) for the full duration of `create_slot`, `set_mode`, and
`post_message` — which on the Hermes gateway includes the receipt poll. While the
lock is held, `end()`, `takeover()`, and other `_op_lock`-guarded calls block. If the
deadline expires before the receipt reaches a terminal status:

1. The backend cancels the in-flight turn via `prompt.cancel` with
   `{session_id, admission_id}` (`PromptCancelParams`, `canonical.py:63-68`;
   `session_controls.py:1079-1101`). A started turn is interrupted; a queued one is
   withdrawn.
2. The backend deletes the relay session (the same cleanup sequence as §3.10.3).
3. The attach is refused with `relay_setup_failed` (HTTP 502), detail
   `{failure_reason: "setup_timeout", failure_retryable: true}`.

If the cancel or delete fails, the record stays as `cleanup_pending` (Change F,
§3.10.3) for startup retry.

Note: `bots/failure_reasons.py:106` maps the text `"model_not_found"` to a
separate constant `MODEL_UNAVAILABLE` (`"model_unavailable"`) for bot subprocess
turns. Relay setup turns run in-process via the canonical gateway, so the receipt
carries the classifier's own code `"model_not_found"`, not the bot reclassification.

When the status is terminal but no result is present (a full disk ended the turn
before settlement stored it, `session_controls.py:1066-1073`), the backend cannot
determine the failure reason. It treats this as `relay_setup_failed` (see below):
the result is absent, so it cannot be in MODEL_REJECTION_CODES.

**Cleanup sequence** (shared by both outcomes below). When the setup turn fails:

1. The backend deletes the relay session (`session.mutate operation=delete`, §3.2 step 7)
   with `request_id`, `expected_revision` (from `CanonicalSnapshot.revision`),
   `expected_generation` (from `.execution_generation`), and `payload: {}`. The fenced
   delete is retryable: a revision mismatch (concurrent
   mutation) triggers a fresh read and retry. After the delete, the backend detaches its
   subscription (`session.detach`, §3.2 step 6).
2. The backend removes the relay record from `_records` and saves — no state is left
   behind. This follows the attach-rollback rule (`relays.py:609-611`): any failure
   during the attach sequence deletes the record rather than leaving an `ended` record.

A failed setup turn never leaves an active relay.

**MODEL_REJECTION_CODES path.** The backend checks `result.failure_reason`. When
the reason is in the MODEL_REJECTION_CODES set — `{"model_not_found"}` (phase 5
must confirm whether other classifier codes such as `"model_entitlement"` also
belong) — the cleanup sequence runs and the backend returns
`relay_model_unavailable` (HTTP 409): *"The relay cannot run model <id>; the
provider rejected it at the first turn. Start the session with a model this
machine can serve."*

**Any other failed setup turn.** When `result.failure_reason` is NOT in
MODEL_REJECTION_CODES (e.g. `"unknown"` from a bare 404 without a known model
prefix — `error_classifier.py:1420`; or `"auth_permanent"`, `"rate_limit"`,
`"server_error"`, etc.), the same cleanup sequence runs and the backend returns
`relay_setup_failed` (HTTP 502): *"The relay's setup turn failed before the agent
produced any output. Reason: <result.failure_reason>."* The detail object carries
`failure_reason` (str, the classifier code) and `failure_retryable` (bool, from
the result). A missing result (terminal-no-result, above) also returns
`relay_setup_failed` with `failure_reason: "unknown"` and
`failure_retryable: false`.

This path costs one failed turn (zero tokens, no model output). The card shows the error.
Nothing is sent twice: the setup message is the only message posted, and it fails before
the agent produces any output.

#### 3.10.4 `/model` in the relay chat: no lock, detect and restore

Hermes has no session-level lock that prevents `/model` or `session.mutate operation=model`.

* `prepare_model()` (`gateway/session_mutation_model.py:53-161`) resolves the new model and
  commits the switch. No lock or flag check gates the entry.
* `_handle_model_command()` (`gateway/slash_commands_model.py:603-677`) dispatches `/model`.
  No per-session refuse guard exists.
* The API server's `require_model_lock` (`gateway/platforms/api_server.py:1865`) prevents
  runtime fallback during one turn. It does not prevent `/model` invocation.

**Detection.** At every check cycle the backend reads the relay session's current model
via `session.info` (`canonical.py:233`; result: `CanonicalSessionInfo.model`,
`canonical.py:202`). This is a state read, not a transcript scan: it returns the model
the session's next turn will run, regardless of whether the switch left a transcript row.
`session.info` reflects committed mutations including `session.mutate operation=model`
and `/model` slash-command switches (`slash_commands_model.py:603-677`). A switch with
no transcript change (e.g., the owner runs `/model` and the agent's cached response is
evicted before it replies) is still detected because the session state changed.

The backend compares the returned model to the conductor's model (read from CAO at
attach time and cached on the relay record). When they differ, the backend restores the
conductor's model.

**Action: restore the conductor's model.** The backend restores the conductor's model on
the relay session through the same RPC the switch used:

```
session.mutate  (dashboard WebSocket, §3.2 Option W)
  SessionMutateParams (canonical.py:86-99):
    session_id:          <relay session id>
    request_id:          <unique request id>
    expected_revision:   <CanonicalSnapshot.revision>
    expected_generation: <CanonicalSnapshot.execution_generation>
    operation:           'model'
    payload:             { model: <conductor_model> }
  SessionMutateResult (canonical.py:102-109):
    session_id, operation, revision
```
`_parse_model` (`persistence/authority/runtime.py:359-362`) accepts
`{model, provider, confirm, reasoning}`. The restore sends `{model}` (add `provider`
only if the backend knows it) and NEVER sends `confirm` — sending `confirm` would
silently authorise a model the owner has not seen.

`prepare_model()` (`session_mutation_model.py:53-161`) resolves the pick. Before the
commit, `_selection_guard_refusal()` (`session_mutation_model.py:350-384`) may return
`{status: 'confirmation_required', confirm_required: true, confirm: <sha256-token>,
target_model, target_provider, confirm_message, warnings}`. This happens when the target
model triggers a selection guard (e.g., a cost or capability threshold). The mutation is
NOT committed — only the exact `confirm` token in a follow-up call would apply it
(`session_mutations.py:292-296`).

**The backend MUST NOT confirm on the owner's behalf.** Sending the `confirm` token
would silently authorise a model the owner has not seen. Instead, the backend treats
`confirmation_required` as a refused restore: the relay ends with `end_reason:
relay_model_restore_failed`, and the card shows *"The relay model could not be restored:
the target model requires owner confirmation."* The relay session is deleted via
`session.mutate operation=delete` (§3.2 step 7). The notice is posted ONLY after a
committed and verified change — never when the mutation is pending or refused.

After a successful restore (the RPC returns a committed `SessionMutateResult`), the
backend verifies the change by reading `session.info` (§3.2 step 9) to confirm the
model matches the conductor's. Only then does it post a notice into the relay session
via `prompt.submit` with `display_kind: 'hidden'` and `turn_author: {id: "app:cao-shelf",
name: "cao-shelf", is_bot: true}` (§3.4.2). The text starts with `[CAO-SHELF-NOTICE]`.
The relay agent sees the text in the conversation context (hidden turns are model-facing,
`session_display.py:3-4`) and the BACKEND NOTICES rule in its prompt (§3.4.4) prevents
forwarding.

The card shows the restore text once: *"This relay runs the CAO session's model
<conductor_model>. The model was set back."*

**One restore per detected switch.** After a successful restore, the backend records the
`revision` from `SessionMutateResult`. On the next check cycle, `session.info` returns
the restored model, which matches the conductor's model. No further action is taken.
The backend never issues a second restore when the models already match.

**Restore failure.** If the `session.mutate operation=model` RPC fails (session busy,
gateway unreachable, model no longer available) or returns `confirmation_required`
(selection guard, see above), the backend ends the active relay: the relay record
transitions to `state: "ended"` with `end_reason: "relay_model_restore_failed"`,
and the card shows the error. (This differs from the §3.10.3 setup-failure path,
which removes the record entirely via the attach-rollback rule — a restore failure
acts on an already-active relay, so the record is kept as `ended`.) The relay session
is deleted via `session.mutate operation=delete` (§3.2 step 7) with revision fencing,
then the subscription is detached (`session.detach`, §3.2 step 6).

#### 3.10.5 Re-attach after a conductor change

A conductor change triggers `needs_reattach` (`relays.py:772-784`). `Relays` only marks
the relay `needs_reattach` with `end_reason = "conductor_changed"` — it does not end or
create anything. `takeover` refuses a `needs_reattach` relay (`relays.py:709`: requires
`state == "active"`). The UI shows *"conductor changed — press Remote control to start a
new relay"*. When the owner presses Remote control, `create()` calls `_attach` without
`replaces` (`relays.py:493-495`); only `takeover` passes `replaces` (`:717`). So the new
attach does NOT end the old `needs_reattach` record — both records coexist. The old record
stays `needs_reattach` with `end_reason = "conductor_changed"`. The standard `create` path
(§3.10.2) reads the **new** conductor's `model` from CAO. If the new model differs from
the old one, the new relay session runs the new model.

If the new conductor has no model, the create is refused with `relay_model_missing`
(§3.10.2). The old `needs_reattach` record stays.

#### 3.10.6 No `--relay-model` in `install.sh`

The installer has no `--relay-model` flag. The relay profile's own `model.default` is never
used for a relay attach. Every attach reads the conductor's model from CAO. If the
conductor has no model, the attach is refused — the profile default is never a fallback.

#### 3.10.7 Kiro Crew: unchanged

This design does not change Kiro Crew's relay model. The relay keeps its agent's model:
`"model": "auto"` in `agents/cao-remote-control.json`, the per-App pin
`apps.cao-shelf.model`, or the installer's `--relay-model` flag. `GatewayClient.create_slot`
(`gateway.py:263-275`) sends only `name`, `title`, `agent`, and `agent_kind` — it passes no
model to `/api/chat/slots`.

The shared Start dialog gains the model field (§4.2). On both hosts the value is passed to
CAO as the `model` query parameter of `POST /sessions` and recorded on the conductor
terminal. On Kiro Crew the conductor's model is recorded but the relay does not read it.

Whether Kiro Crew's relay should also take the conductor's model is an open question (§8,
decision 4).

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
| `App.tsx` | 295 | 160 | 135 | MIXED: tier logic, stale dimming, session filtering, `caoProblem()` are neutral; `useNavBadge`, `PageHeader`, `EmptyState`, `Skeleton`, `ErrorNotice` from `@kirocrew/app-sdk` are host-bound. |
| **TOTAL** | **2,711** | **1,949 (72%)** | **762 (28%)** | |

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
`"shelf-core-ui": "file:../../shelf-core/ui"` dependency). `npm run build` produces the same
`bundle/index.mjs`. The 14 e2e journey tests and `bundle-drift` check (`Makefile`) run against
the rebuilt bundle.

**`inputs_hash.py` must be extended in phase 1.** Today's `input_files()`
(`kiro-crew/ui/scripts/inputs_hash.py:39-46`) globs only `ui/src/**/*` (filtered by
`SOURCE_SUFFIXES`) plus four config files (`package.json`, `package-lock.json`,
`vite.config.ts`, `tsconfig.json`). It does not scan local dependencies: a change to a file
in `shelf-core/ui/` produces the same hash but a different bundle. Phase 1 must:

1. Add `shelf-core/ui/` sources to the hash by walking the local dependency's directory the
   same way `input_files()` walks `ui/src` (glob, filter by `SOURCE_SUFFIXES`, skip dot-parts).
2. Add a regression test: edit a `.ts` file under `shelf-core/ui/`, re-run `inputs_hash.py
   --check`, and assert exit code 1 (hash mismatch). This guards against a future extraction
   that moves sources out of `ui/src` without updating the hasher.
3. Verify that the `bundle-drift` Makefile target still passes: `make check` after the
   hasher change rebuilds the bundle and verifies the recorded hash matches.

Risk: a change to a shared module can break the Kiro Crew bundle. Mitigation: `make check`
runs `bundle-drift` (hash + rebuild + git-diff guard) and `check-ui` (typecheck, lint,
component tests) in CI. It does NOT run browser e2e journeys — those live in
`examples/ui/apps/cao-shelf/kiro-crew/` and need a running Kiro Crew instance. **Phase 1
must add a CI job** that runs the Kiro Crew browser e2e suite on PRs touching
`shelf-core/ui/`, using the existing example rig.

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

Design rule: reuse shelf-core for every rule, state machine, validation, error and text. It shares most of the
host-neutral UI code (~1,004 of 1,949 neutral lines) without touching the Kiro Crew
host-bound components. The Kiro Crew bundle rebuilds from the same code path.

**Fallback.** If the shared package introduces a regression that the e2e tests catch, back out
the extraction and keep two copies: ~1,949 duplicated neutral lines across two hosts, with
the shelf-core Python backend still shared. The cost is ~1,000 lines of JS duplication.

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
5. **Lock down the relay profile.** Write to `~/.hermes/profiles/cao-relay/config.yaml`:
   ```yaml
   platform_toolsets:
     cli: []
   fallback_providers: []   # §3.10.2: disable model fallback chain
   plugins:
     enabled: [cao-shelf]
     # Each default plugin listed by name; a wildcard "*" is NOT supported
     # (plugin_identity.py:71-76 uses exact matching). Phase 4 proof confirms
     # whether enabled-only suffices or disabled must list each name.
   memory:
     provider: none   # Phase 4 proof: confirm this removes memory tools
   mcp_servers:
     cao-ops:
       command: <abs-path-to-cao-ops-mcp-server>
       args: []
       env:
         CAO_API_HOST: "<host from validated --cao-url>"
         CAO_API_PORT: "<port from validated --cao-url>"
       tools:
         include:
           - send_session_message
           - get_terminal_status
           - read_session_output
           - get_session_info
   ```
   MCP servers are loaded from the `mcp_servers` key of the profile's `config.yaml`
   (`tools/mcp/transport.py:1499-1529`), NOT from a standalone `mcp.json`. The
   `tools.include` allowlist (`mcp/handlers.py:1201-1210`) registers only the four named
   tools; a tool added to `cao-ops-mcp-server` later stays unavailable. The `CAO_API_HOST`
   and `CAO_API_PORT` are derived from the validated `--cao-url` flag (step 3). This gives
   the relay profile exactly five model-visible tools (§3.3.2). No api_server config is
   needed: the dashboard WebSocket transport (§3.2 Option W) uses the existing loopback
   port.
6. **Install relay instructions.** Write the relay agent's system prompt to the relay
   profile's `config.yaml`:
   ```yaml
   agent:
     system_prompt: |
       <Hermes render of the relay instruction template>
   display:
     personality: ""
   ```
   Hermes resolves the system prompt through `resolve_ephemeral_system_prompt()`
   (`personality.py:118-124`). When `display.personality` names a known personality, that
   personality's prompt is returned **instead of** `agent.system_prompt`. The installer
   clears the field to prevent a personality from silently dropping the relay instructions.
   `_startup_system_prompt()` (`agent_factory.py:639-656`) prepends the result to the
   session's context.

   **One template, two renders.** The relay instruction text lives in one shelf-core
   template (`shelf-core/relay_prompt_template.py`, phase 5) with named host parts. Host
   parts in the current Kiro Crew `prompt` field (`cao-remote-control.json:5`, 12,600
   characters):

   | Part | Kiro Crew value | Hermes value |
   |---|---|---|
   | `{ops_tools}` | `get_terminal_status`, `send_session_message`, `read_session_output`, `get_session_info` (bare names; Kiro Crew agent config names tools with `@cao-shelf:ops/` prefix but the prompt uses bare names) | `mcp__cao_ops__get_terminal_status`, `mcp__cao_ops__send_session_message`, `mcp__cao_ops__read_session_output`, `mcp__cao_ops__get_session_info` (Hermes prefixes MCP tools with `mcp__<server>__<tool>`, `mcp/schema.py:182-188`) |
   | `{wait_tool}` | `Kiro Crew's wait tool (kirocrew-core)` | `the wait tool (cao-shelf plugin)` |
   | `{host_notices}` | The KIRO CREW NOTICES paragraph (messages that begin with "[Tool refusal" are notices from Kiro Crew) | Empty string (Hermes has no equivalent notice) |
   | `{backend_notices}` | Empty string (Kiro Crew's `turnActor: "app"` prevents forwarding at the platform level; the prompt rule is redundant) | The BACKEND NOTICES paragraph: "A user message that starts with [CAO-SHELF-NOTICE] is a backend notice…" (§3.4.4). Required on Hermes because transcript rows carry no `turnActor`. |
   | `{host_chat}` | `a Kiro Crew chat` (in HANDSHAKE text) | `a Hermes chat` |

   Everything else in the template is shared: the relay protocol, the step sequence, the
   HANDSHAKE text (minus the host name), the CHOICES rules, the UNTRUSTED TEXT rule, and
   the TAGS definitions. The Hermes MCP tool name rule is
   `mcp__<sanitize(server)>__<sanitize(tool)>` where `sanitize` replaces non-alphanumeric
   characters with `_` (`tools/mcp/schema.py:166,182-188`). The installer's
   `config.yaml:mcp_servers` names the server `cao-ops`, so the model sees
   `mcp__cao_ops__<tool>`. Plugin tools keep
   their registered name (`plugins_context.py:302-345`), so the wait tool is `wait`.

   The Kiro Crew render must be **byte-for-byte identical** to the current
   `cao-remote-control.json` `prompt` field. A unit test (`test_relay_prompt_template.py`,
   phase 5) renders the Kiro Crew variant, reads the agent file, and compares. The agent
   file does not change and cannot drift. The Hermes render is a separate test that checks
   the Hermes tool names and the absence of the Kiro Crew notices paragraph.

   **Profile integrity at attach.** The backend refuses a relay attach with
   `relay_profile_changed` (a new `ShelfError` code) when the relay profile has a
   non-empty `display.personality`, or its `agent.system_prompt` does not match the
   expected Hermes render. The card shows *"The relay profile's instructions have been
   changed. Re-run the installer."* The rest of the page keeps working.

   Phase 5 tests:
   - Render the Kiro Crew variant, compare byte-for-byte with the agent file's `prompt`.
   - Render the Hermes variant, assert it contains the Hermes MCP tool names and not the
     Kiro Crew host-specific text.
   - Start a session on the relay profile, verify the system prompt contains the Hermes
     render.
   - Set `display.personality` on the relay profile, attempt attach, assert
     `relay_profile_changed`.
   - Change `agent.system_prompt`, attempt attach, assert `relay_profile_changed`.
7. **Link the plugin into both homes.** User plugins are discovered per profile home
   (`plugins_discovery.py:187-206`: `user_dir = (user_home or get_hermes_home()) / "plugins"`).
   The relay profile's home is `~/.hermes/profiles/cao-relay/`, not `~/.hermes/`. The
   secondary-profile scanner (`web_server_plugin_profiles.py:71-82`) checks the profile's
   own `plugins/` first, then the default profile's. The installer must link the plugin
   into the relay profile's home too so the `wait` tool loads and the five-tool proof
   passes:
   ```
   ln -sfn ... ~/.hermes/plugins/cao-shelf
   ln -sfn ... ~/.hermes/profiles/cao-relay/plugins/cao-shelf
   ```
8. **Link the desktop plugin.** `ln -sfn ... ~/.hermes/desktop-plugins/cao-shelf/plugin.js`
9. **Enable.** `hermes plugins enable cao-shelf`
10. **Print next steps.** Reload desktop plugins in the Hermes app (Ctrl+K → "Reload desktop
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
| `--accept-relay-risk` | Required. The installer prints the relay risk and exits without it. |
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
| Startup prerequisites | `sessions_mode()` returns `legacy`: constructor raises `relay_host_unsupported` with the fixed sentence (§3.2 prerequisite 1). `sessions_mode()` returns `gateway`: constructor proceeds. `isolation_mode()` returns `ISOLATION_HOST` (hosted-process mock): raises `relay_host_unsupported` even though `internal_ws_credential()` is importable (§3.2 prerequisite 2). `isolation_mode()` returns `ISOLATION_IN_PROCESS`: constructor proceeds. |
| `HermesGateway` | Each method: mock dashboard WebSocket RPC (§3.2 Option W), check canonical method name and params (§3.2 step list), error mapping. `post_message` failure: mock `prompt.submit` returning an error or `prompt.receipt` returning a terminal receipt whose `result.failed == true` and `result.failure_reason` is set → `gateway_refused`. Conductor change during active relay: `Relays` marks relay `needs_reattach` with `end_reason = "conductor_changed"` (`relays.py:772-784`); `takeover` refuses it (requires `state == "active"`, line 709); the owner starts a fresh relay via `create`, which reads the new conductor's model. Verify `prompt.submit` sends `display_kind: 'hidden'`, `turn_author: {id: "app:cao-shelf", name: "cao-shelf", is_bot: true}`, and text starting with `[CAO-SHELF-NOTICE]` on protocol turns (§3.4.2). `slot_rows()` three-condition annotation (§3.4.3): hidden + marker → `meta.turnActor = "app"`; hidden without marker → NOT annotated; visible + marker → NOT annotated. `session.info` model read: mock returns changed model → triggers restore. |
| Wait tool | `register_tool` registers it. `execution_timeout` allows 1800 s. `deadline_floor` returns `seconds` argument. Plugin registers only `wait` in the relay profile, not dashboard tools. |
| Relay profile validation | Profile config has `platform_toolsets.cli: []`, `plugins.enabled: [cao-shelf]`, `memory.provider: none`, and one MCP server with `tools.include` allowlist of the 4 ops tool names. Phase 4 PROOF: enumerate every tool the model sees and assert exactly five (the 4 ops tools plus `wait`). Add a 5th ops tool to the MCP server and assert it stays unavailable. |
| Relay model (§3.10) | Attach with conductor model: `session.create` receives the model; assert relay record `state == 'active'` and `model == conductor_model`. Attach without model: `relay_model_missing` (409); assert relay record was never created (the `Relays.list()` result has no entry for this conductor, not just `slots == {}`). First-turn failure (provider rejects model): mock `prompt.receipt` returns `{status: 'terminal', result: {failed: true, failure_reason: 'model_not_found', failure_retryable: false, error: '…'}, usage: {}}` (`session_results.py:17-21`, `turn_failure_copy.py:46-50`); relay session deleted via `session.mutate operation=delete`; assert no relay record remains (`Relays.list()` has no entry for this session — the attach-rollback rule at `relays.py:609-611` removes the record after cleanup, it does not leave an `ended` record); `relay_model_unavailable` (409). First-turn failure (non-model reason): mock `prompt.receipt` returns `{status: 'terminal', result: {failed: true, failure_reason: 'unknown', failure_retryable: false, error: '…'}, usage: {}}`; same cleanup (session deleted, no record remains); `relay_setup_failed` (502) with `detail.failure_reason == 'unknown'` and `detail.failure_retryable == false`. Terminal receipt with no `result` (full-disk edge case, `session_controls.py:1066-1073`): `relay_setup_failed` (502) with `failure_reason: 'unknown'` — a missing result cannot be in MODEL_REJECTION_CODES, so the backend takes the non-model path. While cleanup is pending (between the failed first turn and the completed delete + detach), the record exists in `attaching` state and is hidden from `list()` — only `_records` shows it. `/model` switch in relay chat: `session.info` returns changed model, backend restores conductor's model via `session.mutate operation=model`, posts notice, card shows text once; second `session.info` returns conductor's model, no loop. Switch with no transcript change (agent evicted before reply): still detected via `session.info` model read. `confirmation_required` on restore: treated as refused (§3.10.4); assert relay record `end_reason == 'relay_model_restore_failed'`. Restore failure: relay ends with `relay_model_restore_failed`. Re-attach after conductor change: new relay session on the new model; assert old `needs_reattach` record stays (§3.10.5), new record active. Re-attach when new conductor has no model: `relay_model_missing` (409); assert old `needs_reattach` record stays, no new record created. No-fallback enforcement (§3.10.2): configure a usable alternate provider alongside a primary that rejects the model; assert `relay_setup_failed` — the turn must not silently succeed on the alternate. Served-model proof (phase 4 live run): `session.info` model matches the conductor's model after a successful setup turn on a real provider. Setup receipt never reaches terminal (deadline test): mock `prompt.receipt` returns `{status: 'started'}` indefinitely; after 120 s the backend calls `prompt.cancel`, deletes the session, and returns `relay_setup_failed` with `failure_reason: 'setup_timeout'`. |
| WebSocket reconnect + resume (§3.2 step 1b) | Attach a relay, end it (chat still exists, `ended_notice_pending`), drop the WebSocket connection (simulate restart by creating a new `HermesGateway` instance with a fresh connection). Before resume: `prompt.submit` on the old session id returns `permission_denied`. Call `session.resume` with `{session_id}` for the relay's session. After resume: the pending ended notice is delivered via `prompt.submit` → succeeds. `session.resume` returning `not_found`: treat as chat gone (`_check_slots` path). `session.resume` returning another error: retry on the next pass. |
| Relay instructions (§5.1 step 6) | Render Kiro Crew variant, compare byte-for-byte with `cao-remote-control.json` `prompt`. Render Hermes variant, assert Hermes MCP tool names and no Kiro Crew text. Start relay session, verify system prompt matches the Hermes render. Set `display.personality` on relay profile, attach, assert `relay_profile_changed`. Change `agent.system_prompt`, attach, assert `relay_profile_changed`. |

### 6.2 shelf-core tests (unchanged)

Existing tests use injected `GatewayClient`. After change A they inject through `ChatGateway`.
No test file changes.

### 6.3 Page tests

jsdom + React tests for `desktop/plugin.js`. Nine journeys matching the Hermes feature set
(the Kiro Crew e2e has 14 Playwright journeys; the page tests cover the common core):

1. Shelf page renders tiers with correct session counts.
2. Ask form sends question to `Actions.ask()`.
3. Answer terminal delivers answer through `Actions.answer()`.
4. Start dialog creates session via `Actions.start()`.
5. Stop dialog executes stop plan.
6. History drawer shows session history.
7. Settings panel reads and writes config.
8. Tier toggles show/hide sessions by tier.
9. Stale dimming greys out sessions older than the threshold.

### 6.4 End-to-end

Rig modelled on the Kiro Crew e2e rig, using the Hermes desktop rig isolation method.

#### 6.4.1 Why `HERMES_HOME` alone is not enough

Setting only `HERMES_HOME` to a temp dir does NOT isolate a process. Profile enumeration calls
`_get_profiles_root()` → `_get_default_hermes_home()` → `get_default_hermes_root()`
(`profiles.py:293-303`, `hermes_constants.py:357-369`). When HERMES_HOME points to a path
under `~/.hermes` (the platform default), the root stays `~/.hermes` and profiles are read
from `~/.hermes/profiles`. Even when HERMES_HOME points elsewhere, the gateway lock directory
defaults to `~/.local/state/hermes/gateway-locks/` (`gateway/status.py:320-336`), so an
isolated process discovers the live gateway's lock file and can connect to it.

Confirmed: `HERMES_HOME=<temp dir> hermes profile list` listed the user's live profiles
(`default`, `janet-remote`, both "running"), proving it connected to the live gateway.

### 6.5 Isolation method: the desktop rig

The Hermes desktop rig (`scripts/desktop_rig/`) provides full isolation by setting **seven**
environment variables, not one. `seed.py:34-41` creates per-process directories:

```python
def home_dirs(root: Path) -> dict[str, Path]:
    dirs = {"home": root / "home", "hermes_home": root / "home" / ".hermes",
            "xdg_config": root / "xdg", "xdg_state": root / "state",
            "xdg_runtime": root / "run", "locks": root / "locks"}
```

`isolated_env()` (`seed.py:44-51`) builds the env:

| Variable | Isolated value | What it prevents |
|---|---|---|
| `HOME` | `<root>/home` | Subprocess credential leaks. |
| `HERMES_HOME` | `<root>/home/.hermes` | Config and data isolation. |
| `XDG_CONFIG_HOME` | `<root>/xdg` | Config cache isolation. |
| `XDG_STATE_HOME` | `<root>/state` | Gateway PID discovery path isolation. |
| `XDG_RUNTIME_DIR` | `<root>/run` | Runtime socket isolation. |
| `HERMES_GATEWAY_LOCK_DIR` | `<root>/locks` | Prevents discovering the live gateway's lock file (`gateway/status.py:329-336`). |
| `HERMES_RUNTIME_DIR` | `<real runtime dir>` | Points to the real runtime so the fake home does not re-download node/uv/python (`seed.py:49`). Still an isolated env var — it overrides the computed default. |

`seed_home()` (`seed.py:54-55`) writes `config.yaml` with a fake model
provider that answers `done` to every turn (zero spend). `link_install_record()` (`seed.py:73-86`)
symlinks the tree's install record so `hermes --version` succeeds inside the fake home.

Processes are tracked by `DESKTOP_RIG_RUN=<run id>` in their env (`procs.py:1-7`). Teardown
signals only tagged PIDs (`procs.py:63-77`), never the user's live gateway.

#### 6.5.1 CAO Shelf e2e rig design

The CAO Shelf e2e rig builds on the desktop rig's isolation:

1. **Create the isolated environment** using `seed.home_dirs()` and `seed.isolated_env()`.
2. **Seed the fake home** with `seed.seed_home()` (writes `config.yaml` with the fake model
   provider) and `seed.link_install_record()`.
3. **Start a scratch CAO** (`cao-server`) under the same `DESKTOP_RIG_RUN` tag.
4. **Run the installer** (`install.sh --accept-relay-risk`) inside the isolated env. Phase 3
   tests the installer without `--accept-relay-risk` (no relay profile). Phase 4 adds the
   relay profile with full lockdown and runs PROOF.
5. **Start the Hermes dashboard** (`hermes dashboard --port 0 --host 127.0.0.1 --skip-build`)
   inside the isolated env. The `--port 0` picks a free port.
6. **Playwright** loads the dashboard URL and navigates to `/cao-shelf`.

**Fake provider, no model spend.** The fake model (`seed.model_config()`) answers `done` to
every turn (`fake_provider.py`). The relay agent sees `done` and stops. The e2e tests verify
the state machine transitions, not the model's reasoning.

**Safety invariant.** After every rig run, verify that the user's live install is unchanged:
```bash
# These must match the before-state snapshot:
ls ~/.hermes/profiles/
ls ~/.hermes/plugins/
ls ~/.hermes/desktop-plugins/
md5sum ~/.hermes/config.yaml
```

**Journeys (H1-H9):** mapping to Kiro Crew J1-J9 where applicable.

| Journey | Description | Kiro Crew equivalent |
|---------|-------------|---------------------|
| H1 | Shelf page loads, shows sessions by tier. | J1 |
| H2 | Ask a question, verify it reaches the conductor. | J2 |
| H3 | Answer a terminal prompt. | J3 |
| H4 | Start a session with a model. | J4 |
| H5 | Stop a session. | J5 |
| H6 | Create a relay, verify attach and tool lock. | J7 |
| H7 | End a relay, verify cleanup. | J8 |
| H8 | Take over a relay. | J9 |
| H9 | `/model` switch in relay: detected and restored. | (new) |

---

## 7. Phases

| Phase | PR | Contents | Docs updated |
|---|---|---|---|
| 0a | shelf-core: gateway interface + design (in review — this PR) | Changes A, D (§2.4). `ChatGateway` ABC extracted from `GatewayClient`; `Relays.__init__` takes `ChatGateway`. `ChatGateway` docstrings state the full error contract. `test_cao_shelf_chat_gateway.py` tests every reachable transition through the ABC. This PROPOSAL.md. | This PR only; no api-contract.md change. |
| 0b | shelf-core: START model | Change E (§2.4). Add optional `model` to `START`, `CaoWriter.create_session`, and `actions.schema.json`. | api-contract.md, shelf-core README where they describe changed code. |
| 1 | shelf-core: shared UI + inputs_hash | Create `shelf-core/ui/` with extracted host-neutral modules (§4.2). Kiro Crew Start dialog gains the model selector (shared component). Extend `inputs_hash.py` to include `shelf-core/ui/` sources (§4.4); add regression test for edits in sibling shared source. | Kiro Crew bundle-drift, e2e. |
| 2 | Hermes backend: non-relay routes + UI without remote control | Add `/history`, history rows routes to `plugin_api.py`. History drawer, All history, Settings, Tier toggles, stale dimming, live region. Import shared modules from `shelf-core/ui/`. | New route tests. Page tests (jsdom). |
| 3 | Isolated e2e rig + installer without relay | Desktop rig-based isolation (§6.5). `install.sh` without `--accept-relay-risk`: find hermes, link plugin, enable. No relay profile yet. | `shellcheck`. Install test using desktop rig isolation. |
| 4 | Relay profile lockdown + wait tool + PROOF as required test | Create relay profile with full lockdown (§5.1 steps 4-6). Register `wait` tool (relay profile only). **PROOF** (§3.3.3): enumerate every tool the model sees and assert exactly five. Confirm: `plugins.disabled` exact-match behaviour, `memory.provider: none` effect on memory tools, bundled in-process plugins, default catalog plugins. | Phase's own docs. |
| 5 | Relay routes + gateway + remote control UI + Hermes risk text + relay prompt template + startup cleanup fix | Add relay routes to `plugin_api.py`. Change F (§2.4): `startup()` retries failed cleanup (`cleanup_pending` state). Create `hermes_gateway_adapter.py` — one module that owns every Hermes internal import (`internal_ws_credential`, `consume_internal_credential`, `_ws_auth_reason`); startup checks: (a) `sessions_mode()` must be `gateway`, not `legacy` (§3.2 prerequisite 1); (b) every internal name must resolve (§3.2 prerequisite 2); either failure raises `relay_host_unsupported`. Contract test: import the adapter, assert names resolve; source grep: credential variable never appears in log/write/response paths. Wire `HermesGateway` with dashboard WebSocket transport (§3.2 Option W). Wire `Relays`. Create `shelf-core/relay_prompt_template.py` with named host parts (§5.1 step 6); Kiro Crew render must be byte-for-byte identical to `cao-remote-control.json` `prompt`; Hermes render uses `mcp__cao_ops__<tool>` names and plugin `wait`. Profile-integrity check at attach: refuse with `relay_profile_changed` when `display.personality` is set or `agent.system_prompt` differs from the expected render. Relay attach reads conductor's `model` from CAO and passes it to `session.create` (§3.10). `relay_model_missing`, `relay_model_unavailable`, and `relay_setup_failed` errors. First-turn-failure cleanup (§3.10.3). `/model` switch detection via `session.info` model read (§3.10.4), restore via `session.mutate`, notice and card text; restore failure ends relay (§3.10.4). Re-attach reads new conductor's model (§3.10.5). Remote control dialog with relay chat open (§3.9). Write `HERMES_RISK` and `HERMES_RISK_DETAIL` from Hermes facts (§3.7). Installer gains `--accept-relay-risk`. Tests: relay attach with model, attach without model (`relay_model_missing`), attach with unavailable model (`relay_model_unavailable`), non-model first-turn failure (`relay_setup_failed`), `/model` switch detection (restore succeeds: model back, notice posted, no loop on second cycle), `/model` restore failure (relay ends with `relay_model_restore_failed`), re-attach with new model, re-attach with no model, relay prompt template byte-for-byte test, profile-integrity tests (`relay_profile_changed`). | New route + gateway tests. E2E journeys H1-H9. |
| 6 | Docs | Update README to match Kiro Crew depth. Update feature-map. Each earlier phase updated its own docs. | Review. |

---

## 8. Decisions

| # | Decision | Status | Decided |
|---|----------|--------|---------|
| 1 | **Consent step for remote control.** | **Decided.** Both gates: the installer prints the risk and requires `--accept-relay-risk` to create the relay profile. The UI shows the risk again on each relay creation (`acknowledge_risk: true` in the API, `relays.py:200-207`). | Without a flag, a user who runs `install.sh` without reading creates a relay profile they did not intend. With both gates, the user sees the risk twice: once at install, once at first use. |
| 2 | **Relay model (Hermes).** | **Decided.** The CAO session defines the model; the Hermes relay never picks its own. The conductor must have a model — no model, no attach (`relay_model_missing`). At attach, the backend reads the conductor terminal's `model` from CAO and passes it to `session.create`. No `--relay-model`, no profile-default fallback. An undecidable model that passes `session.create` but fails at the first turn is cleaned up. A `/model` switch in the relay chat is restored to the conductor's model automatically (§3.10.4); restore failure ends the relay. Kiro Crew's relay model is unchanged (§3.10.7, decision 4). | The model follows the work, not the relay profile. A session started with `claude-haiku-4.5` gets a cheap relay; one started with `claude-sonnet-4.5` gets a capable one. The user picks the model once, in the Start dialog. |
| 3 | **Page-closed relay behaviour.** | **Decided.** With Option W (§3.2), the backend drives every relay RPC through the dashboard WebSocket, which runs for the lifetime of the `hermes serve` / `hermes dashboard` process, independent of the desktop page (`web_server_app.py:170-179`). Attach, end, takeover, model-restore, and transcript reads all work with the page closed. Only the user chatting with the relay agent (typing in the composer, §3.9) needs the page open: `host.openSession` navigates the UI. No queueing is needed. | The relay is fully operational whenever the dashboard process is running. The only page dependency is the user's own chat interaction. |
| 4 | **Kiro Crew relay model.** | **Open.** Should Kiro Crew's relay also take the conductor's model from CAO? Today the relay uses the agent's model (`"model": "auto"` in `cao-remote-control.json`, `--relay-model`, `apps.cao-shelf.model`). Changing it needs: (a) confirm that Kiro Crew's `/api/chat/slots` accepts a model field (unverified — `GatewayClient.create_slot` at `gateway.py:263-275` sends only `name`, `title`, `agent`, `agent_kind`); (b) remove the documented `--relay-model` installer flag. This design does not change Kiro Crew's relay model (§3.10.7). | A unified rule ("the CAO session always defines the relay model") is simpler. But it requires a Kiro Crew slot API change and removes a flag users may rely on. |
| 5 | **Upstream plugin API for profile sessions.** | **Open.** Option W (§3.2) uses three private Hermes internals: `internal_ws_credential()` (`ws_tickets.py:74-81`), `consume_internal_credential()` (`ws_tickets.py:84-94`), and `_ws_auth_reason` (`web_server_chat.py:204-367`). The `?internal=` query parameter (`web_server_chat.py:288-298`) is the protocol detail that carries the credential. None of these are part of the plugin SDK — a Hermes update can rename or remove them (read at commit `851cb2d820`). The adapter module and `relay_host_unsupported` error (§3.2) limit the blast radius, but coupling remains. **Ask Hermes upstream:** should the plugin SDK expose a supported API for a backend plugin to open a WebSocket to a sibling profile's gateway? For example, `PluginContext.open_profile_session(profile, params)` returning a synchronous RPC handle. This would replace all three internal imports with one SDK call. | A supported API removes the coupling risk and makes the design forward-compatible. Without it, every Hermes update requires verifying the internals still exist. |
