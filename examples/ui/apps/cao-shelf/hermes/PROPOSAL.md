# Proposal: Hermes parity with the Kiro Crew CAO Shelf App

Status: design. Phases 0a, 0b, 1a, 1b, 1c, 2a and 2b are done; 3 is in review. Phase M: PR #2040,
issue #2035. Code changed so far:

- **0a-0b.** `ChatGateway` ABC extracted from `GatewayClient` (change A, §2.4),
  `Relays.__init__` takes `ChatGateway` (change D), `START` takes an optional
  `model` (change E).
- **1a.** Host-neutral page modules moved to `shelf-core/ui/` (§4.2).
- **1b.** Shared logic helpers, error maps, context and host-neutral `useShelfCore`
  hook moved to `shelf-core/ui/` (§4.2).
- **1c.** Start dialog model selector and test gaps closed (§7 row 1c; the UI part
  of change E), with a live test against real Claude Code.
- **2a.** Hermes desktop plugin.js built from TSX sources in
  `hermes/ui/`, with Vite library build, page tests, CI gates and drift check.
- **2b.** Hermes `GET /history` and `GET /sessions/{name}/history/{id}/rows`
  routes; the page gains the history drawer, All history, Settings, tier toggles, the
  terminal status line, stale dimming, a live region and the NEEDS YOU count in the header.
- **M.** Several machines on the Hermes page (PR #2040, issue #2035): plugin RPC methods beside
  the REST routes, a section per machine and a Machine field in Start, one owner per data
  directory, profile checks, a write expiry and one record of Starts (§7.1).
- **3 (in review).** `hermes/install.sh` without remote control: it links the plugin folder
  and the `desktop/` folder (Hermes refuses a linked `plugin.js`, so an older per-file link is
  replaced), saves `--cao-url`, and runs `hermes plugins enable`; `--uninstall` and
  `--purge-data` undo it. Stub tests in CI, and a real-Hermes test isolated as §6.5 describes.

`model_honored` flows from CAO through `Actions.start()` and the relay Start
path to the dialog, which warns when CAO did not apply the requested model.
Every Hermes claim cites a file and line, or the command that confirmed it. A file of this repository
that changes often is cited by function name instead, so the citation does not go stale.

**Targets.** Hermes Agent v1.0.3 (confirmed: `hermes --version` → `v1.0.3+158.g851cb2d`).
CAO **2.5.4 and current main.** shelf-core **0.2.0** (`apps/cao-shelf/shelf-core/`).

**Companion files.** Kiro Crew design record:
[`examples/ui/apps/cao-shelf/kiro-crew/PROPOSAL.md`](../kiro-crew/PROPOSAL.md).
Shared API contract: [`shelf-core/api-contract.md`](../../../../../apps/cao-shelf/shelf-core/api-contract.md).
Schemas: [`shelf-core/schemas/`](../../../../../apps/cao-shelf/shelf-core/schemas/).

**Path roots.** A short path in this file is relative to one of these trees:
- `ui/`, `agents/`: Kiro Crew, `apps/cao-shelf/kiro-crew/`.
- `desktop/`, `dashboard/`, `plugin_api.py`, `plugin.js`: the Hermes app, `apps/cao-shelf/hermes/` (`plugin_api.py` is in `dashboard/`, `plugin.js` in `desktop/`).
- `cao_shelf/`, `relays.py`, `gateway.py`, `http.py`, `auth.py`, `actions.py`: shelf-core, `apps/cao-shelf/shelf-core/cao_shelf/`.
- `gateway/`, `hermes_cli/`, `tui_gateway/`, `tools/`, `agent/`, `persistence/`, `bots/`: the Hermes Agent source at `851cb2d820`.
- Kiro Crew UI file names without a folder (`*.tsx`, `api.ts`, `chat.ts` and the other `*.ts` files in the Kiro Crew column): `apps/cao-shelf/kiro-crew/ui/src/`, components in `components/`. Host-neutral modules moved in phase 1a (`format.ts`, `styles.ts`, `types.ts`, `Section.tsx`): `apps/cao-shelf/shelf-core/ui/`.
- Desktop rig files (`seed.py`, `procs.py`, `fake_provider.py`): Hermes Agent `scripts/desktop_rig/`. `runtime-loader.ts`: Hermes Agent `apps/desktop/src/contrib/`.
- Files that phases 1-5 create (`hermes_gateway_adapter.py`, `test_relay_prompt_template.py`) do not exist yet. `relays.json` is the relay store that shelf-core writes at run time (`data/relays.json` in Kiro Crew; Hermes gets it with the relay work).

---

## 1. Feature inventory

| # | Feature | Kiro Crew file:line | Hermes file:line | Gap |
|---|---------|---------------------|------------------|-----|
| 1 | Shelf page (tiers, cards, counts) | `ui/src/App.tsx:67-296` | `ui/src/App.tsx` `ShelfPage()` (one machine); `MachinesPage.tsx`, `MachineSection.tsx` (several, phase M) | Parity since phase 2b, except the nav badge (row 10). |
| 2 | Ask conductor | `ui/src/components/AskForm.tsx:1-82` | `ui/src/components/SessionCard.tsx` `ask()` | Parity. Both call `Actions.ask` (`cao_shelf/actions.py`). |
| 3 | Answer terminal | `ui/src/components/AnswerBox.tsx:1-200` | `ui/src/components/AnswerBox.tsx` | Parity. Both call `Actions.answer` (`actions.py`). |
| 4 | Start session | `ui/src/components/StartDialog.tsx:1-172` | `ui/src/components/StartDialog.tsx` | Parity. No relay option on Hermes. |
| 5 | Stop / cleanup | `ui/src/components/StopDialog.tsx:1-156` | `ui/src/components/StopDialog.tsx` | Parity. |
| 6 | History drawer | `ui/src/components/HistoryDrawer.tsx:1-86` | `ui/src/components/HistoryDrawer.tsx`; routes `history()` and `history_rows()` in `plugin_api.py`. | Parity (phase 2b). |
| 7 | All history | `ui/src/components/AllHistory.tsx:1-47` | `ui/src/components/AllHistory.tsx`; route `history_all()` in `plugin_api.py`. | Parity (phase 2b). |
| 8 | Settings panel | `ui/src/components/Settings.tsx:1-86` | `ui/src/components/Settings.tsx`; routes `config_get()` and `config_put()` in `plugin_api.py`. | Parity (phase 2b). |
| 9 | Tier toggles | `ui/src/components/TierToggles.tsx:1-52` | `ui/src/components/TierToggles.tsx`. | Parity (phase 2b). |
| 10 | Nav badge | `App.tsx:245-248`, `useNavBadge()` | Registered in `register()` of `ui/src/App.tsx`, no badge; the count is in the page header (`needs-you-count` in `ShelfPage()` and `MachinesPage()`). | `SidebarNavContribution` has no badge field (see §4.5). |
| 11 | Stale dimming | `App.tsx:117-134` | `ui/src/components/SessionCard.tsx` (`opacity-60` on a stale card). | Parity (phase 2b). |
| 12 | Remote control | `agents/cao-remote-control.json`, `Relays` class, `ChatGateway`/`GatewayClient`, `http.py` relay routes | Missing entirely. The `cao_shelf` imports at the top of `plugin_api.py` take neither `relays` nor `gateway`. | Largest gap. Dashboard WebSocket transport (§3.2 Option W), not api_server REST. |
| 13 | Remote-control agent | `agents/cao-remote-control.json:6-11` (5 tools, bash/fs deny) | No agent. | A locked-down profile replaces it (§3.3). |
| 14 | Relay risk disclosure | `RISK`/`RISK_DETAIL` in `relays.py` | Missing. | Host-specific text: Kiro Crew keeps its `RISK`/`RISK_DETAIL`; Hermes gets its own `HERMES_RISK`/`HERMES_RISK_DETAIL` (§3.7). |
| 15 | Relay state machine | `Relays` class in `relays.py` | Missing. | shelf-core owns the machine. See §2.4. |
| 16 | Proxy signature auth | `auth.py:77-127`, `http.py:279-302` | Hermes `auth_middleware` (the `plugin_api.py` module docstring). | No gap: host-provided auth. |
| 17 | Body checks | `http.py:283-319` | `plugin_api.py` `_read_capped()`, `_body()`, `_object()` | Parity. Same 64 KiB limit. |
| 18 | Manifest | `app.json` (25 lines) | `plugin.yaml` (5 lines), `manifest.json` (10 lines) | Different host mechanisms; no gap. |
| 19 | Installer | `install.sh` (531 lines) | `hermes/install.sh` (715 lines, phase 3): links, `--cao-url`, enable. | No relay profile yet (phase 4). See §5. |
| 20 | Uninstall | `install.sh --uninstall` | `hermes/install.sh --uninstall [--purge-data]` (phase 3). | Parity, except the relay profile delete (phase 4). See §5.2. |
| 21 | Unit tests | `kiro-crew/tests/` (8 files, 60+ tests) | `hermes/tests/` (7 Python files, the RPC methods in `test_hermes_rpc.py`, the owner lock in `test_hermes_owner_lock.py`, the installer in `test_hermes_install_sh.py` and `test_hermes_install_rig.py`; page tests in `hermes/tests/page/`) | Missing relay tests. |
| 22 | E2E tests | `kiro-crew/e2e/` (14 Playwright journeys) | Missing. | See §6. |
| 23 | Data files | `data/{config,ledger,relays}.json` | `plugin-data/cao-shelf/{config,ledger}.json`, `plugin-data/cao-shelf/owner.lock` | `relays.json` follows relay work. `owner.lock` (Hermes only): the one process that runs the CAO Shelf (#2035). |
| 24 | Live region | `App.tsx:239-244` | `ui/src/App.tsx` `ShelfPage()` and `ui/src/components/MachinesPage.tsx` `MachinesPage()` (`live-region`). | Parity (phase 2b). |

---

## 2. shelf-core reuse

### 2.1 Routes Hermes already delegates to shelf-core

| Hermes route | shelf-core call | Hermes proof |
|---|---|---|
| GET `/shelf` | `Poller.shelf(since)` | `plugin_api.py` `shelf()` |
| GET `/status` | `Poller.status()` | `plugin_api.py` `status()` |
| GET `/config` | `ConfigStore.get()` | `plugin_api.py` `config_get()` |
| PUT `/config` | `ConfigStore.update(body)` | `plugin_api.py` `config_put()`, `_config_update()` |
| GET `/profiles` | `Actions.profiles()` | `plugin_api.py` `profiles()` |
| GET `/history` | `Poller.history_all()` | `plugin_api.py` `history_all()` (phase 2b) |
| GET `/sessions/{name}/history` | `Poller.history(name)` | `plugin_api.py` `history()` |
| GET `/sessions/{name}/history/{id}/rows` | `Poller.history_rows(name, tid)` | `plugin_api.py` `history_rows()` (phase 2b) |
| GET `/terminals/{id}/prompt` | `Actions.prompt(tid)` | `plugin_api.py` `prompt()` |
| POST `/sessions/{name}/ask` | `Actions.ask(name, body)` | `plugin_api.py` `ask()` |
| POST `/terminals/{id}/answer` | `Actions.answer(tid, body)` | `plugin_api.py` `answer()` |
| POST `/sessions` | `Actions.start(body)` | `plugin_api.py` `start()` |
| POST `/stop/plan` | `Actions.stop_plan(body)` | `plugin_api.py` `stop_plan()` |
| POST `/stop/execute` | `Actions.stop_execute(body)` | `plugin_api.py` `stop_execute()` |

### 2.2 Routes to add

| Route | shelf-core handler | Lines to add |
|---|---|---|
| GET `/history` | `Poller.history_all()` (`http.py:140-141`) | done in phase 2b |
| GET `/sessions/{name}/history/{id}/rows` | `Poller.history_rows()` (`http.py:134-137`) | done in phase 2b |
| GET `/relays` | `Relays.list()` (`http.py:172-173`) | ~3 |
| POST `/relays` | `Relays.create(body)` (`http.py:176-177`) | ~4 |
| POST `/relays/{id}/end` | `Relays.end(rid, body)` (`http.py:180-181`) | ~4 |
| POST `/relays/{id}/takeover` | `Relays.takeover(rid, body)` (`http.py:184-185`) | ~4 |

### 2.3 Duplicated logic in `plugin_api.py`

The only candidate for extraction is the config-update sequence (`_config_update()` in `plugin_api.py` vs.
`http.py:123-127`): update config, set ledger flag, wake poller. Three lines. The body checks
differ because FastAPI is async (`_read_capped()` and `_body()` in `plugin_api.py`) and the shelf-core HTTP server is
sync (`http.py:314-319`).

### 2.4 shelf-core changes

| Change | Purpose | Kiro Crew preserved by |
|---|---|---|
| **A. Gateway interface.** Extract `ChatGateway` ABC from `GatewayClient` (`gateway.py`): methods `create_slot`, `set_mode`, `post_message`, `delete_slot`, `slot_rows`. `GatewayClient(ChatGateway)` stays the Kiro Crew implementation; `available()` stays on `GatewayClient` only (`Relays` never calls it). Hermes implements `HermesGateway(ChatGateway)` using the dashboard WebSocket (§3.2 Option W). | `Relays` calls the gateway through `ChatGateway`. Hermes drives the relay profile's gateway through the dashboard `/api/ws` (§3.2), not Kiro Crew's `/api/chat/slots`. | Existing `test_cao_shelf_relays.py` and `test_cao_shelf_gateway.py` inject the same object through the same interface. |
| **B. `ops_target` already accepts a plain string.** `Relays.__init__` takes `ops_target: Optional[str]`. The Kiro Crew `app.json` read is in `ops_target_from_manifest()`, called from `http.py` — outside `Relays`. Hermes passes the ops server address directly. `test_cao_shelf_relays.py` already tests this. No shelf-core change needed. | On Hermes the MCP server address comes from the profile's `config.yaml:mcp_servers`, not from an agent manifest. | Existing test covers it; no new test needed. |
| **C. Text constants stay in shelf-core.** `RISK` / `RISK_DETAIL` are the Kiro Crew text. Hermes gets its own `HERMES_RISK` / `HERMES_RISK_DETAIL` written from Hermes facts (§3.7, phase 5). `HANDSHAKE`, templates, `CHOICE_REPLIES` are shared. | Each host shows its own risk text; protocol texts are shared. | `test_cao_shelf_agent_prompt.py` checks the shared texts word for word. |
| **D. `Relays.__init__` accepts `ChatGateway`, not `GatewayClient`.** | Hermes passes `HermesGateway`. | Type-compatible; same test objects. |
| **E. `START` gains optional `model`.** Add `"model": Field("str", nullable=True, max_len=128, pattern=MODEL_ID_PATTERN)` to the `START` field table in `actions.py` and to `schemas/actions.schema.json:158-197`. `CaoWriter.create_session()` (`actions.py`) passes `model` as a query parameter to `POST /sessions`. CAO validates it with `_validate_model_id()` (`api/main.py:632-650`, regex `MODEL_ID_RE` at `constants.py:1282`) and records it on the terminal (`src/cli_agent_orchestrator/models/terminal.py:139`). The UI part is done in phase 1c: `modelProblem()` and `startModel()` in `shelf-core/ui/logic/shelf.ts`, the Kiro Crew `StartDialog.tsx` sends `model` in both Start paths, and a schema-drift test keeps `MODEL_RE`/`MODEL_MAX` in sync with the JSON schema. | The Start dialog (shared UI, both hosts) exposes the field. The Hermes relay reads the conductor's model from CAO at attach time (§3.10). Kiro Crew's relay model is unchanged (§3.10.7). | New unit test. Kiro Crew Start dialog unit tests and the live Claude Code e2e in phase 1c (done). |
| **F. `startup()` and live rollback retry failed cleanup.** `Relays.startup()` currently drops every `attaching` record unconditionally, even when `delete_slot` fails. The live attach rollback in `Relays._attach` does the same: when `delete_slot` fails during `_attach`, it logs a warning and removes the record. In both cases, if the gateway is down, the stored Hermes session becomes untracked. Fix: move the half-made record to a new `cleanup_pending` state instead of removing it. Both `startup()` and the live rollback call `delete_slot`; on success, the record is removed. On failure (`ShelfError`), the record stays in `cleanup_pending` and is retried on the next `check()` pass (alongside the existing slot and CAO checks). The watch thread picks it up and retries the delete until the gateway answers. `list()` hides `cleanup_pending` records (like it hides `attaching`). `_save()` keeps `cleanup_pending` records with the `attaching` and `active` ones, outside the `MAX_INACTIVE_KEPT` history limit, so pruning never drops a pending delete. The live rollback still re-raises the original exception so the caller sees the attach failure. This is a shared shelf-core change — it also changes Kiro Crew's behaviour: a failed chat delete during attach or startup is kept and retried instead of silently forgotten. | On Hermes a half-made relay is a live gateway session that continues to consume resources if not deleted. On Kiro Crew it is a dangling chat. Both should be cleaned up. | Tests that must change: `test_start_up_pass_drops_half_made_relays_and_their_chats` (`test_cao_shelf_relays.py`) — Kiro Crew startup test via `RelayRig`; `test_startup_drops_record_when_delete_fails_today` (`test_cao_shelf_chat_gateway.py`) — characterisation test of today's drop-on-failure behaviour via `FakeChatGateway`. Both must assert the record stays in `cleanup_pending` when `delete_slot` fails and is retried on the next pass. New test: live attach rollback with failed delete → record stays `cleanup_pending` → restart → successful retry → no record. New test: startup with a gateway-down fake, verify record survives in `cleanup_pending`, then gateway-up, verify `check()` removes it. New test: more than `MAX_INACTIVE_KEPT` ended records plus one `cleanup_pending` record → after `_save()` the pending record is still stored. Phase 5 (the phase that changes `Relays`). |
| **G. No caller holds `_op_lock` during the setup wait.** `_op_lock` is an `RLock` (`relays.py`, `Relays.__init__`), and `_start_and_attach` and `takeover` already hold it when they call `_attach`. A release inside `_attach` alone drops only one level, so the wait would still block. Change G narrows all three entry paths (`create`, `_start_and_attach`, `takeover`): each holds `_op_lock` to validate and to write the `attaching` record, releases it fully before the receipt wait, and takes it again for activation or rollback. A take over keeps `replaces` on the new record and ends the old relay only at activation. The conflict check in `_attach` changes too: today `_active_for` returns only the first `attaching` or `active` record for the session, which is the old relay during a take over, and `_attach` accepts it because it is `replaces`. Change G checks every `attaching` or `active` record for the session and refuses with `relay_exists` if any record other than `replaces` matches. During a take over wait the old relay stays `active`, so End or the watch thread can end it. At activation, `_attach` checks `replaces` again: if it is no longer `active`, the new record is rolled back (session deleted, or `cleanup_pending` per Change F) and the caller gets `conflict_changed`. During the wait the `attaching` record is protected by its state: `_get` and `list` skip it, so `end()` and `takeover()` cannot reach it, and `_active_for` still matches it, so a second attach to the same session is refused. | Without it, a setup wait of up to 120 s (§3.10) blocks `end()`, `takeover()`, `create()` and the watch thread's `flush()`. | Kiro Crew gets the same lock rule. Phase 5 adds `test_cao_shelf_relays.py` cases for a wait entered through each of `create`, Start and attach, and Take over: End of another relay and `flush()` complete during the wait; a second attach during the wait is refused, and two overlapping Take overs of the same relay leave exactly one replacement (the second gets `relay_exists`); End of the old relay during a take over wait → the take over returns `conflict_changed` and leaves no new record. |

### 2.5 Do not mount `cao_shelf.http` in FastAPI

The two HTTP layers differ fundamentally: `http.py` is a synchronous `BaseHTTPRequestHandler`
with its own signature verification; FastAPI is ASGI. The Hermes adapter (`plugin_api.py`: the
FastAPI routes, its host options, the request body limit, and the one runtime per data
directory that takes that directory's owner lock) already delegates every business call to
shelf-core. The relay routes add about 20 lines of route handlers.

---

## 3. Remote control on Hermes

### 3.1 The Kiro Crew guarantee

The relay chat's restrictions depend on the Kiro Crew backend.

| Restriction | Kiro Crew enforcement | Backend scope |
|---|---|---|
| 4 CAO + 1 wait tool | `allowedTools` in `cao-remote-control.json:13-18`. | **kas backend only.** On the claude backend the chat also has the owner's Claude Code plugins, user-level MCP servers, and other Claude Code built-ins (`RISK_DETAIL`). |
| 14 ops tools disabled | `disabledTools` in `cao-remote-control.json:44-58`. | Both backends. |
| No bash | `toolsSettings.execute_bash.denyByDefault: true` (line 27-30). | Both backends; on the claude backend, if the sandbox is enabled and `sandbox.autoAllowBashIfSandboxed` is true, sandboxed shell commands run despite this refusal (`RISK_DETAIL`). |
| No file writes | `toolsSettings.fs_write.fallbackAction: deny` (line 31-34). | Both backends. |
| No user MCP servers | `includeMcpJson: false` (line 25). | **kas backend only.** On the claude backend, user MCP servers are reachable (`RISK_DETAIL`). On both, a host plugin can add an MCP server to every agent (`RISK_DETAIL`). |
| Trust mode `normal` | `GatewayClient.set_mode`, requires `sessionApproval`. | Both backends. |
| Loopback only | `app.json:22`: `"network": false`. | Both backends. |

### 3.2 Transport choice: dashboard WebSocket, not the api_server

**Option R (REST api_server) — rejected.** Enabling it exposes every endpoint on the default profile to any local process that knows the key (`gateway/platforms/api_server.py:3903-3905`).

**Option I (in-process gateway) — insufficient.** `inject_message` queues into the plugin's own profile only (`hermes_cli/plugins_injection.py:57-67`); no cross-profile session-create API exists.

**Option D (desktop SDK) — rejected.** `host.requestProfile` runs in the desktop page; RPCs stop when the page closes.

**Option W (dashboard WebSocket) — chosen.** The plugin backend connects to its own process's `/api/ws` via `_server_internal_ws_url` (`hermes_cli/web_server_chat.py:606-626`), which picks the right credential for the auth mode (internal credential on gated dashboards, session token on loopback). The credential carries `profile_scope: 'host'` (lines 707-710). `SessionRelay` runs for the process lifetime (`hermes_cli/web_server_app.py:170-179`), independent of the desktop page.

**Profile routing.** On the in-process authority path, `_gateway_ws_in_process` (`hermes_cli/web_routers/chat_ws.py:686-741`) keeps the launch authority and ignores `?profile=`. Only each RPC's `params.profile` routes to a sibling profile (`gateway/session_controls.py:382-395`, `_sibling_for`). Every relay RPC sends `profile: "cao-relay"` in `params`. After `session.create`, the backend calls `session.info` and verifies that `profile_id` (`CanonicalSnapshotInfo.profile_id`, `tui_gateway/contracts/canonical_sessions.py:129`) matches the relay profile. Comparison uses `profile_matches_home` (`hermes_cli/profiles.py:470-483`), which resolves both paths and compares. On mismatch: delete the session, refuse with `relay_host_unsupported`. This check applies on both the relay path (`session_relay` present) and the in-process authority path (`session_authority` without relay).

**Prerequisite 1: canonical `/api/ws`.** The backend uses the same test as the dashboard socket handler. `gateway_ws` sends the socket to `app.state.session_relay` when it is set. If it is not set, `_gateway_ws_in_process` serves it from `app.state.session_authority`. When neither is set, it serves the legacy contract (`hermes_cli/web_routers/chat_ws.py:669-741`). The legacy contract rejects `turn_author` (error 4124, `tui_gateway/methods_prompt.py:886-888`). So at startup `HermesGateway.__init__` raises `relay_host_unsupported` when both `session_relay` and `session_authority` are absent. `sessions_mode()` alone is not enough. `_relay_wanted()` (`hermes_cli/web_server_session_relay.py:78-83`) also leaves `session_relay` unset for these hosts:
- A process with its own `session_authority`, which is a gateway that embeds the web app (`gateway/run_api.py:112`). That process serves canonical calls in-process, so remote control is supported there.
- A Desktop pool backend: `HERMES_DESKTOP=1` and a non-empty `HERMES_DASHBOARD_SESSION_TOKEN` (`hermes_cli/web_server_session_relay.py:69-75`), the local backend of older Desktop shells. It has neither a relay nor an authority, so remote control is refused there. The Desktop SSH backend (`serve --isolated --ssh-session-token-file`, no token variable) gets a relay like any other standalone process, so remote control is supported there.

**Prerequisite 2: in-process plugin.** The backend must run in the dashboard process of the launch profile. A hosted plugin can call `internal_ws_credential()`, but it gets a process-local token that the dashboard rejects. Do not use `isolation_mode()` for this check: it returns `in_process` inside a plugin host process (`hermes_cli/plugin_isolation.py:109-110`). Check the plugin host marker instead. The plugin host sets `HERMES_PLUGIN_HOST_PROCESS=1` (`hermes_cli/plugin_isolation.py:104`, `hermes_cli/plugin_host.py:179-180`). It does this for `plugins.isolation: host` and for every secondary served profile, whose plugins always run in their own host (`hermes_cli/web_server_plugin_profiles.py:1-9`). When the marker is `1`, `HermesGateway.__init__` refuses with `relay_host_unsupported`.

**Session lifecycle.** The plugin connects via `_server_internal_ws_url("/api/ws", profile="cao-relay")` (`hermes_cli/web_server_chat.py:606-626`). On gated dashboards (`auth_required`), the helper uses `internal_ws_credential()`; on loopback, it uses the session token. The backend does not build the URL by hand. After connecting, it drives the relay through these 10 RPCs:

1. **`session.resume`** — resubscribe persisted sessions after reconnect (`gateway/session_controls.py:1003-1006`).
2. **`session.create`** — create a relay session, without `ignore_user_config` or `safe_mode` (§3.10.2). Returns the session id as the slot key.
3. **`prompt.submit`** — post a message. Returns an `AdmissionReceipt`.
4. **`prompt.receipt`** (`include_result: true`) — poll until terminal status. Without `include_result`, `result` and `usage` are omitted (`gateway/session_controls.py:1058-1077`). Returns `result` and `usage`.
5. **`prompt.cancel`** — cancel an admission that exceeded the setup deadline (`tui_gateway/contracts/canonical.py:63-68`).
6. **`session.transcript`** — read transcript rows for `analyse_rows()`.
7. **`session.detach`** — drop the WebSocket subscription (session stays).
8. **`session.mutate operation=delete`** — delete session and data. Fenced by `expected_generation` (`persistence/sqlite/authority/_mutation.py:56`).
9. **`session.mutate operation=model`** — restore the conductor's model (§3.10.4).
10. **`session.info`** — read the session's `profile_id` after creation (profile check) and its current model (switch detection).

**Exposure.** No new listener, no new key. The internal credential grants the same rights the in-process plugin already has. It never leaves the process. Proved in phase 5 by: source grep that the credential variable never appears in log/write/response paths.

**Coupling risk.** Four private Hermes internals: `_server_internal_ws_url`, `internal_ws_credential`, `consume_internal_credential`, `_ws_auth_reason` (read at `851cb2d820`). One adapter module (`hermes_gateway_adapter.py`) owns every import. Missing names raise `relay_host_unsupported`; remote control is disabled while the page keeps working. See §8 decision 5.

### 3.3 The Hermes equivalent: a locked-down relay profile

Hermes restricts tools at the profile level. `_load_enabled_toolsets()` (`tui_gateway/agent_factory.py:412-463`) reads `platform_toolsets.cli`; an explicit `[]` is fail-closed but also blocks MCP server merge (`tools/toolsets.py:1038-1041`). `[mcp-cao-ops]` is not a built-in toolset name, so it passes through `explicit_passthrough` (`tools/toolsets.py:1035`). `_merge_mcp_servers` reads `mcp-cao-ops` as the `cao-ops` server and selects only that server (`tools/toolsets.py:1118-1129`). After the saved list, `_recover_platform_native_toolsets` (`tools/toolsets.py:1084-1104`) can add non-configurable toolsets of the platform default composite. So "zero built-in tools" is not proven by reading the code. The phase 4 proof lists every tool. The installer puts each toolset that recovery adds into `agent.disabled_toolsets`, which Hermes applies last (`tools/toolsets.py:1046-1048`). Per-MCP-server filtering uses `_make_tool_filter()` (`tools/mcp/handlers.py:1201-1210`): `tools.include` is an allowlist that wins over `exclude`.

A fresh profile receives default catalog plugins (`hermes_cli/default_plugins.py:97-100`) which may register tools. The installer disables them (§5.1).

| Constraint | Enforcement | Evidence |
|---|---|---|
| Zero built-in tools | `platform_toolsets.cli: [mcp-cao-ops]`: not a built-in name, and non-empty, so the MCP merge runs for `cao-ops` only. Each toolset that `_recover_platform_native_toolsets` adds goes into `agent.disabled_toolsets`. Phase 4 proof. | `tools/toolsets.py:1035-1048,1084-1104,1118-1129`, `tui_gateway/agent_factory.py:452-459` |
| Only 4 ops MCP tools | `tools.include` allowlist of 4 raw names | `mcp/handlers.py:1201-1210` |
| No other MCP servers | Relay profile has no other server declarations. MCP servers are loaded from the profile's own `config.yaml` (`tools/mcp/transport.py:1499-1529`), not inherited. | Profile isolation by directory |
| Only `cao-shelf` plugin | `plugins.enabled: [cao-shelf]` with each default plugin listed in `plugins.disabled` | `hermes_cli/plugin_identity.py:71-76` (exact match, not glob) |
| Plugin registers only `wait` | `register()` detects the relay profile | Design requirement |
| No memory tools | `memory.provider: none` | Phase 4 proof (`agent/memory_provider.py:44`) |
| No bash, files, web | `platform_toolsets.cli: [mcp-cao-ops]` plus `agent.disabled_toolsets` for recovered toolsets. Phase 4 proof. | `tools/toolsets.py:648-669,1046-1048` |

**Target tool list:** `mcp__cao_ops__send_session_message`, `mcp__cao_ops__get_terminal_status`, `mcp__cao_ops__read_session_output`, `mcp__cao_ops__get_session_info`, `wait`. Five tools total.

**Proof deferred to phase 4** (§7). Phase 3 builds the rig; phase 4 runs PROOF: enumerate every tool, assert exactly five, confirm `plugins.enabled` behaviour, confirm `memory.provider: none` removes memory tools.

### 3.4 App-authored turns

`turnActor` does not exist in Hermes transcript rows (`tui_gateway/contracts/common.py:171-189`). The canonical gateway stores `turn_author` only in the admission row's `cli_turn_v1` field (`gateway/session_cli_turn.py:62`), not on transcript rows.

**Hidden-row filtering.** `session.transcript` returns rows through `read_page()` (`gateway/session_stored_reads.py:370-410`), which always applies `display_projection` (`gateway/session_controls.py:132-139`). The projection delegates to `_history_to_messages()` (`tui_gateway/session_history.py:321-322`), which drops every row with `display_kind == "hidden"`. No canonical read returns unprojected rows. Since every backend-posted turn sets `display_kind: 'hidden'`, `slot_rows()` never sees them. Effect on `analyse_rows` (`shelf-core/cao_shelf/relays.py`), which starts a turn at each `role == "user"` row and adds every later row to it:
- The reply to the setup notice comes before any visible owner turn, so no turn holds it, and it is not judged. This is correct.
- The reply to a later notice (take over, model restored) is added to the previous owner turn. When that turn already has its reply or a forward call, the result does not change.
- Known false count: if the previous owner turn has no reply yet, the notice reply becomes its reply. With no forward call, `not_relayed` then counts it. Phase 5 tests this case and decides whether the adapter must drop assistant rows that follow a hidden notice. The adapter cannot see hidden rows, so how it can detect them is a phase 5 question.

The `[CAO-SHELF-NOTICE]` marker is still needed for the conductor's do-not-forward rule, but not for row analysis.

**Annotation rule (defence-in-depth).** `HermesGateway.slot_rows()` marks a row `meta.turnActor = "app"` only when ALL THREE conditions hold: (1) `role == 'user'`, (2) `display_kind == 'hidden'`, (3) text starts with `[CAO-SHELF-NOTICE]`. Neither condition alone suffices: `hidden` without the marker is a Hermes platform turn (goal control, kickoffs); the marker without `hidden` is an owner message. Today `display_projection` filters hidden rows before `slot_rows()` sees them, so this annotation is never exercised by `analyse_rows`. It exists as defence-in-depth: if a future Hermes version adds an unprojected transcript read, the annotation ensures `_is_app_turn()` still works.

Every backend-posted turn (setup, ended, model-restore) sets `display_kind: 'hidden'`, `turn_author: {id: "app:cao-shelf", name: "cao-shelf", is_bot: true}`, and text starting with `[CAO-SHELF-NOTICE]`.

**Non-forwarding.** The relay prompt adds a BACKEND NOTICES rule: *"A user message that starts with [CAO-SHELF-NOTICE] is a backend notice — do not tag, relay, or tool-call for it."* Hermes-only host part (`{backend_notices}` in the template, §5.1 step 6); Kiro Crew's `turnActor: "app"` prevents forwarding at the platform level. The model sees the backend-posted turn in its context window (it was submitted as a prompt turn), even though `session.transcript` hides it. The BACKEND NOTICES rule prevents the model from forwarding or tool-calling for these turns. The setup and relay-ended handlers in the relay instructions take precedence over this rule. Setup binds the target and returns the readiness text. Ended stops every later tool call. The BACKEND NOTICES rule applies only to the other notices (take over, model restored).

Proved in phase 5 by: hidden + marker → `meta.turnActor = "app"`; hidden without marker → NOT annotated; visible + marker → NOT annotated.

### 3.5 Row reading and `analyse_rows()`

`session.transcript` returns `StoredTranscriptRow` / `TranscriptMessage` (`tui_gateway/contracts/common.py:171-189`). `HermesGateway.slot_rows()` maps each row:

| Key | Used by | Source in `TranscriptMessage` |
|---|---|---|
| `role` | turn grouping, `_not_forwarded`, `_is_app_turn` | `role` (direct) |
| `content` | `_not_forwarded`, `_names_forward_tool` | `text` when present, else `content` |
| `meta.mid` | `_row_id`, `judged_through` | `str(row_id)` — Hermes `row_id` is int (`tui_gateway/contracts/common.py:182`); convert for `ROW_ID_RE` |
| `meta.turnActor` | `_is_app_turn` | Annotated by `slot_rows()` per three-condition rule (§3.4, defence-in-depth: hidden rows are filtered before `slot_rows`) |
| `meta.resolved` | `permission_pending` | `display_metadata.resolved` on permission rows |
| `meta.name` | `_names_forward_tool` | Hermes tool rows carry `name` as a separate field (`tui_gateway/contracts/common.py:185`); `slot_rows()` copies it into `meta.name` |

Proved in phase 5 by: forwarded turn (tool row with `name=mcp__cao_ops__send_session_message`) → `not_relayed == 0`; unforwarded turn → `not_relayed == 1`.

### 3.6 State machine

The `Relays` state machine is host-agnostic except for the `ChatGateway` calls.

| Transition | shelf-core code | Hermes difference |
|---|---|---|
| Attach (`attaching` → `active`) | `Relays._attach` | `session.create` via dashboard WebSocket. `set_mode` is a no-op. |
| End relay (`active` → `ended`) | `Relays.end` | Same logic, different gateway. |
| Take over | `Relays.takeover` | Same. |
| Orphaned | `Relays._session_gone` | Same: poller detects CAO `not_found`. |
| Needs reattach | `Relays._conductor_moved` | Same: conductor ID changed. |
| Chat gone | `Relays._check_slots` | Same: `slot_rows` returns `not_found`. |

### 3.7 Risk text

Host-specific. Kiro Crew's `RISK` / `RISK_DETAIL` stays unchanged. Hermes gets `HERMES_RISK` / `HERMES_RISK_DETAIL` written from Hermes facts: relay profile (`cao-relay`), zero built-in tools, four CAO MCP tools, `wait` tool, default plugins disabled. `HERMES_RISK_DETAIL` also states: the owner can type `/model --once` or `/moa` in the relay chat to run a single turn on another model; this is the owner's explicit choice and is not prevented or restored. It also states the fallback window: a turn that starts between an edit to the relay profile's fallback settings and the next check pass can run on a fallback model (§3.10.2). Written in phase 5.

### 3.8 Guarantees that differ from Kiro Crew

| Guarantee | Kiro Crew | Hermes | Mitigation |
|---|---|---|---|
| Tool sandbox scope | Per-agent (`allowedTools`, `toolsSettings`). | Per-profile (`platform_toolsets.cli: [mcp-cao-ops]`, MCP `tools.include`, `plugins.enabled`). `hermes_cli/plugin_identity.py:71-76`: exact match, not glob. | Profile config set by installer, checked before each attach. |
| Default plugin tools | Not applicable. | Fresh profile receives default catalog plugins. | Installer disables by name (§3.3). Phase 4 proof. |
| `sessionApproval` | Kiro Crew dashboard gate. | None. | Both: `--accept-relay-risk` AND `acknowledge_risk: true` (`check_risk_acknowledged`). |
| App-authored turns | `turnActor: app`. | No `turnActor` in transcript. Three-condition annotation (§3.4). | Same `_is_app_turn()` on both hosts. |
| Network isolation | `"network": false`. | No network sandbox. | Zero built-in tools. Only outbound: `cao-ops-mcp-server` on loopback. |
| Nav badge | `useNavBadge()`. | `SidebarNavContribution` has no `badge` field. | Count in page header. |
| Sessions mode | Not applicable. | Requires a canonical `/api/ws`: `session_relay` or `session_authority` on `app.state` (`hermes_cli/web_routers/chat_ws.py:669-741`). A Desktop pool backend has neither. | Startup: `relay_host_unsupported` when both are absent. |
| Transport | In-process proxy signature auth. | Dashboard WebSocket (§3.2) via `_server_internal_ws_url` (`hermes_cli/web_server_chat.py:606-626`). | Adapter module; missing names → `relay_host_unsupported`. |
| Page-closed relay | App's own process. | Dashboard WebSocket runs for process lifetime (`hermes_cli/web_server_app.py:170-179`). | No queueing needed. |
| One-turn override | Not applicable (Kiro Crew has no `/model --once`). | `/model --once` and `/moa` do not change the session model (`gateway/session_cli_turn.py:113-118`); `session.info` cannot detect them. | The relay keeps the session model on the conductor's model. A one-turn override is the owner's explicit choice and is not restored (§3.10.4). |

### 3.9 How the user chats with the relay agent

On Hermes, `host.openSession(relaySessionId, {profile: 'cao-relay', workspaceMode: 'bots'})` (`apps/desktop/src/sdk/index.ts:767-838`) opens the session in the Hermes chat UI. `keepAllProfilesScope` defaults `true` (`apps/desktop/src/sdk/index.ts:760-766`): the sidebar stays on the launch profile. Messages reach the relay gateway through `openGatewayForProfile` (`apps/desktop/src/sdk/index.ts:881`).

### 3.10 Relay model: the CAO session defines it

The model the relay chat runs on comes from the CAO session. The relay never picks its own.

#### 3.10.1 Start: the shared Start dialog adds an optional model field

The user picks a model in the Start dialog. shelf-core passes it to CAO as `model` on `POST /sessions` (`src/cli_agent_orchestrator/api/main.py:5021`). CAO validates with `MODEL_ID_RE` (`src/cli_agent_orchestrator/constants.py:1282`) and records it on the terminal (`src/cli_agent_orchestrator/models/terminal.py:139`).

#### 3.10.2 Relay on Hermes: the conductor's model is required

**Rule.** At attach, the backend reads the conductor's `model` from CAO. If absent → `relay_model_missing` (HTTP 409). No relay session is created.

When present, `session.create` receives the model (`gateway/session_policy.py:15-17`, `CREATE_FIELDS`). The canonical path (`gateway/session_controls.py:577-641`) accepts any model string and defers validation to the first turn.

**No frozen config.** `session.create` must not send `ignore_user_config` or `safe_mode`. Either flag sends creation to `_bypass_policy`, which builds the session from `DEFAULT_CONFIG` and never reads the profile (`gateway/session_local.py:178-188,341-342`; `gateway/session_policy.py:845`). The relay session would then lose the relay profile lock: the toolset list, the `cao-ops` MCP server, the plugin list and `memory.provider: none`. An ordinary session re-reads the fallback chain from its profile on every turn (`gateway/session_worker_construct.py:_fallback_chain`), so no canonical option keeps the creation-time chain for the session's life.

**No-fallback policy.** The relay profile config has `fallback_providers: []` and no `fallback_model` key. Before each attach, and on every check pass while a relay is active, the backend reads the relay profile's `config.yaml` and calls `get_fallback_chain` on it. If the effective chain is not empty, attach refuses with `relay_profile_changed`, and an active relay ends with end reason `relay_profile_changed`. Remaining window: a turn that starts between the config edit and the next check pass can fall back. Editing the relay profile needs write access to the owner's Hermes home. §3.7 states this window.

**Served-model guarantee.** On canonical turns, `usage` contains only `{input_tokens, output_tokens, total_tokens}` (`gateway/run_turn_runner.py:1233-1234`); `usage.runtime` is api_server-only (`gateway/run_turn_runner.py:172-186`). The guarantee is an empty effective fallback chain (`get_fallback_chain` returns `[]`) plus `session.info`. Proving the turn ran on the named model (not a provider alias) requires a phase 4 live run.

Proved in phase 5 by: alternate provider alongside primary that rejects the model → `relay_setup_failed`, not silently attached on the alternate.

#### 3.10.3 First-turn failure: provider rejects the model

The first turn is the setup message. If the provider rejects the model, the error classifier maps HTTP 404 to `model_not_found` (`agent/error_classifier.py:54,626`). The turn result carries `result.failed`, `result.failure_reason`, `result.failure_retryable`, `result.error` — nested under `result` (`gateway/session_controls.py:1075`).

**Setup receipt deadline.** 120 s (configurable via `apps.cao-shelf.setup_timeout_s`). `Relays._attach` and its two callers that hold `_op_lock` (`_start_and_attach`, `takeover`) release it fully before the receipt wait and take it again for the cleanup or activation (Change G). The `attaching` record protects the half-made relay during the wait: the conflict check matches every `attaching` or `active` record except the one being replaced, which prevents a second attach or an overlapping take over of the same session (Change G); `_get` skips `attaching`, so `end()` and `takeover()` cannot find the record; `list()` hides it; `flush()` skips it (no `ended_notice_pending`); `_check_slots()` skips it (not `active`). The watch thread's `check()` → `flush()` is therefore not blocked. This is Change G (§2.4), a shelf-core change that Kiro Crew gets too.

On expiry: cancel via `prompt.cancel` (`tui_gateway/contracts/canonical.py:63-68`), delete session, return `relay_setup_failed` (502) with `failure_reason: "setup_timeout"`. If the delete fails, the backend keeps a `cleanup_pending` record and retries it (Change F).

**Cleanup sequence.** Delete relay session (`session.mutate operation=delete`), detach, remove record (`Relays._attach` rollback). Failed delete → `cleanup_pending` (Change F, §2.4).

**MODEL_REJECTION_CODES.** `{"model_not_found"}` → `relay_model_unavailable` (409). Any other `failure_reason` → `relay_setup_failed` (502) with `failure_reason` and `failure_retryable`. Missing result → `relay_setup_failed` with `failure_reason: "unknown"`.

Proved in phase 5 by: mock `model_not_found` → `relay_model_unavailable`, no record; mock `unknown` → `relay_setup_failed`; mock non-terminal → `setup_timeout` after deadline.

#### 3.10.4 `/model` in the relay chat: no lock, detect and restore

Hermes has no session-level lock preventing `/model` (`gateway/session_mutation_model.py:53-161`, `gateway/slash_commands_model.py:603-677`).

**Detection (permanent `/model`).** Every check cycle reads `session.info` (`tui_gateway/contracts/canonical.py:233`). A state read, not a transcript scan: detects switches even with no transcript change.

**One-turn overrides (`/model --once`, `/moa`).** These run one turn on another model through `one_turn_runtime` (`gateway/session_cli_turn.py:113-118`) without changing the session model, so `session.info` cannot see them. Hermes stores the override on that turn's admission (`gateway/session_cli_turn.py:40-53`), but the owner's client submits the turn, so the backend gets no receipt for it. Decision: the relay keeps the SESSION model on the conductor's model. A one-turn override that the owner types in the relay chat is the owner's explicit choice. The relay does not detect it, restore it or post a notice about it. §3.7 and §3.8 state this.

**Restore.** `session.mutate operation=model` with the conductor's model. NEVER sends `confirm` — that would authorise a model the owner has not seen. If the mutation returns `confirmation_required` (`gateway/session_mutation_model.py:350-384`) → `relay_model_restore_failed`.

After a successful restore, the backend verifies via `session.info`, then posts a hidden notice (§3.4).

**Restore failure.** RPC failure or `confirmation_required` → relay ends `relay_model_restore_failed`. Record kept as `ended` (unlike §3.10.3 setup failures, which remove the record). Session deleted, subscription detached.

Proved in phase 5 by: mock changed model → restore, no loop; mock `confirmation_required` → `relay_model_restore_failed`.

#### 3.10.5 Re-attach after a conductor change

`needs_reattach` (`Relays._conductor_moved`). Old record stays; `create()` reads the new conductor's model. No model → `relay_model_missing` (409).

#### 3.10.6 No `--relay-model` in `install.sh`

Every attach reads the conductor's model from CAO. The profile default is never a fallback.

#### 3.10.7 Kiro Crew: unchanged

This design does not change Kiro Crew's relay model. `GatewayClient.create_slot` sends no model. See decision 4.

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
| `components/AnswerBox.tsx` | 200 | 153 | 47 | MIXED: answer state machine neutral, UI host-bound. |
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
| **TOTAL** | **2,722** | **1,960 (72%)** | **762 (28%)** | |

### 4.2 What moves to `shelf-core/ui/`

A shared package at `apps/cao-shelf/shelf-core/ui/` with no host SDK imports:

| Shared module | Source | Lines | Purpose | Done |
|---|---|---|---|---|
| `types.ts` | `kiro-crew/ui/src/types.ts` | 396 | Generated TypeScript interfaces from `schemas/`. | 1a |
| `format.ts` | `kiro-crew/ui/src/format.ts` | 28 | `fmtAge()`, `ageSince()`, `hours()`. | 1a |
| `styles.ts` | `kiro-crew/ui/src/styles.ts` | 178 | CSS string, host-agnostic CSS variables. Stays `.ts`: converting to `.css` changes bundle loading (deferred). | 1a |
| `api.ts` | `kiro-crew/ui/src/api.ts` (neutral part) | 57 | `ShelfError` and `ShelfApi` interface. Each host supplies a concrete adapter. | 1b |
| `chat.ts` | `kiro-crew/ui/src/chat.ts` (neutral part) | 26 | `NEUTRAL_SENTENCES` (9 codes) and `relayErrorText(e, sentences)`. Each host spreads these into its own full map and adds host-specific entries (`gateway_unavailable`, `gateway_refused`, `relay_cao_mismatch`). | 1b |
| `context.ts` | `kiro-crew/ui/src/context.ts` | 24 | `ShelfCtx` interface and React context. | 1b |
| `logic/shelf.ts` | Extracted from `App.tsx`, `SessionCard.tsx`, `Chip.tsx`, `TierToggles.tsx`, `StartDialog.tsx` | 115 | `caoProblem()`, `statusText()`, `tagVariant()`, `tagText()`, tier logic, `groupByTier()`, `loadTiers()`, `NAME_RE`, `newStartKey()`. | 1b |
| `logic/answers.ts` | Extracted from `AskForm.tsx` | 11 | `DELIVERY` map, `deliveryText()`. | 1b |
| `logic/stops.ts` | Extracted from `StopDialog.tsx` | 12 | `OUTCOME` map, `StopTarget` type. | 1b |
| `logic/relays.ts` | Extracted from `RelayControls.tsx` | 3 | Host-neutral relay text: `NO_CONDUCTOR`, `PENDING_SHORT`. Texts that name a host product (`NOT_TOLD`, `PENDING_NOTICE`, `RELAY_EXPLAIN*`) stay in the host. `no-host-words.test.ts` enforces this. | 1b |
| `hooks/useShelf.ts` | `kiro-crew/ui/src/hooks/useShelf.ts` (neutral part) | 111 | Poll loop, backoff, visibility; takes `apiFn` adapter. | 1b |
| `Section.tsx` | `kiro-crew/ui/src/components/Section.tsx` | 13 | Fully portable, no host dependency. | 1a |
| **TOTAL** | | **974** | | |

**What phase 1b did not move.** `AnswerBox.tsx`, `RelayDialog.tsx`, `HistoryDrawer.tsx`,
`Settings.tsx` and `AllHistory.tsx` keep their state in the component body (React state and
handlers around host kit components). They have no pure helper at the top level, so nothing
moved from them. The answer state machine is one example: it is React state in `AnswerBox`, not
a separate function. To move it, the component must be rewritten, and that is not a move. A
second host builds these views with its own kit and uses the shared `logic/*`, `chat.ts` and
`useShelfCore()`. Text that names Kiro Crew (`RELAY_EXPLAIN*`, `RELAY_RISK*`, `NOT_TOLD`,
`PENDING_NOTICE` and three error sentences) stays in Kiro Crew.

### 4.3 What stays host-specific

Each host keeps ~600-700 lines:

* **API client adapter**: Kiro Crew wraps `useAppApi()`; Hermes wraps `pluginCtx.rest()`.
* **UI components**: `Button`, `Card`, `Modal`, `Dialog`, `Input`, `Select`, `Badge`, `Toggle`
  come from each host's SDK.
* **Navigation**: Kiro Crew uses `useNavBadge()`, `useChatLauncher()`. Hermes uses
  `ctx.register()` with `SIDEBAR_NAV_AREA` and `ROUTES_AREA`.
* **Top-level `App`**: wires components, context provider, host lifecycle.

### 4.4 How the Kiro Crew bundle stays equivalent

The shared package is imported by the Kiro Crew build through a Vite `resolve.alias` and
a TypeScript `paths` entry (a `file:` dependency was rejected because `bundledPackagesPlugin`
treats `file:` deps as linked packages in the dependency security gate's shipped set).
In phase 1a, `npm run build` produced a byte-identical `bundle/index.mjs`. Phase 1b changes the
bundle, because code moves between modules, but not its behaviour: no existing page test
changed, and the bundle holds the same text literals. The 14 e2e journey tests and the
`bundle-drift` check (`Makefile`) run against the rebuilt bundle.

**`inputs_hash.py` extended in phase 1a.** `input_files()`
(`kiro-crew/ui/scripts/inputs_hash.py:44-57`) now walks `ui/src` and
`../../shelf-core/ui/` (filtered by `SOURCE_SUFFIXES`, dot-parts skipped).
The three steps are done:

1. **Done (phase 1a).** `shelf-core/ui/` sources are in the hash. Shared paths use
   `../../shelf-core/ui/<path>` relative to `ui/`, so the hash is stable across locations.
   (`test_cao_shelf_install_sh.py::test_an_edited_shared_source_makes_the_bundle_stale`.)
2. **Done (phase 1a).** Regression test: `test_cao_shelf_install_sh.py::test_an_edited_shared_source_makes_the_bundle_stale`
   edits a `.ts` file under `shelf-core/ui/`, re-runs `inputs_hash.py --check`, and asserts
   exit code 1 (hash mismatch).
3. **Done (phase 1a).** `bundle-drift` passes after the hasher change.

Risk: a change to a shared module can break the Kiro Crew bundle. Mitigation: `make check`
runs `bundle-drift` (hash + rebuild + git-diff guard) and `check-ui` (typecheck, lint,
component tests) in CI. It does NOT run browser e2e journeys — those live in
`examples/ui/apps/cao-shelf/kiro-crew/` and need a running Kiro Crew instance. The
`kirocrew` binary is not available in CI and the `cao-shelf-apps` job installs no host
software, so a browser e2e job cannot run today. The existing `cao-shelf-apps` job already
triggers on changes under `apps/cao-shelf/shelf-core/ui/` through the `apps/cao-shelf/**`
path filter. A browser smoke check using `e2e/rig/dev_server.py` with the stub SDK is
possible without a real Kiro Crew but is not added in phase 1a.

### 4.5 Nav badge on Hermes

`SidebarNavContribution` (`apps/desktop/src/app/routes.ts:151-159`) accepts `codicon`, `label`,
`path` and `tier`. No `badge` or `count` field. The sidebar renderer at
`chat/sidebar/nav-items.tsx:96-98` only renders `InboxNavBadge` for the built-in Inbox item
and returns `null` for all others.

A nav badge is not possible today. Show the NEEDS YOU count in the page header instead (the
Hermes page already has a header area in `ShelfPage()` of `hermes/ui/src/App.tsx`; phase 2b shows the count there).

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
| Lines | 974 (measured after phase 1b) | ~600-700 each |
| Content | Types, format, CSS, relay/answer/stop/shelf logic, poll hook, context, Section | API adapter, SDK components, navigation, top-level App |

Design rule: reuse shelf-core for every rule, state machine, validation, error and text. It shares most of the
host-neutral UI code (974 of the ~1,960 neutral lines) without touching the Kiro Crew
host-bound components. Text that names a host stays in that host (§4.2). The Kiro Crew
bundle rebuilds from the same code path.

**Fallback.** If the shared package introduces a regression that the e2e tests catch, back out
the extraction and keep two copies, with the shelf-core Python backend still shared. The cost
is 974 lines of JS duplication: the shared modules from §4.2, one copy in each host. The
other ~986 of the ~1,960 neutral lines stay in the Kiro Crew components either way (§4.1).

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
     cli: [mcp-cao-ops]   # selects only the cao-ops MCP server; non-empty, so the MCP merge runs
   agent:
     disabled_toolsets: []   # installer fills it with each toolset that platform recovery adds (phase 4 proof)
   fallback_providers: []   # §3.10.2: no fallback; the installer also removes any fallback_model key
   plugins:
     enabled: [cao-shelf]
     disabled: []   # installer computes the list from default_plugins at install time
     # Each default plugin listed by name; a wildcard "*" is NOT supported
     # (hermes_cli/plugin_identity.py:71-76 uses exact matching). Phase 4 proof confirms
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
   the relay profile exactly five model-visible tools (§3.3). No api_server config is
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
   (`hermes_cli/personality.py:118-124`). When `display.personality` names a known personality, that
   personality's prompt is returned **instead of** `agent.system_prompt`. The installer
   clears the field to prevent a personality from silently dropping the relay instructions.
   `_startup_system_prompt()` (`tui_gateway/agent_factory.py:639-656`) prepends the result to the
   session's context.

   **One template, two renders.** The relay instruction text lives in one shelf-core
   template (`shelf-core/relay_prompt_template.py`, phase 5) with named host parts. Host
   parts in the current Kiro Crew `prompt` field (`cao-remote-control.json:5`, 12,600
   characters):

   | Part | Kiro Crew value | Hermes value |
   |---|---|---|
   | `{ops_tools}` | `get_terminal_status`, `send_session_message`, `read_session_output`, `get_session_info` (bare names; Kiro Crew agent config names tools with `@cao-shelf:ops/` prefix but the prompt uses bare names) | `mcp__cao_ops__get_terminal_status`, `mcp__cao_ops__send_session_message`, `mcp__cao_ops__read_session_output`, `mcp__cao_ops__get_session_info` (Hermes prefixes MCP tools with `mcp__<server>__<tool>`, `tools/mcp/schema.py:182-188`) |
   | `{wait_tool}` | `Kiro Crew's wait tool (kirocrew-core)` | `the wait tool (cao-shelf plugin)` |
   | `{host_notices}` | The KIRO CREW NOTICES paragraph (messages that begin with "[Tool refusal" are notices from Kiro Crew) | Empty string (Hermes has no equivalent notice) |
   | `{backend_notices}` | Empty string (Kiro Crew's `turnActor: "app"` prevents forwarding at the platform level; the prompt rule is redundant) | The BACKEND NOTICES paragraph: "A user message that starts with [CAO-SHELF-NOTICE] is a backend notice…" (§3.4). Required on Hermes because transcript rows carry no `turnActor`. |
   | `{host_chat}` | `a Kiro Crew chat` (in HANDSHAKE text) | `a Hermes chat` |

   Everything else in the template is shared: the relay protocol, the step sequence, the
   HANDSHAKE text (minus the host name), the CHOICES rules, the UNTRUSTED TEXT rule, and
   the TAGS definitions. The Hermes MCP tool name rule is
   `mcp__<sanitize(server)>__<sanitize(tool)>` where `sanitize` replaces non-alphanumeric
   characters with `_` (`tools/mcp/schema.py:166,182-188`). The installer's
   `config.yaml:mcp_servers` names the server `cao-ops`, so the model sees
   `mcp__cao_ops__<tool>`. Plugin tools keep
   their registered name (`hermes_cli/plugins_context.py:302-345`), so the wait tool is `wait`.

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
   (`hermes_cli/plugins_discovery.py:187-206`: `user_dir = (user_home or get_hermes_home()) / "plugins"`).
   The relay profile's home is `~/.hermes/profiles/cao-relay/`, not `~/.hermes/`. The
   secondary-profile scanner (`hermes_cli/web_server_plugin_profiles.py:71-82`) checks the profile's
   own `plugins/` first, then the default profile's. The installer must link the plugin
   into the relay profile's home too so the `wait` tool loads and the five-tool proof
   passes:
   ```
   ln -sfn ... ~/.hermes/plugins/cao-shelf
   ln -sfn ... ~/.hermes/profiles/cao-relay/plugins/cao-shelf
   ```
8. **Link the desktop plugin directory.** The entry-file loader (`hermes_cli/web_routers/desktop_plugins.py:73-94`) uses `lstat` on the entry file and refuses a symlink (line 85: `S_ISREG`). Only the parent directory may be a symlink. The installer links the `desktop/` directory, not the file:
   ```
   ln -sfn <abs-path-to-desktop-dir> ~/.hermes/desktop-plugins/cao-shelf
   ```
   If a previous per-file install exists (`desktop-plugins/cao-shelf/plugin.js` is a symlink), or a Hermes copy of this package, the installer moves that folder to `~/.hermes/cao-shelf-desktop-backup-<time>` (a new name each time) and replaces it with the directory link. It never deletes it: the copy may hold an edited `plugin.js`. The backup is not in `desktop-plugins/`, because the loader reads a page from every folder there. The installer does this step after step 9 has worked, so a failed enable leaves the old folder in place (phase 3).
   One rule for every link the installer meets (the plugin link, the desktop link and an older per-file `plugin.js` link): a link into another checkout's CAO Shelf plugin folder (one that holds `dashboard/plugin_api.py`) belongs to that install, so the installer names both paths and exits 2, unless `--replace`. Each link is judged by where it resolves, so a link to this checkout through another path is ours. After the link, the installer checks that `desktop-plugins/cao-shelf` is that link: a running Hermes reconcile can copy the page there again after the move, and `ln` would then link inside that folder. It then removes the link it made inside, and exits 1 (quit Hermes and run it again). Any other link that is not ours is stale: its target is gone (a moved checkout) or is not a CAO Shelf plugin (the old `examples/ui/apps/cao-shelf/hermes` path, which now holds only docs). It is replaced, with a note (phase 3).
9. **Enable.** `hermes --profile default plugins enable cao-shelf`. The flag is needed: Hermes
   follows a saved `active_profile` even when `HERMES_HOME` is the root (phase 3).
10. **Print next steps.** Reload desktop plugins in the Hermes app (Ctrl+K → "Reload desktop
   plugins"). Desktop plugins do not auto-reload: the reconcile endpoint
   (`web_routers/desktop_plugins.py`) must be triggered by the user or on app launch. The page
   with several machines also needs the gateway to register the plugin's RPC methods, which it
   does only when it loads its plugins: `hermes --profile default gateway restart` if no gateway
   was running (a bare `hermes gateway restart` follows a saved `active_profile`), and
   after an update a restart of every Hermes process that loads the plugin (phase M rules).

### 5.2 Uninstall

```
install.sh --uninstall [--purge-data]
```
1. `hermes --profile default plugins disable cao-shelf` (the flag for the same reason as §5.1
   step 9).
2. Remove symlinks: this checkout's and stale ones (the §5.1 step 8 rule); another checkout's
   stay. Behind a stale plugin link Hermes cannot disable the plugin; that is not fatal. An older
   per-file `plugin.js` link to a page that is not CAO Shelf's stays, with its folder, as install
   leaves it.
3. `hermes profile delete cao-relay`
4. If `--purge-data`: empty `~/.hermes/plugin-data/cao-shelf/` (the root profile's only; a
   named profile's `profiles/<name>/plugin-data/cao-shelf/` is removed by hand). Refused (exit 2, before any
   change) while a link (or an older `plugin.js` link) points to another checkout, while a live
   process holds the folder's `owner.lock` or the lock cannot be tested, when the folder is
   itself a link, and while `CAO_SHELF_DATA_DIR` is set (the plugin then reads that folder,
   `plugin_api.py` `_data_dir`). The purge holds the plugin's own lock (the same non-blocking
   `flock`, the file created if absent) and removes every other entry. It leaves `owner.lock`,
   emptied: a runtime that opened the file before the purge locks that same file after it, as
   every later one does, so no two runtimes can each lock their own copy. A runtime that starts
   after it builds fresh settings and history beside it. `--cao-url` holds the same lock while it
   saves the address. It is refused while a process holds it, while `CAO_SHELF_DATA_DIR` is set,
   and when the `config.json` there does not load; that file is then left as it is (phase 3).

Install and uninstall run one at a time per Hermes home: each takes a non-blocking `flock` on the
home folder, held on a descriptor of the installer's shell, and a second one exits 2. The OS drops
it when the shell ends, also on `kill -9`, and no lock file is left. A `hermes plugins enable` or
`disable` inherits the descriptor, so one that outlives a killed installer keeps the lock until it
ends. Hermes starts its detached children with `close_fds` (`default_plugins.py`
`_popen_detached`), so none of them keeps it (phase 3). Uninstall without a Hermes home exits 0
at once, and changes nothing.

### 5.3 Flags

| Flag | Purpose |
|---|---|
| `--cao-url URL` | CAO address to save in the plugin settings. Without it nothing is saved and the backend uses `http://127.0.0.1:9889`. Hermes reads `CAO_SHELF_CAO_URL` before the saved address; the installer warns when that variable, normalised, names another one (phase 3). |
| `--accept-relay-risk` | Phase 4, with the relay profile (§7 row 4). Required: the installer creates the relay profile only with it (Decision 1), prints the relay risk and exits without it. Phase 3 refuses the flag (exit 2): it has no relay profile yet. |
| `--replace` | Replace a link that points to another checkout (phase 3). |
| `--dry-run` | Print commands, run none. |
| `--uninstall` | Disable and remove. |
| `--purge-data` | With `--uninstall`: empty `plugin-data/cao-shelf/` but for `owner.lock` (§5.2 step 4). |

### 5.4 Exit codes

| Code | Meaning |
|---|---|
| 0 | Done |
| 1 | A file step failed (mkdir, ln, mv, rm, settings write) |
| 2 | Usage, nothing changed (hermes missing, shelf-core missing, bad or empty cao_url, another checkout's link without `--replace`, `--cao-url` or `--purge-data` while `owner.lock` is held or cannot be tested or while `CAO_SHELF_DATA_DIR` is set, `--purge-data` on a linked data folder, `--cao-url` with a `config.json` that does not load, another installer running in the same Hermes home) |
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
| Startup prerequisites | `session_relay` and `session_authority` both absent (legacy mode, or a Desktop pool backend with `HERMES_DESKTOP=1` and `HERMES_DASHBOARD_SESSION_TOKEN`): raises `relay_host_unsupported`. `session_authority` present and no `session_relay` (a gateway that embeds the web app): proceeds. Desktop SSH backend (`session_relay` present): proceeds. `HERMES_PLUGIN_HOST_PROCESS=1` (a hosted plugin, or a secondary served profile) with `internal_ws_credential()` callable and returning a token: raises `relay_host_unsupported`. `session_relay` present and no plugin host marker: proceeds. |
| `HermesGateway` | Each method: mock RPC, check canonical method name, error mapping. `post_message` with `include_result: true` receipt poll, terminal `result.failed` receipt → `gateway_refused`. Profile routing: every RPC sends `profile: "cao-relay"` in params; after `session.create`, `session.info` returns `profile_id` matching the relay profile → proceeds; `profile_id` is the launch profile → session deleted, `relay_host_unsupported`. URL construction: gated dashboard → `internal=` credential; loopback → `token=` session token (both via `_server_internal_ws_url`). Three-condition annotation (defence-in-depth — hidden rows are filtered by `display_projection` before `slot_rows`): hidden + marker → `meta.turnActor = "app"`; hidden without marker → NOT annotated; visible + marker → NOT annotated. `session.info` model change → triggers restore. `prompt.submit` sends `display_kind: 'hidden'`, `turn_author`, `[CAO-SHELF-NOTICE]` on protocol turns. |
| Wait tool | `register_tool` registers it. `execution_timeout` allows 1800 s. `deadline_floor` returns `seconds`. Plugin registers only `wait` in relay profile. |
| Relay profile validation | Config has `platform_toolsets.cli: [mcp-cao-ops]`, `plugins.enabled: [cao-shelf]`, `memory.provider: none`, MCP `tools.include` allowlist of 4 names. Phase 4 PROOF: enumerate tools, assert five. |
| Relay model (§3.10) | Attach with model: `session.create` receives the model and no `ignore_user_config` or `safe_mode`, record active. Relay profile edited after attach to add a fallback: the next check pass ends the relay with `relay_profile_changed`. No model: `relay_model_missing` (409), no record created. Model-not-found: `relay_model_unavailable` (409), session deleted, no record (attach-rollback). Non-model failure: `relay_setup_failed` (502), same cleanup. Missing result: `relay_setup_failed` with `failure_reason: "unknown"`. Deadline: `prompt.cancel` after 120 s, `relay_setup_failed` with `setup_timeout`. `/model` switch: restore via `session.mutate`, notice, no loop. `confirmation_required`: `relay_model_restore_failed`. Restore failure: relay ends. Re-attach: new session on new model, old `needs_reattach` stays. No-fallback: alternate provider → `relay_setup_failed`, not silently attached. Config edit before next attach: `relay_profile_changed`. |
| WebSocket reconnect + resume | Attach, end, drop WebSocket. Before resume: `prompt.submit` → `permission_denied`. After `session.resume`: pending notice delivered. `not_found` → chat gone path. Other error → retry next pass. |
| Relay instructions (§5.1 step 6) | Kiro Crew render byte-for-byte matches `cao-remote-control.json` `prompt`. Hermes render: Hermes MCP tool names, no Kiro Crew text. `display.personality` set → `relay_profile_changed`. `agent.system_prompt` changed → `relay_profile_changed`. `get_fallback_chain` not empty (`fallback_providers` set, or a legacy `fallback_model` with `fallback_providers: []`) → `relay_profile_changed`. |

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
(`hermes_cli/profiles.py:293-303`, `hermes_constants.py:357-369`). When HERMES_HOME points to a path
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

**Journeys (H1-H9):** mapping to Kiro Crew journeys where applicable.

Kiro Crew journeys: J1 read shelf + answer helper, J2 ask conductor,
J3 history drawer, J4 orphan note, J5 start session, J6 stop session,
J7 clean up stale, J8 CAO down banner, J9 remote control (15 relay
sub-journeys), J11 network isolation.

| Journey | Description | Kiro Crew equivalent |
|---------|-------------|---------------------|
| H1 | Shelf page loads, shows sessions by tier. | J1 (read shelf) |
| H2 | Ask a question, verify it reaches the conductor. | J2 (ask conductor) |
| H3 | Answer a terminal prompt. | J1 (answer helper) |
| H4 | Start a session with a model. | J5 (start session) |
| H5 | Stop a session. | J6 (stop session) |
| H6 | Create a relay, verify attach and tool lock. | J9 (remote control: attach) |
| H7 | End a relay, verify cleanup. | J9 (remote control: end) |
| H8 | Take over a relay. | J9 (remote control: takeover) |
| H9 | `/model` switch in relay: detected and restored. | (new) |

---

## 7. Phases

| Phase | PR | Contents | Docs updated |
|---|---|---|---|
| 0a | shelf-core: gateway interface + design (done) | Changes A, D (§2.4). `ChatGateway` ABC extracted from `GatewayClient`; `Relays.__init__` takes `ChatGateway`. `ChatGateway` docstrings state the full error contract. `test_cao_shelf_chat_gateway.py` tests: attach, end (with/without delete, chat gone, delete failure), takeover, orphaned, conductor change, chat gone, create/set_mode/post_message failure rollback, startup cleanup, gateway_unavailable stop, `not_relayed` propagation, persistence. This PROPOSAL.md. | This PR only; no api-contract.md change. |
| 0b | shelf-core: START model | Change E (§2.4). Add optional `model` to `START`, `CaoWriter.create_session`, and `actions.schema.json`. | api-contract.md, shelf-core README where they describe changed code. |
| 1a | shelf-core: shared UI package + gates (done) | Create `shelf-core/ui/` with extracted host-neutral modules (§4.2). Extend `inputs_hash.py` to include `shelf-core/ui/` sources (§4.4); add regression test for edits in sibling shared source. Lint, coverage, source-rule and import-guard gates cover the shared folder. | Kiro Crew bundle-drift. |
| 1b | shelf-core: shared logic + neutral useShelf (done) | Move `logic/*` helpers, `api.ts`, `chat.ts`, `context.ts` and `hooks/useShelf.ts` into `shelf-core/ui/`. Kiro Crew components import from `shelf-core-ui`; deleted moved code. Unit tests in `test/shared/` cover every text mapping and error code. | Kiro Crew bundle-drift. |
| 1c | Start dialog model selector + model_honored + test gaps + live e2e (done) | Kiro Crew Start dialog gains the model selector (shared `modelProblem`/`startModel`/`modelNotApplied` in `logic/shelf.ts`). `model_honored` response field: `Actions.start()` passes CAO's `model_honored` through; `model_honored_of()` compares the terminal's model with the requested one and guards against a `cao_url` mismatch on a same-key retry. The dialog warns when CAO did not apply the model. Close the test gaps left by phase 0b: assert the refusal reason for a bad `model` (not only `invalid_request`); compare CAO's `MODEL_ID_RE` with the anchored `MODEL_ID_PATTERN` directly; add a relay Start and attach test that sends `start.model` and checks the CAO query. Additional test-gap closes: shared-imports and no-host-words guard against empty file lists; `useShelfCore` enabled toggle tests; `useShelf` SDK error propagation test. The UI part of change E is done. **Live test:** `test/e2e/test_cao_shelf_claude_code.py` drives shelf-core `Actions` (wired as `cao_shelf/http.py` does) against a real cao-server, the real Claude Code CLI and `FakeAnthropicServer`. (1) A model chosen at Start is recorded by CAO as honoured and is the `model` of Claude Code's request to the model API; the Shelf Ask reaches the agent and its reply comes back. (2) With no model, Claude Code sends its own default. (3) A model that CAO does not apply (`mock_cli`) returns `model_honored: false`. (4) Stop (plan, then execute) ends the session. The shared fixtures are in `test/e2e/conftest.py` and `test/e2e/claude_fake.py`; CI runs this file in the Claude Code e2e job. | Kiro Crew unit tests; live Claude Code e2e. |
| 2a | Hermes page build pipeline (done) | `hermes/ui/` TSX sources built by Vite into `hermes/desktop/plugin.js`, the same features as the hand-written page. Shared modules imported from `shelf-core/ui/`: the `ShelfApi` adapter over `pluginCtx.rest()` with the shared context; `useShelfCore` polls through the host's `ctx.setInterval` (new optional `timer` in `UseShelfOpts`; Kiro Crew does not pass it); `deliveryText()`, `tierItems()`, `groupByTier()`, `MAX_CHIPS`, `helperName()`, `newStartKey()`, `OUTCOME`. The Ask notice now uses the shared delivery sentences. Model field with `modelProblem`/`startModel`/`modelNotApplied`. The Kiro Crew `inputs_hash.py` takes `--stamp PATH` (which needs `UI_DIR`), and the Hermes page uses it for `desktop/.inputs-sha256`. Build pipeline: Vite library build, `inputs_hash.py` drift check, `check-bundle.mjs` guard, `bundled-packages` security record. CI: type check, lint, unit tests (vitest), build, bundle guard, drift check, page tests (30 jsdom). Dependency security gate: policy.json entry, CODEOWNERS, changed-paths. | Hermes README, DEVELOPMENT.md. |
| 2b | Hermes backend: non-relay routes + remaining UI (done, #2036) | Add `/history`, history rows routes to `plugin_api.py`; both check the session name and terminal id (`check_name`, `check_terminal_id`) before the runtime, as `http.py` does. History drawer, All history, Settings, Tier toggles, stale dimming, live region, the NEEDS YOU count in the page header (§4.5). Import shared modules from `shelf-core/ui/` (`loadTiers`, `TIER_KEY`, `tierItems`, `helperName`, `fmtAge`, `ageSince`). The tier buttons replace the Show stale button and the count line; Settings and All history stay on while CAO is not reachable. | New route tests. Page tests (jsdom). |
| 3 | Isolated e2e rig + installer without relay (in review) | Desktop rig-based isolation (§6.5). `install.sh` without `--accept-relay-risk` (which it refuses in this phase): find hermes, check `--cao-url` and save it in the plugin settings, link `plugins/cao-shelf` to the plugin folder and `desktop-plugins/cao-shelf` to `desktop/` (a folder link: the desktop loader refuses a linked `plugin.js`, `web_routers/desktop_plugins.py` `_read`, so an older per-file install, or a Hermes copy of this package, is moved to a backup beside `desktop-plugins/` after enable has worked; any other folder is left alone, exit 2), `hermes --profile default plugins enable` (Hermes follows a saved `active_profile` even with `HERMES_HOME` on the root). A link into another checkout's CAO Shelf plugin folder is refused without `--replace`; a stale link (gone, or not a CAO Shelf plugin) is replaced. `--uninstall` disables, removes links to this checkout and stale ones (and an older per-file `plugin.js` link), and says what it left; `--purge-data` empties `plugin-data/cao-shelf/` while it holds the plugin's `owner.lock`, and leaves that file; it refuses while a link points to another checkout, a live process holds the lock, the folder is a link, or `CAO_SHELF_DATA_DIR` is set. `--cao-url` is saved under the same lock. One installer at a time per Hermes home (a `flock` on the home folder). Every `python3` runs with `-I`. Exit codes 0, 1 (a failed file step), 2, 5 (6 comes with the relay profile in phase 4). `--uninstall` works without `hermes` on PATH: it skips the disable. No relay profile yet. | `shellcheck` (CI and `make lint-sh`). `tests/test_hermes_install_sh.py`: the installer against a stub `hermes` (CI). `tests/test_hermes_install_rig.py` (e2e, `make install-rig`, Linux only): the installer against a real Hermes Agent with the six folder variables of `seed.isolated_env` (and a saved named `active_profile`), the desktop loader's own read and reconcile, `hermes dashboard` serving the routes, uninstall, and the real `~/.hermes` unchanged. |
| 4 | Relay profile lockdown + wait tool + PROOF as required test | Create relay profile with full lockdown (§5.1 steps 4-6), only with `--accept-relay-risk` (§5.3, Decision 1). Register `wait` tool (relay profile only). **PROOF** (§3.3): enumerate every tool the model sees and assert exactly five. Confirm: `plugins.disabled` exact-match behaviour, `memory.provider: none` effect on memory tools, bundled in-process plugins, default catalog plugins. | Phase's own docs. |
| 5 | Relay routes + gateway + remote control UI + Hermes risk text + relay prompt template + startup cleanup fix | Add relay routes to `plugin_api.py`. Change F (§2.4): `startup()` retries failed cleanup (`cleanup_pending` state). Create `hermes_gateway_adapter.py` — one module that owns every Hermes internal import (`internal_ws_credential`, `consume_internal_credential`, `_ws_auth_reason`); startup checks: (a) `app.state.session_relay` or `app.state.session_authority` must be set, so `/api/ws` serves the canonical contract (§3.2 prerequisite 1; `sessions_mode()` alone is not enough); (b) `HERMES_PLUGIN_HOST_PROCESS` must not be `1`, so the backend runs in the dashboard process (§3.2 prerequisite 2; `isolation_mode()` is not used because it reports in-process inside a plugin host); (c) every internal name (`internal_ws_credential`, `consume_internal_credential`, `_ws_auth_reason`) must resolve (§3.2 coupling risk); any failure raises `relay_host_unsupported`. Contract test: import the adapter, assert names resolve; source grep: credential variable never appears in log/write/response paths. Wire `HermesGateway` with dashboard WebSocket transport (§3.2 Option W). Wire `Relays`. Create `shelf-core/relay_prompt_template.py` with named host parts (§5.1 step 6); Kiro Crew render must be byte-for-byte identical to `cao-remote-control.json` `prompt`; Hermes render uses `mcp__cao_ops__<tool>` names and plugin `wait`. Profile-integrity check at attach: refuse with `relay_profile_changed` when `display.personality` is set, `agent.system_prompt` differs from the expected render, or the effective fallback chain (`get_fallback_chain`) is not empty. Relay attach reads conductor's `model` from CAO and passes it to `session.create` (§3.10). `relay_model_missing`, `relay_model_unavailable`, and `relay_setup_failed` errors. First-turn-failure cleanup (§3.10.3). `/model` switch detection via `session.info` model read (§3.10.4), restore via `session.mutate`, notice and card text; restore failure ends relay (§3.10.4). Re-attach reads new conductor's model (§3.10.5). Remote control dialog with relay chat open (§3.9). Write `HERMES_RISK` and `HERMES_RISK_DETAIL` from Hermes facts (§3.7). Installer gains `--accept-relay-risk`. Tests: relay attach with model, attach without model (`relay_model_missing`), attach with unavailable model (`relay_model_unavailable`), non-model first-turn failure (`relay_setup_failed`), `/model` switch detection (restore succeeds: model back, notice posted, no loop on second cycle), `/model` restore failure (relay ends with `relay_model_restore_failed`), re-attach with new model, re-attach with no model, relay prompt template byte-for-byte test, profile-integrity tests (`relay_profile_changed`). | New route + gateway tests. E2E journeys H1-H9. |
| 6 | Docs | Update README to match Kiro Crew depth. Update feature-map. Each earlier phase updated its own docs. | Review. |
| M | Several machines on the Hermes page (PR #2040, issue #2035) | Plugin RPC methods beside the REST routes, so the page reads each machine through its own gateway; a section per machine and a Machine field in Start; one owner per data directory; profile checks on every call; a write expiry; one record of Starts. The rules: §7.1. | Hermes README (full guide and app). RPC tests, page tests with two fake machines. |

### 7.1 Phase M: several machines on the Hermes page

Phase M is PR #2040 (issue #2035). Each rule below is the one the code keeps; the
Hermes README has the user's view of it.

#### The RPC door

- `__init__.py` registers `plugin.cao-shelf.<name>` RPC methods (`dashboard/plugin_rpc.py`) that
  make the same `cao_shelf` calls as the REST routes. The Hermes gateway runs a plugin method only
  for a connection with the `session:control` capability. Config has no RPC method.
- Who can call them: Hermes gives `session:control` only to operator connections (an
  `interactive` ticket from the machine's own control socket, the dashboard's relay included,
  and every socket the dashboard's `/api/ws` gate admits), the same clients the dashboard's auth
  lets reach the REST routes. A launched worker's `worker-adoption` ticket carries only
  `worker:adopt`. The page names no chat, so no session's owner check runs, and Hermes gives the
  handler no caller identity; the reach is the REST routes' reach. Read at NousResearch/hermes-agent
  `4f19896848`, with the lines at `ac461e61` where they differ:
  `gateway/session_plugin_rpc.py:43-51` `call_plugin_rpc` (a sessionless call checks
  `require_serving` and `session:control`; the handler gets `params` and `session_id` only);
  `gateway/session_controls.py:266-281` `AuthorityConnection.__init__` (`session:operator` only
  when `operator=True`; `:303-315` at `ac461e61`); `gateway/run_api.py:671-679` (a redeemed
  `interactive` ticket is an operator, a `worker-adoption` one is not; `:683-691`);
  `gateway/runtime_bootstrap.py:19` (`worker-adoption` carries only `worker:adopt`);
  `hermes_cli/web_routers/chat_ws.py:739` (every `/api/ws` socket runs with `operator=True`;
  `:749`); `hermes_cli/plugin_rpc.py:35-42` `register_rpc` (a name and a handler only).
- The runtime table moves to `dashboard/runtimes.py`, which `plugin_api.py` loads once per process
  under one fixed module name, so the plugin package and the dashboard API file share one poller
  per data directory. It is not in shelf-core: only the Hermes host uses it.
- Each backend still talks only to its own loopback CAO. Hermes only: Kiro Crew has no
  multi-machine API.

#### Kiro Crew does not change

- What this phase changes in shelf-core's backend is a host option (`cao_shelf/options.py`,
  `HostOptions`), off by default, or a Hermes-only module (`served.py`). The Hermes
  host turns every option on in one place (`dashboard/plugin_api.py`, `OPTIONS`), for its REST
  routes and its RPC door. Kiro Crew's server (`http.App`) turns none on, so each of its answers,
  codes, texts, timeouts and connects is as on `main`.
- Kiro Crew's page, bundle, inputs stamp, README and tests are as on `main`, and so are the shared
  page sources (`shelf-core/ui`) and the schemas its page types are generated from. The Hermes
  additions to the contract are in api-contract.md, "Hermes only".
- The check: `main`'s own shelf-core tests pass against this package, the filesystem guard too (the
  owner lock is in the Hermes host, `dashboard/runtimes.py`).

#### The page

- The page reads `host.agents()` and `host.profileRoutes()`. With two or more machines it can
  read, or one that is not the machine its REST calls go to (`pageKindOf`: a machine that is not
  connected, not reachable or run as another profile does not count), it shows a section per
  machine. Each section is polled through `host.requestProfile` on that machine's route, and Start
  has a Machine field. Start takes a machine's adapter only while its route is the one
  `pickRoute` gives with the focus of now (`routeCurrent`); else the dialog reads the machines
  again first, calls nothing on the old route, and Start stays off until the new route's profiles
  are read.
- One page owner (`ui/src/owner.tsx`) that never unmounts holds the notice, each route's view, the
  dialog holds (Start, Stop and Settings), the open Stop, the tier choice and the open History and
  All history drawers by machine and profile. It also holds the cards' Ask and Answer drafts by
  machine and profile, CAO address, session and terminal (an Answer draft with the prompt it was written for), and each Ask
  on its way by machine, session and conductor, so a card mounted again by a switch between one
  machine and several keeps the text and offers no second Ask until the first settles. A read of a
  route that no longer shows a draft's session (or waiting terminal) ends that draft. With no
  focused agent the one-machine page's route is not known (the window's own profile is not told),
  so its drafts stay with its cards and do not follow a switch; a pending Ask is still held, by the
  window's own machine. A reply of an Ask or Answer clears the draft only if it is still the text
  that was sent (an Answer: for the same prompt), so a reply that comes after a switch keeps what
  was typed since. The key is the machine and profile (`placeKey`): Hermes lists one route per
  connection and profile, a machine section knows them from its route, and the one-machine page
  from the connection and profile its read went to, before the roster names that route. So nothing
  is moved when the route becomes known (a machine's routes are slow to read, also in the check in
  which a second machine connects) or the page switches kind, and a reply or a Stop plan that
  comes later finds its draft and its Stop where they were. The one-machine page's Stop uses that
  key; a section's Stop keeps its route key, as its adapter is that route's. Each view tells its
  reason under both keys it knows, so either Stop stays on across a switch on the same route.
- After the rebase on phase 2b, each section has that machine's tier buttons (one choice for the
  page), terminal status line, stale dimming, History and All history through its own adapter.
  The page has one NEEDS YOU count and one live region for every machine. Settings stays on the
  one-machine page.
- Forms on the one-machine page are pinned to the REST target they opened on: the window's own
  connection when no agent is focused. Every call of a card there (Ask, Answer and its question,
  History, Stop) and All history goes through one adapter pinned to the route of the read the
  cards came from, with that read's Stop key. It is refused after the focus moves, until a read of
  the new route replaces the cards. When that REST target is not connected, the one-machine page
  reads and sends nothing.
- The page's machine rules and text, and the Hermes backend's own error codes and stop outcome,
  are in `ui/src/shared/`, inside the Hermes page's inputs stamp. `shelf-core/ui` is as on `main`.

#### One owner per data directory

- Each profile's CAO Shelf data has one runtime. The RPC door refuses with `runtime_elsewhere` in
  a process that does not own it (a secondary profile with `plugins.isolation: in_process`), and
  with the runtime-unknown text when the Hermes version cannot tell.
- Under that, one process per data directory: the shared runtime table takes an exclusive OS lock
  on `plugin-data/cao-shelf/owner.lock` before it builds a runtime, and keeps it for the life of
  the process (`dashboard/runtimes.py` `own`, `runtime_for`). A standalone `hermes dashboard` or
  `hermes serve` beside the gateway (two processes, one directory) has one owner: whichever serves
  a call first. The other refuses every call with `runtime_elsewhere` and the owner's pid, and
  serves once the owner has exited (the OS drops the lock; `flock` may not hold on a network file
  system).
- A lock that fails for another reason (`ENOLCK`, `EOPNOTSUPP`) is refused the same way, with a
  text that names the OS error (fail closed), and keeps no descriptor. The acquisition is
  fork-safe: its own small lock is held across a fork, and a child closes every lock file it
  inherited.
- The lock is Hermes only: Kiro Crew's server (`http.App`) builds its own runtime and takes no
  lock, so two Kiro Crew servers on one data folder are not refused (#2075).

#### Profiles

- `other_profile`: on a URL connection that is not the window's own, a named profile other than
  the focused agent's gets no call, because a gateway call there runs as the gateway's own
  profile. The focused one is read over REST only.
- Every RPC answer names the profile it was served in (`served_profile`), and every RPC write
  names the profile it is for (`expect_profile`; `wrong_profile` when they differ). So a gateway
  launched as a named profile gets no write meant for another.

#### REST fallback, one door at a time

- A route whose gateway has none of the methods, or that refuses, is read over `pluginCtx.rest`
  only while that call goes to the route (the focused agent's machine and profile).
- On a route whose gateway refused RPC, writes stay on REST until a shelf read of the gateway
  answers.
- No call goes to the gateway while a REST call of the route runs, and none goes to REST while a
  gateway call runs. A call that can go to neither is not sent, and says so (`restBusy`).
- A write whose RPC refusal comes after its deadline, on the RPC adapter's clock, is not sent
  over REST: Hermes starts a call's deadline once its socket is open, and the page has stopped
  holding that write. It ends as a write with no reply, "not known"; a stop plan gets the
  refusal.
- Hermes Desktop throws a REST answer of 400 or more as an `Error` of `"<status>: <body>"`. The
  REST adapter reads a body that is the backend's envelope back with its status, so every code
  (`result_unknown` too) means on REST what it means on RPC. Any other body stays a plain failure,
  but for a Start: a REST Start that fails without the envelope (Desktop's 30 s deadline, a
  transport error, a proxy's 5xx) is `result_unknown`, so the record of Starts holds (pr-review
  F2). A plain 4xx stays a known failure: Hermes refused it before the plugin ran.

#### Unknown outcomes

- A write CAO got but did not answer is `result_unknown` on both Hermes doors (the
  `result_unknown` host option). A Hermes refusal before
  the handler ran, or a call that never left, keeps its own reason.
- A pending Start keeps its body, key and route. An unknown Start closes its dialog with the
  shelf-core text to check the shelf, and is not sent again with its key (CAO does not keep the
  key once that session is deleted).
- The page owner holds one Stop operation at a time from the moment Stop is pressed, and shows its
  plan read with Cancel.
- With the `write_bounds` host option, shelf-core bounds the stop lock wait and runs the ask
  budget on a monotonic clock, and each read
  before the ask's post ends within the time left. An RPC answer's wait for the terminal's answer
  lock and its checks end within 24 s, inside the page's deadline, or nothing is typed.

#### The write expiry

- Every RPC answer carries the backend's wall clock (`served_at`, ms). The page keeps each route's
  offset to its monotonic clock and the round trip. Every RPC write carries `expires_at` in that
  backend clock, no later than when the page gives up (less half the round trip and 1 s). A write
  before the page read that clock is not sent.
- `served.expiry_of` refuses a past one before any CAO call (`request_expired`). `Actions` makes
  each CAO call of the write only if it can end by then (12 s a call, 32 s a Start), so a queued
  write sends nothing to CAO after the page gave up, with two limits: a jump of the backend's wall
  clock moves that time, and a suspend or pause between the last check and the send lets that
  send go out late (CAO takes no deadline, so the check and the send stay two steps).
- The deadline and its checks run on one clock that counts a system suspend (`served.monotonic`:
  `CLOCK_BOOTTIME` on Linux, `CLOCK_MONOTONIC` on macOS, else `time.monotonic`; Python's
  `time.monotonic` stops while the machine sleeps). The Hermes host gives it to `Actions` and to
  its CAO writers, so a deadline that passed in a suspend refuses the send after the resume. Kiro
  Crew keeps `time.monotonic`. A socket's own waits do not count a suspend: a request already on
  the wire when the machine sleeps is not known, as any request CAO does not answer in time.
- A stop or a stop plan with no room for its first CAO call is refused (`409 request_expired`,
  no results), also when its wait for another stop used up that room. Only a stop that has
  started marks the sessions it has not stopped yet `not stopped`.
- The backend checks the expiry again after the connect and before each send of a call (the
  headers, then each part of the body; the writer is built first, and the absolute deadline goes
  with the call). Past it before any byte went out, nothing is sent (`request_expired`); past it
  after the headers went out, the rest is not sent and the write is not known
  (`result_unknown`). Each send waits at most the time left; one that runs out of time is not
  known too. It reads its monotonic clock before its wall clock. No call with a
  deadline resolves a name: `localhost` is resolved once per process (the settings reads too),
  and each call connects to its loopback number, with the same `Host` (the `loopback_numbers`
  host option).
- A request CAO got in time can still take effect later (an accepted answer is typed, a stored
  inbox message is delivered), so the not-known texts name no time.
- REST writes take no `expires_at`.

#### The record of Starts

- One record of the page's Starts (`ui/src/starts.ts`): module state of the page bundle, so it
  outlives navigation, reopening and a change of page kind.
- A Start is recorded with its machine (connection). Start is off on that whole machine, every
  profile, while a Start there is in flight or not known. A known outcome resolves it at once.
- No read ends a held Start: CAO cannot say that a Start is over, and the page cannot tell which
  CAO a profile's backend sent it to (its `cao_url` can change in Settings, and `localhost` and
  `127.0.0.1` can be one CAO).
- A Start pressed on a held machine is refused with the held text, and nothing is sent or
  recorded (the focus can move there after the page last drew its Start button).
- Once the start's time ran out (its expiry), the page waits for a list read after it, on the
  machine's own clock (an answer after the expiry can carry a snapshot read before it). A read's
  time is when it was sent. The first answer to a read of that machine (any route) sent after
  the expiry gives a mark: its `served_at`, the backend's wall clock as it answered. An answer of
  that machine that reached CAO with `last_good_at` (when the poller's last good read of CAO
  began) at or after the mark makes the machine offer **Start anyway**, with the text that says
  to check the shelf first and that the start may still have made a session. The click ends the
  holds on that machine. The routes of one machine share its clock, and the page's clock is never
  compared with it, so skew does not matter. `generated_at` is not the answer's time: a good
  snapshot has `generated_at == last_good_at`, and the poller serves that copy unchanged.
- Only a shelf answer the page shows counts: the Hermes poll hook (`ui/src/shared/useShelf.ts`)
  passes on each answer the shared hook took (`shelfShown`). A poll that a newer read replaced is
  dropped there, so its answer marks nothing.
- The REST shelf route sends `served_at` too (`served.stamped`), so the mark comes over either
  door (the one-machine page, the REST fallback). The page reads a REST answer's `served_at` for
  this mark only: it sets no write clock, ends no gateway refusal, picks no door, and REST writes
  take no `expires_at`. A backend without it (`main`'s) gives no mark: the machine says its
  answers carry no clock, and the way out is a new load of the plugin (**Reload desktop
  plugins**, or a restart), which starts with no Starts.
- On a Hermes Desktop without `host.agents`, the one-machine page keeps its Starts in the same
  record, under one local key.
- The same record holds an Answer by machine and terminal from its send: an RPC Answer whose
  call got no reply may still wait in the gateway and run until its `expires_at`, after the
  backend's 30 s `already_answered` guard of a second answer has ended. No other answer to that
  terminal is offered or sent, on any card or page kind, until its reply comes (any reply, the
  backend's own `result_unknown` too: its handler is done), or else, for a call that went out
  over RPC with an `expires_at`, until the page's deadline of that call (51 s from the send),
  which comes after that `expires_at`. A REST answer (the one-machine page, the REST fallback)
  carries no `expires_at` and its handler has no expiry, so it is held until its call settles,
  with no deadline of the page's; Hermes Desktop ends a REST call after 30 s.
- Limit: CAO cannot tell a caller that a Start is over. Its creation worker can run after the
  page's deadline, and its request key lives only with the session it made. And CAO answers a
  listing that failed inside as `200 []`. So the shelf the user checks before **Start anyway** is
  evidence, not proof (#2075).

---

## 8. Decisions

| # | Decision | Status | Decided |
|---|----------|--------|---------|
| 1 | **Consent step for remote control.** | **Decided.** Both gates: the installer prints the risk and requires `--accept-relay-risk` to create the relay profile. The UI shows the risk again on each relay creation (`acknowledge_risk: true` in the API, `check_risk_acknowledged`). | Without a flag, a user who runs `install.sh` without reading creates a relay profile they did not intend. With both gates, the user sees the risk twice: once at install, once at first use. |
| 2 | **Relay model (Hermes).** | **Decided.** The CAO session defines the model; the Hermes relay never picks its own. The conductor must have a model — no model, no attach (`relay_model_missing`). At attach, the backend reads the conductor terminal's `model` from CAO and passes it to `session.create`. No `--relay-model`, no profile-default fallback. An undecidable model that passes `session.create` but fails at the first turn is cleaned up. A `/model` switch in the relay chat is restored to the conductor's model automatically (§3.10.4); restore failure ends the relay. Kiro Crew's relay model is unchanged (§3.10.7, decision 4). | The model follows the work, not the relay profile. A session started with `claude-haiku-4.5` gets a cheap relay; one started with `claude-sonnet-4.5` gets a capable one. The user picks the model once, in the Start dialog. |
| 3 | **Page-closed relay behaviour.** | **Decided.** With Option W (§3.2), the backend drives every relay RPC through the dashboard WebSocket, which runs for the lifetime of the `hermes serve` / `hermes dashboard` process, independent of the desktop page (`hermes_cli/web_server_app.py:170-179`). Attach, end, takeover, model-restore, and transcript reads all work with the page closed. Only the user chatting with the relay agent (typing in the composer, §3.9) needs the page open: `host.openSession` navigates the UI. No queueing is needed. | The relay is fully operational whenever the dashboard process is running. The only page dependency is the user's own chat interaction. |
| 4 | **Kiro Crew relay model.** | **Open.** Should Kiro Crew's relay also take the conductor's model from CAO? Today the relay uses the agent's model (`"model": "auto"` in `cao-remote-control.json`, `--relay-model`, `apps.cao-shelf.model`). Changing it needs: (a) confirm that Kiro Crew's `/api/chat/slots` accepts a model field (unverified — `GatewayClient.create_slot` sends only `name`, `title`, `agent`, `agent_kind`); (b) remove the documented `--relay-model` installer flag. This design does not change Kiro Crew's relay model (§3.10.7). | A unified rule ("the CAO session always defines the relay model") is simpler. But it requires a Kiro Crew slot API change and removes a flag users may rely on. |
| 5 | **Upstream plugin API for profile sessions.** | **Open.** Option W (§3.2) uses four private Hermes internals: `_server_internal_ws_url` (`hermes_cli/web_server_chat.py:606-626`), `internal_ws_credential()` (`hermes_cli/dashboard_auth/ws_tickets.py:74-81`), `consume_internal_credential()` (`hermes_cli/dashboard_auth/ws_tickets.py:84-94`), and `_ws_auth_reason` (`hermes_cli/web_server_chat.py:204-367`). The `?internal=` query parameter (`hermes_cli/web_server_chat.py:288-298`) is the protocol detail that carries the credential. None of these are part of the plugin SDK — a Hermes update can rename or remove them (read at commit `851cb2d820`). The adapter module and `relay_host_unsupported` error (§3.2) limit the blast radius, but coupling remains. **Ask Hermes upstream:** should the plugin SDK expose a supported API for a backend plugin to open a WebSocket to a sibling profile's gateway? For example, `PluginContext.open_profile_session(profile, params)` returning a synchronous RPC handle. This would replace all four internal imports with one SDK call. | A supported API removes the coupling risk and makes the design forward-compatible. Without it, every Hermes update requires verifying the internals still exist. |
