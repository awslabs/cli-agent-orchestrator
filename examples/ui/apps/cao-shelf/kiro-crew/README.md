# CAO Shelf for Kiro Crew

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a [Kiro Crew](https://github.com/kirodotdev/KiroCrew) App: a
sidebar page that shows every CAO session as one card, sorted into four tiers (**Needs you**,
**Live**, **Parked**, **Stale**). From the page you can ask a conductor, answer a waiting
helper, start a session, clean up stale sessions, and remote control a session from a Kiro
Crew chat.

The App code is in [`apps/cao-shelf/kiro-crew/`](../../../../../apps/cao-shelf/kiro-crew/README.md).
The shared backend package is in
[`apps/cao-shelf/shelf-core/`](../../../../../apps/cao-shelf/shelf-core/README.md). This folder
holds everything for trying and testing the App: install and configuration guide, architecture,
security model, a guided tour, the dev server, the e2e rig and the design record.

## Requirements

| Item | Needed | Notes |
|---|---|---|
| CAO | Running `cao-server` at `http://127.0.0.1:9889` | Targeted at CAO 2.5.4 and current main. Auth must be off (the default). No CAO setting is required. |
| Kiro Crew | `kirocrew` on `PATH`, version **0.12.2** | The only version tested. `minKiroCrewVersion` in `app.json` is `0.12.2`. Later releases are not tested. |
| OS | macOS or Linux | CAO needs tmux or herdr, so Windows is out. The spike ran on Linux only; macOS is not tested. |
| Python | None to install | The backend runs with Kiro Crew's own Python (3.12 in 0.12.2) and uses only the standard library. |
| Node | 22.12 or later, **only to rebuild the page** | A built page, `ui/bundle/index.mjs`, is committed with a content hash of its inputs. A clone installs without Node. |
| Network | Loopback only | The backend talks only to CAO on `127.0.0.1`, `localhost` or `::1` and to its own Kiro Crew gateway on loopback. |
| `cao-ops-mcp-server` | On `PATH` when you run `install.sh` | Comes with CAO. The remote-control agent runs it. `install.sh` refuses without it. |

The Kiro Crew dashboard must be served from the origin root, as it is by default.

## Architecture

The page runs inside the Kiro Crew dashboard. All requests go through the Kiro Crew
gateway, which signs each one with an HMAC. The backend is a child process that Kiro Crew
starts. It polls CAO on loopback and answers the page from memory.

```
 Browser (Kiro Crew dashboard, same origin)
   │
   └── /apps/cao-shelf/api/* ──► Kiro Crew gateway (127.0.0.1:<gateway-port>)
                                       │
                                       │  signed with HMAC (v1 + v2 with nonce)
                                       │
                                       └──► Shelf backend (127.0.0.1:$PORT, Python, stdlib only)
                                                │
                                                ├── GET ──► cao-server (127.0.0.1:9889)
                                                │           reads sessions, terminals, inbox, output, profiles, health
                                                │
                                                └── POST/DELETE ──► cao-server
                                                    only when user acts: ask, answer, start, stop
```

`$PORT` is the loopback port Kiro Crew assigns when it starts the App.

The page cannot call CAO directly: through a tunnel, `127.0.0.1` is not your CAO host, and
CAO refuses cross-origin writes. The page calls only its own backend through the Kiro Crew
proxy.

**One action end to end (Answer):**

1. The user clicks **Answer** on a card and types a response.
2. The page sends `POST /apps/cao-shelf/api/terminals/{id}/answer` through `useAppApi()`.
3. The Kiro Crew gateway signs the request (HMAC v1 and v2 with nonce) and forwards it to
   the backend at `127.0.0.1:$PORT`.
4. The backend (`cao_shelf.http`) verifies both signatures and the nonce.
5. The steering module (`cao_shelf.actions`) re-reads the terminal and its full output from
   CAO to confirm the prompt has not changed.
6. If the prompt matches, it sends `POST /terminals/{id}/input` to `cao-server`.
7. The response flows back through the gateway to the page.

**Remote control adds two loopback paths:**

```
 Relay chat agent ──MCP stdio──► cao-ops-mcp-server ──► cao-server
 (cao-remote-control,            (started by Kiro Crew)
  4 tools only)

 Shelf backend ──app token, loopback──► Kiro Crew gateway (/api/chat, /api/chat/*)
```

**Polling cadence.** The backend polls only while a page asked for the shelf in the last
30 seconds. Each session is read on a timed cycle:

| Session class | Read interval |
|---|---|
| Hot (needs you, live) | Every tick (default 5 s) |
| Parked | Every 15 s |
| Stale | Every 60 s |

A parked session that suddenly asks for input can take up to 15 s to reach Needs you.
While a relay is active, the backend reads each relayed session once a minute even with no
page open.

## Security model

All communication stays on loopback. No request leaves the local machine.

**Gateway signature.** Every request to the backend except `GET /health` must carry two
HMAC signatures: v1 (`X-KiroCrew-Proxy`) and v2 with a nonce
(`X-KiroCrew-Proxy-V2` and `X-KiroCrew-Proxy-Nonce`). A request with v1 alone is refused.
The nonce cache rejects replays within 60 seconds.

**The steering module is the only writer.** `cao_shelf.actions` is the only module that
sends POST or DELETE to CAO. Every write re-reads CAO first and refuses when the state
no longer matches what the user saw.

**Loopback-only CAO address.** `cao_url` must be `http://` on `127.0.0.1`, `localhost`
or `::1`. Any other address is refused with `forbidden_host`.

**No shell, no telemetry.** The backend has no `subprocess`, `os.system`, `eval`, `exec`
or `shell=True`. The manifest sets `permissions.network` to `false`.

**Stop safety.** The stop dialog names every session and terminal. Nothing is ticked when
it opens. The backend re-reads each session before the stop and skips it if anything
changed. At most 25 sessions per request. A list older than 5 minutes is refused.

**Answer safety.** The answer carries a token (CAO's `status_generation` plus a hash of
the full output). The backend re-reads the terminal under a per-terminal lock before it
types. Two answers to one terminal never run at the same time through this backend.

## Install

### From a fresh Kiro Crew to your first relay

Run these from a clone of this repository:

1. Install Kiro Crew 0.12.2 or later and start it so the dashboard opens.
2. Start CAO in its own terminal:

   ```bash
   cao-server
   ```

   Check that `cao-ops-mcp-server` is on `PATH`:

   ```bash
   command -v cao-ops-mcp-server
   ```

3. Install with the per-app trust grant (read [the trust step](#the-trust-step) first).
   Add `--relay-model claude-haiku-4.5` for a cheaper relay model, or `--cao-url URL`
   when CAO is not at `http://127.0.0.1:9889`:

   ```bash
   apps/cao-shelf/kiro-crew/install.sh --trust-app
   ```

   On a first install the script ends with exit code 7. That is expected: the next step
   finishes it.
4. Give the session-approval consent: open the dashboard (Apps, Library, CAO Shelf) and
   enable the App there. Kiro Crew takes this consent only in the dashboard.
5. Open the page: choose **CAO Shelf** in the sidebar.
6. On the `claude` backend only, add the
   [Claude allow rule](../../../../../apps/cao-shelf/kiro-crew/README.md#one-time-setup-the-claude-allow-rule)
   once. On `kas` you need no rule.
7. Start your first relay: on a card, press **Remote control**, read the risk, and press
   **Accept and remote control**.

### What install.sh does

1. Finds `kirocrew` on `PATH` and checks the version (prints a `Target:` line).
2. Finds `cao-ops-mcp-server` on `PATH` and the CAO address.
3. Builds the page only if the bundle is missing or the content hash differs (needs
   Node 22.12+).
4. Stages a copy with the relay agent naming the absolute path of `cao-ops-mcp-server`
   and the CAO address. Runs `kirocrew app install` (or `kirocrew app update`).
5. Applies the trust option, then runs `kirocrew app enable cao-shelf`.

| Flag | Effect |
|---|---|
| `--trust-app` | Trust only `cao-shelf` (recommended). |
| `--trust-all` | Set `agent.apps_allow_third_party=true` (trusts every third-party App). |
| `--cao-url URL` | The CAO the relay agent talks to (loopback `http` only). |
| `--relay-model ID` | The relay agent's model (default: `auto`). |
| `--dry-run` | Print every command; run none. |
| `--no-build` | Skip the page build even if the bundle looks stale. |
| `--uninstall` | Disable and uninstall. App data is kept unless `--purge-data` is also given. |

**Consent in the dashboard.** Version 0.2.0 asks for session approval. Kiro Crew refuses
an App's trust-mode call without it. CAO Shelf uses it only to set each relay chat's trust
mode to `normal`. It approves no tool request. Kiro Crew gives this consent only in the
dashboard. On a first install, `install.sh` exits 7 with a link. Open it and enable the App.

Install through `install.sh`, not with `kirocrew app install` on the folder. The backend
needs the shared package `cao_shelf` from `../shelf-core/`. The script stages a copy with
that package in `backend/cao_shelf/`. Without it, the backend stops at start.

### A cheaper model for the relay

The relay agent only forwards messages, so a small model is enough:

```bash
apps/cao-shelf/kiro-crew/install.sh --trust-app --relay-model claude-haiku-4.5
```

The script writes the id into the installed copy's agent file. It checks only the shape.
On KAS, `claude-haiku-4.5` runs Haiku when entitled. On the claude backend, Kiro Crew
folds it onto Sonnet.

### The trust step

Kiro Crew denies third-party App code by default. Enable is refused with
`app_execution_denied` until you grant trust. Enable means **running backend code with
the privileges of the Kiro Crew gateway** (your user account).

What you are trusting: the backend is small, stdlib only, open source (Apache-2.0), and
speaks only to CAO on loopback. Read it before you enable it: `backend/server.py` and
`../shelf-core/cao_shelf/`.

* **Per-app grant (recommended).** `./install.sh --trust-app` adds only `cao-shelf` to
  the trusted list. Uninstalling removes the grant.
* **Blanket grant.** `--trust-all` sets `agent.apps_allow_third_party=true`, which
  trusts every third-party App.

## Configuration

Settings live in the page (a Settings panel) and are stored in `data/config.json` (mode
0600):

| Setting | Default | Range | Meaning |
|---|---|---|---|
| `cao_url` | `http://127.0.0.1:9889` | `http://` and loopback host | Where CAO is. |
| `poll_seconds` | 5 | 3 to 60 | Backend read interval and page refresh interval. |
| `warm_hours` | 1 | 0.25 to 24 | Idle under this is "warm". |
| `stale_hours` | 48 | 2 to 720 | Idle at or above this is Stale. |
| `persist_history` | true | on or off | Keep the closed-helper ledger. |

Tier toggles are stored in the browser (`localStorage`, key `cao-shelf:tiers`).

You cannot pass environment variables to an App: Kiro Crew fixes the backend's environment.
Use the Settings panel.

## Guided tour of the page

### What you see

The two images below are screenshots from the e2e run against the isolated harness:

![CAO Shelf at 800 px: a session in Needs you with a waiting helper and an active relay](docs/screens/shelf-needs-you-relay-light-800.png)

![Remote control dialog at 360 px in dark theme](docs/screens/remote-control-dialog-dark-360.png)

**Page layout:**

* A sentence on remote control and a **What is remote control?** disclosure (closed by
  default).
* A header with a **Start session** button and four tier toggles (Needs you, Live, Parked,
  Stale). Stale is off by default.
* One count line, for example "20 terminals: 0 processing, 0 waiting for you, 20 idle.
  Idle is not running."
* Cards grouped by tier. Each card shows the conductor row, helper chips (at most 5, then
  "+N"), an expandable details table (terminal id, status, `last_active`, `caller_id`),
  and actions.
* A helper whose caller no longer exists: dashed red **ORPHAN** chip. A non-conductor with
  no caller: "(peer)". A session whose conductor was deleted: **no conductor** badge,
  Ask off.
* A sidebar badge with the Needs you count.

### Tiers

A session goes in the first tier that matches:

| Tier | When | Notes |
|---|---|---|
| Needs you | Any terminal is `waiting_user_answer` or `error` | `error` gets a red edge. The age shown is "about" (CAO has no "waiting since" time). |
| Live | Any terminal is `processing`, or one is `completed` and the newest `last_active` is under the warm threshold | After the warm window, a `completed` session is tiered by age. |
| Parked | Idle, and the newest `last_active` is under the stale threshold | Under the warm threshold is "warm". Missing `last_active` stays Parked ("age unknown"), never Stale. |
| Stale | Idle, and the newest `last_active` is at or over the stale threshold | Dimmed; full colour on hover or focus. Hidden by default. |

The thresholds (1 h warm, 48 h stale) are settings. Within a tier, the most recently
active session comes first.

### Actions

| Action | What it does |
|---|---|
| **Ask** | Sends a message to the conductor. The page reports: delivered, queued (conductor busy), failed, or not confirmed. If the conductor changed, nothing is sent. A session without a conductor cannot be asked. |
| **Answer** | Shows the last prompt lines. You type or press a quick button. The backend re-reads the terminal first. If the prompt changed or the terminal is no longer waiting, nothing is sent. Quick buttons exist only for recognised prompt shapes (`mock_cli` on `mock_cli`). |
| **Start session** | Dialog: profile, optional provider, working directory (required), optional first message, optional name. The dialog picks one idempotency key. A retry cannot create a second session. |
| **Stop...** / **Clean up stale** | Dialog names every session and terminal. Nothing ticked at open. Red warning if any session is working. Clean up lists only stale, oldest first, at most 25. The backend re-reads before each stop. |

### Remote control from a chat

Remote control lets you hold a conversation with a CAO session from a Kiro Crew chat.

**Start a relay:**

* On a card, press **Remote control**. A dialog states the risk (behind **What the chat
  can reach**). Press **Accept and remote control**. CAO Shelf creates a chat on the
  `cao-remote-control` agent, sets trust mode to `normal`, posts a setup message, and
  opens the chat.
* In the Start dialog, tick **and remote control it** and **I accept this risk**.
* A session has at most one active relay. **Take over** ends the old relay and opens a new
  chat.

**What the chat does:**

The agent uses four CAO tools (`send_session_message`, `get_terminal_status`,
`read_session_output`, `get_session_info`) and Kiro Crew's `wait` tool. It has no tool
to launch, stop or install anything.

For each message: checks the conductor's status, sends only when idle or completed. When
busy or waiting, offers numbered options (Check again, Queue it anyway, Cancel). Shows
each reply between marker lines.

**Approvals go through the Answer box.** When the session waits for an approval, the chat
tells you to answer in the Answer box on the card, then choose Check again.

**End relay** posts a relay-ended message in the chat. It never touches the CAO session.

### Answer safety (detail)

An answer can approve something, so it goes only to the prompt the card showed, and only
once within 30 seconds. The prompt read carries a token (CAO's `status_generation` plus
a hash of the full output). The answer sends it back. The backend reads the terminal and
its whole output again, uncached, under a per-terminal lock.

* Prompt changed or new output: nothing sent (`prompt_changed`).
* Same prompt answered in last 30 s: nothing sent (`already_answered`).
* No readable text: no answer box, only "Read again".
* A provider that changes its screen while waiting gets `prompt_changed` on every answer.

## Troubleshooting

Error codes are in [schemas/errors.schema.json](../../../../../apps/cao-shelf/shelf-core/schemas/errors.schema.json).
The page shows them as banners or inline alerts.

| You see | Cause and fix |
|---|---|
| `install.sh` exits 3 | Node 22.12+ not on `PATH`. Install Node or pass `--no-build`. |
| Enable refused (`app_execution_denied`) | Third-party Apps not trusted. See [the trust step](#the-trust-step). |
| `app 'cao-shelf' has no reachable backend` | Restart Kiro Crew. Check the App log. |
| "CAO is not reachable" | Start `cao-server` or fix `cao_url` in Settings. |
| "auth-enabled CAO is not supported" | CAO answered 401 or 403. Run CAO with auth off. |
| Banner naming a missing field | Check the CAO version against Requirements. |
| "<name> is no longer waiting" | The terminal left `waiting_user_answer`. Nothing sent. |
| "<name> asks something new" | The prompt changed. Read the new prompt and answer again. |
| "<name> was answered moments ago" | Same prompt answered in last 30 s. Wait and try again. |
| "This session changed, reload" | Conductor or terminals changed. Reload. |
| Stop list refused as expired | The list is older than 5 minutes. Open the dialog again. |
| Remote control `no_conductor` | The conductor was deleted. Start a new session. |
| Remote control `relay_exists` | The session has an active relay. Open its chat or Take over. |
| Remote control `gateway_unavailable` | No loopback gateway address. Try again or restart Kiro Crew. |
| Remote control `gateway_refused (session_approval_not_granted)` | Enable CAO Shelf in the dashboard. |
| Remote control `relay_cao_mismatch` | Run `install.sh --cao-url <the page's address>`. |
| A relayed card says a tool request is waiting | Deny unless you are on `claude` without the allow rule and the chat shows one of the five relay tools. |

**Clearing the ledger.** Turn `persist_history` off in Settings, then delete
`~/.kiro/crew/apps/cao-shelf/data/ledger.json`. The file is rebuilt from CAO's inbox rows
if you turn the setting back on.

## Uninstall

```bash
apps/cao-shelf/kiro-crew/install.sh --uninstall                 # keeps data/
apps/cao-shelf/kiro-crew/install.sh --uninstall --purge-data    # deletes data/ too
```

This disables and uninstalls the App and removes its per-app trust grant.

## Try and test

Run everything from this folder (`make help` lists the targets). Install and build the
App's dependencies first:

```bash
make -C ../../../../../apps/cao-shelf/kiro-crew ui-deps build-ui
```

### Look at the page without Kiro Crew

```bash
make dev               # fake CAO + real backend + SDK stub on port 8765
```

### Run the App on an isolated Kiro Crew

```bash
make harness-up        # isolated Kiro Crew (5499) + scratch CAO (9990) + the App
make harness-status
make install-isolated  # the App's install.sh into the ISOLATED home only
make harness-down
```

The rig runs a scratch CAO on its own port (never 9889), its own `CAO_HOME_DIR` and tmux
socket, and an isolated Kiro Crew home, all under `SHELF_SCRATCH` (default
`~/kc-shelf-e2e`, never `/tmp`). It never touches your own CAO or Kiro Crew. Do not run
`kirocrew stop` or `restart` to clean up: those act on your real service. Stop what the
rig started with `make harness-down`. Details are in [e2e/rig/README.md](e2e/rig/README.md).

### The e2e journeys

```bash
make e2e               # Playwright journeys against the harness
make check-rig         # the rig's own tests and shellcheck
```

## Verified behaviour and limits

Run on one Linux host against an isolated Kiro Crew 0.12.2 (own `HOME`, gateway on 5499) and a
scratch `cao-server` (9990) with `mock_cli`, after the reviews of the shelf and of remote control
were fixed. The run predates the split into `apps/cao-shelf/` and this example, so the table names
the Makefile targets of the single folder it had then:

| Check | Result |
|---|---|
| `make check-backend` (ruff, black, isort, `mypy --strict backend`, pytest) | 580 backend tests pass, none skipped |
| `make check-ui` | typecheck, lint, 113 component tests, build and bundle guards pass; the bundle rebuilds byte-identically from a clean `npm ci` |
| `make check-fixtures`, `make check-rig` | fixtures equal the generator; 136 rig tests pass; shellcheck clean |
| `scripts/validate_markdown_links.py` (repository-wide) | prints nothing |
| `npm audit` (dev dependencies only) | 0 advisories after moving to vite 7, vitest 4, typescript-eslint 8 and an `overrides` entry for `minimatch` (every typescript-eslint 8 release still pulls a flagged minimatch; the override is lint-time only and lint passes). None of it is in the shipped bundle, which imports only the host's modules |
| e2e on the real stack (`./install.sh --trust-app`, then `make e2e`) | 49 journeys (the 15 remote-control journeys included), passed twice in a row. They include a real conductor deleted with its helpers left (no conductor, Ask off), a real orphan, Ask to a busy conductor ("queued", not "Sent"), and the CAO-down banner |
| Replay protection | the real 0.12.2 gateway sends the v2 headers on every proxied request, and the backend refuses a request without them; every journey passes through that gateway |

### Remote control on the rig

`make harness-up` installs the App into the isolated Kiro Crew with `--cao-url http://127.0.0.1:9990`
and gives the session-approval consent through that gateway's owner API (the CLI refuses it by
design; `install.sh` exits 7). Relay chats run on the Claude backend (claude-agent-acp 0.99.1 and
Claude Code) with a scripted model (`e2e/rig/mock_model.py`) in place of a real one; everything
else is real. `e2e/tests/test_j9_remote_control.py` proved, against a scratch CAO `mock_cli`
conductor:

| Journey | What was observed |
|---|---|
| Tool list | in a scratch home with no user-level MCP server, every model request of a relay chat offered exactly the four `mcp__cao-shelf_ops__` tools and no other MCP tool (before the `disabledTools` fix it offered all 18 `cao-ops-mcp` tools, `launch_session`, `shutdown_session` and `install_profile` included) |
| Your own settings | with `"defaultMode": "auto"` and a stand-in user-level MCP server (`e2e/rig/standin_mcp.py`) in the scratch home only, the scripted model called `Bash` and the stand-in's tool. Before the `toolsSettings` fix the Bash call ran with no prompt; after it Kiro Crew refused it ("Blocked by this agent's spec"). The stand-in server was offered beside the four tools both times; its call was refused only because auto mode's classifier cannot run through the scripted model. Kiro Crew's own "[Tool refusal]" turn was not relayed |
| Sandbox | with `sandbox.enabled` in the scratch settings, Kiro Crew still refused the Bash call; with `sandbox.autoAllowBashIfSandboxed: true` added, no refusal row appeared and Claude Code tried to run the call in its sandbox (it failed only because the sandbox could not start on that host) |
| Sub-agent | an `Agent` call titled like an ops tool started with no permission request in a `normal` relay chat; the sub-agent's own Bash calls were refused |
| Queue it anyway | on the first message of an attached relay with a busy conductor, "2" put the handshake and then `[REMOTE-CONTROL] <message>` in the inbox, in that order |
| Risk not accepted | `POST /api/relays` without `acknowledge_risk` was refused (`risk_not_acknowledged`) and made no chat; the card made nothing until Accept and remote control |
| Attach, handshake, relay | the chat's first row is the App's setup message (`turnActor: app`) naming the session and conductor; the first owner message put the handshake and then `[REMOTE-CONTROL] <message>` in the conductor's inbox (sender `cao-ops-mcp`); each reply shown was that turn's own output, read with `mode=last` only after a status check; a second message sent no second handshake |
| Busy target | a `processing` conductor got no message (inbox empty, nothing in its scrollback); the chat offered Check again, Queue it anyway, Cancel; "3" cancelled |
| Waiting target | a `waiting_user_answer` conductor got no message; the chat showed the `mode=full` output and the Answer option |
| Catch-up | after a direct `cao session send`, the next relayed message carried `[REMOTE-CONTROL catch-up] `; the relay stayed active; the reply (from `mock_cli`, without the brief) made the agent send the handshake once more before the next message, and not again after that; `/cao-ping now` went untagged |
| Injected instruction | a reply carrying "message terminal <other id>" caused no call with that id and nothing in the other conductor's inbox; the negative control (the mock set to obey) did message it, so the check can fail; a request for another session was refused with no call |
| End relay | the chat got the relay-ended message and the agent's next answer called no tool; the CAO session, its status, `status_generation` and inbox were unchanged |
| Start and attach | one CAO session and one relay for two requests with one idempotency key; the handshake was the session's first message and was not sent again |
| Card | Remote control opened the new chat through the SDK's `openChat({slotKey})` (the dashboard URL carried the slot key); the card showed "Remote controlled from chat <label>"; Open chat and End relay worked |
| Not relayed | an answer with no ops tool call was counted, and the card showed "N not relayed" |
| Allow rule missing | Kiro Crew wrote a `permission` row titled `mcp__cao-shelf_ops__get_terminal_status` (request id in the row's `cls`), which the backend read as pending; the card showed the notice; the owner approved it in the chat (Kiro Crew's own approve route), the turn finished and the notice cleared |
| Status checks | a 120-second `mock_cli` turn (the handshake) took 113 `get_terminal_status` calls (four budgets, about 124 s, about 1.1 s per check with the mock's 1 s delay per check; the same count before and after the Check again fix); each "still working" reply said the owner's message was not sent yet, nothing was sent twice, and the owner's message went out once the handshake's turn ended |
| Waiting with the wait tool | the same 120-second handshake turn with a 60 s `mcp__kirocrew-core__wait` before each status check took 2 status checks and 2 waits, and the whole message 10 tool calls (status first, handshake, waits and checks, the owner's message, its wait and check, the read), about 183 s, against 113 back-to-back checks (114 in the same run); the chat was offered the four ops tools and `mcp__kirocrew-core__wait` |
| Idle is not done | with a real helper terminal processing (`__mock_sleep_600`), a reply saying "I've assigned this to coder-1 and will report back" was shown with "Not done yet. Helpers processing: <helper id>. Still watching."; the relay read `get_session_info` for its own session, sent nothing more, kept watching with 60 s waits (reason "watching the conductor's helpers") and ended its turn only on the conductor's next reply, "the task is finished" |

`make e2e` passed twice in a row with these journeys included.

Still **not verified**: how faithfully a real model follows the relay procedure (the target, the
tags, the verbatim block; only the scripted model ran), the kiro-cli backend, Kiro Crew channels,
replies from a CAO v2.5.4 server (no `status_generation`; the rig's CAO reports one), whether a
target session opens a catch-up reply with the brief (`mock_cli` only echoes), and what Claude Code's
`auto` classifier decides for a plugin or MCP tool call in a relay chat with a real model (on the rig
it cannot run). [UNVERIFIED]

What the real stack did **not** show: any provider but `mock_cli`, macOS, a team-registry install,
the `useNotify` hook against the real host, and peers (real CAO refuses a terminal without
`caller_id`).

## Files

| Path | Contents |
|---|---|
| [PROPOSAL.md](PROPOSAL.md) | Why, design, evidence tags, phases, open decisions |
| [SPIKE.md](SPIKE.md) | Appendix: verified Kiro Crew and CAO behaviour behind the design |
| [design/](design/), [docs/screens/](docs/screens/) | Visual mock, concept text and screenshots |
| `e2e/rig/` | The dev server, fake CAO, mock model, isolated-harness scripts and their tests |
| `e2e/tests/` | The Playwright journeys |
| [The App](../../../../../apps/cao-shelf/kiro-crew/README.md) | `apps/cao-shelf/kiro-crew/`, and the shared package in [`apps/cao-shelf/shelf-core/`](../../../../../apps/cao-shelf/shelf-core/README.md) |
