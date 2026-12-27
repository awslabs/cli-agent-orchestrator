# CAO Shelf for Kiro Crew

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a [Kiro Crew](https://github.com/kirodotdev/KiroCrew) App. It is a
sidebar page that shows every CAO session as one card. Cards are sorted into four tiers:
**Needs you**, **Live**, **Parked** and **Stale**. From the page you can ask a conductor, answer a waiting helper, and start a session. You
can also clean up stale sessions and remote control a session from a Kiro Crew chat. The name is the picture: cards on a shelf, the busy ones in front and the
forgotten ones faded at the back.

It is a small, stdlib-only Python backend that polls CAO on loopback, plus a prebuilt React
page. CAO stays the source of truth: the App keeps no orchestration state of its own.

The Shelf is for operators who run many CAO sessions and open them rarely. CAO's own pages
group workers by profile and show idle terminals in a headline "running" count. The Shelf
instead:

* shows the **session** as the unit, with one conductor as its face and helpers under it;
* never calls idle "running"; it says "idle 2 h", computed from `last_active`;
* puts anything that needs an answer first, and fades sessions as they age;
* keeps closed helpers visible for a while in a History drawer, labelled as rebuilt from
  inbox rows.

For how it relates to `ui://cao/dashboard` and the Web UI, and why a custom App was built,
see [PROPOSAL.md](PROPOSAL.md) section 4.

The App code is in [`apps/cao-shelf/kiro-crew/`](../../../../../apps/cao-shelf/kiro-crew/README.md).
The shared backend package is in
[`apps/cao-shelf/shelf-core/`](../../../../../apps/cao-shelf/shelf-core/README.md). This folder holds everything for trying and testing the App. It has the install and
configuration guide, architecture, security model, and a guided tour. It also has the dev
server, the e2e rig, the Playwright journeys and the design record.

> **Status.** The backend, the page, the installer and the e2e rig were built and run
> together against an isolated Kiro Crew 0.12.2 and a scratch CAO. See
> [Verified behaviour and limits](#verified-behaviour-and-limits) for what was run and what was not.
> Items marked **[UNVERIFIED]** come from documentation or source reading, not live runs.

## Requirements

| Item | Needed | Notes |
|---|---|---|
| CAO | Running `cao-server` at `http://127.0.0.1:9889` | Targeted at CAO 2.5.4 and current main. Auth must be off (the default). No CAO setting is required: MCP Apps, AG-UI and the events surface can all stay off. |
| Kiro Crew | `kirocrew` on `PATH`, version **0.12.2** | The only version tested. `minKiroCrewVersion` in `app.json` is `0.12.2`. Pre-release `0.13.0-rc.1` is not targeted. Later releases are [UNVERIFIED]. |
| OS | macOS or Linux | CAO needs tmux or herdr, so Windows is out. The spike ran on Linux only; macOS is [UNVERIFIED]. |
| Python | None to install | The backend runs with Kiro Crew's own Python (3.12 in 0.12.2) and uses only the standard library. |
| Node | 22.12 or later, **only to rebuild the page** | A built page, `ui/bundle/index.mjs`, is committed with `ui/bundle/.inputs-sha256`, a content hash of its inputs (`ui/src`, `shelf-core/ui`, `package.json`, `package-lock.json`, `vite.config.ts`, `tsconfig.json`), so a clone installs without Node: `install.sh` compares that hash, not file times. `app.json` names it `"entry": "bundle/index.mjs"`: Kiro Crew resolves `ui.entry` relative to the App's `ui/` folder and serves `ui/bundle/index.mjs` (checked: `ui/bundle/index.mjs` as the entry makes the page fail to load with a 404). |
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

**Remote control adds two loopback paths** (diagram in
[How it talks to CAO](#how-it-talks-to-cao)).

**Polling cadence.** The backend polls only while a page asked for the shelf in the last
30 seconds. Each session is read on a timed cycle:

| Session class | Read interval |
|---|---|
| Hot (needs you, live, or parked under the warm threshold) | Every tick (default 5 s) |
| Parked | Every 15 s |
| Stale | Every 60 s |

A parked session that suddenly asks for input can take up to 15 s to reach Needs you.
While a relay is active, the backend reads each relayed session once a minute even with no
page open. In steady state the design budget is about 0.5 to 2 requests per second to CAO. For
comparison, CAO's Web UI Home page with 12 sessions does about 3.3 per second. The backend
tests measured this against a counting fake CAO.

## Security model

The Shelf backend talks only to CAO and its own Kiro Crew gateway on loopback. Relay chats
send relayed messages and replies to the relay chat's model provider (see [Privacy](#privacy)).

**Gateway signature.** Every request to the backend except `GET /health` must carry two
HMAC signatures: v1 (`X-KiroCrew-Proxy`) and v2 with a nonce
(`X-KiroCrew-Proxy-V2` and `X-KiroCrew-Proxy-Nonce`). A request with v1 alone is refused.
The nonce cache rejects replays within 60 seconds.

**The steering module is the only writer.** `cao_shelf.actions` is the only module that
sends POST or DELETE to CAO. Ask, Answer and Stop re-read CAO first and refuse when the
state no longer matches what the user saw. Start relies on its idempotency key while the
first session exists: after `result_unknown` (CAO got the Start, but its answer did not come),
check the shelf before you press Start again, since a repeat can then start a second session.

**Loopback-only CAO address.** `cao_url` must be `http://` on `127.0.0.1`, `localhost`
or `::1`. Any other address is refused with `forbidden_host`.

**No shell, no telemetry.** The backend has no `subprocess`, `os.system`, `eval`, `exec`
or `shell=True`. The manifest sets `permissions.network` to `false`.

**Stop safety.** The stop dialog names every session and terminal. Nothing is ticked when
it opens. The backend re-reads each session before the stop and skips it if anything
changed. At most 25 sessions per request. A list older than 5 minutes is refused.

**Answer safety.** See [Answer safety (detail)](#answer-safety-detail) below. The answer
carries a token. The backend re-reads under a per-terminal lock. Two answers to one
terminal never run at the same time through this backend. The lock and the record of
answered prompts live in this backend only. An answer sent through another backend (the
Hermes plugin runs its own) or typed straight into CAO is not covered.

## Install

### From a fresh Kiro Crew to your first relay

Run these from a clone of this repository, in the shell where you use `kirocrew`:

1. Install Kiro Crew 0.12.2 or later (see [Kiro Crew](https://github.com/kirodotdev/KiroCrew)) and start it the way its guide says, so the dashboard opens.
2. Start CAO in its own terminal:

   ```bash
   cao-server
   ```

   Check that `cao-ops-mcp-server` is on `PATH` (it comes with CAO); this prints a path when it is:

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
5. Open the Kiro Crew dashboard and choose **CAO Shelf** in the sidebar. Kiro Crew assigns
   the backend's loopback port when it starts the App (`"port": "auto"` in `app.json`), so
   you set no port.
6. On the `claude` backend only, add the
   [Claude allow rule](#one-time-setup-the-claude-allow-rule)
   once. On `kas` you need no rule.
7. Start your first relay: on a card, press **Remote control**, read the risk, and press
   **Accept and remote control**.

### What install.sh does

1. Finds `kirocrew` on `PATH` and checks the version is 0.12.2 or later (prints a `Target:` line naming the `HOME` and gateway port).
2. Finds `cao-ops-mcp-server` on `PATH` and the CAO address.
3. Builds the page only if the bundle is missing or the content hash differs (needs
   Node 22.12+; file times are not used, so a fresh clone needs no build).
4. Stages a copy of the App folder. The relay agent in the copy names the absolute path of
   `cao-ops-mcp-server` and that CAO address. `app.json` never declares the server. The
   script then runs `kirocrew app install` on the copy. If the App is already installed, it
   runs `kirocrew app update` instead (app data is kept). The copy goes under `$TMPDIR`, or
   under `~/.cache/cao-shelf-install` when `TMPDIR` is unset. It is removed at the end.
5. Applies the trust option, then runs `kirocrew app enable cao-shelf`.

The App folder's own `app.json` is not changed.

| Flag | Effect |
|---|---|
| `--trust-app` | Trust only `cao-shelf` (adds it to `agent.apps_trusted` and `agent.apps_trusted_local`). Recommended. |
| `--trust-all` | Set `agent.apps_allow_third_party=true` (trusts every third-party App). Never done without this flag. |
| `--cao-url URL` | The CAO the relay agent talks to (loopback `http` only). Default: `CAO_SHELF_CAO_URL` if set, else `http://127.0.0.1:9889`. |
| `--relay-model ID` | The relay agent's model. Default: `CAO_SHELF_RELAY_MODEL` if set, else `auto`. See [A cheaper model for the relay](#a-cheaper-model-for-the-relay). |
| `--dry-run` | Print every command; run none. |
| `--no-build` | Skip the page build even if the bundle looks stale. |
| `--uninstall` | Disable and uninstall. App data is kept unless `--purge-data` is also given. |
| `--purge-data` | With `--uninstall`: delete the App's `data/` folder too. |

**Consent in the dashboard.** Version 0.2.0 asks Kiro Crew for session approval. Kiro Crew
refuses an App's trust-mode call without it. CAO Shelf uses it only to set each relay
chat's trust mode to `normal`. It approves no tool request. Kiro Crew gives this consent
only in the dashboard, never from the command line. On a first install, and on an update
from 0.1.0, `kirocrew app enable` refuses with "asks to control your chats". `install.sh`
exits 7 with Kiro Crew's link to the App's page. Open it and enable the App. Run
`install.sh` again afterwards only if you change something.

Install through `install.sh`, not with `kirocrew app install` on the App folder. The App's
backend needs the shared package `cao_shelf`, which lives in
[`apps/cao-shelf/shelf-core/`](../../../../../apps/cao-shelf/shelf-core/README.md): `install.sh` stages
a copy of the App folder with the package in `backend/cao_shelf/` and installs that copy.
`kirocrew app install` or `app update --source` pointed at the App folder copies it without
the package. The App's backend then stops at start with "the shared package cao_shelf
was not found".

To rehearse without touching your own Kiro Crew, use the isolated rig
(`make -C examples/ui/apps/cao-shelf/kiro-crew install-isolated` from the repository root,
or `make install-isolated` from this folder; see [e2e/rig/README.md](e2e/rig/README.md)).

To pick up changes after you edit the App folder, run `install.sh` again. On an installed App
it runs `kirocrew app update` with a freshly staged copy. App data is kept.

### A cheaper model for the relay

The relay agent only forwards messages and copies replies, so a small model is enough:

```bash
apps/cao-shelf/kiro-crew/install.sh --trust-app --relay-model claude-haiku-4.5
```

The script writes the id into the installed copy's agent file; the App folder's agent keeps
`auto`. It checks only the id's shape, with Kiro Crew's model-name rule. Allowed: letters, digits,
`.`, `_` and `-`, starting with a letter or digit, with at most one trailing `[qualifier]`,
or a `provider/model` id. Anything else exits 2. On KAS, `claude-haiku-4.5` runs Haiku
when entitled; if the account is not served for a model, Kiro Crew does not use it. The relay stays on
its current model. Kiro Crew only logs a warning. On another backend such a model can
fail at the relay chat's first message. On the claude backend, Kiro Crew folds it onto
Sonnet.

Kiro Crew also has its own per-App model pin: Settings, Chat, Model, Apps, row
CAO Shelf (`apps.cao-shelf.model`). It applies while the agent's `model` is `auto`.

Kiro Crew keeps the model already set on an installed agent when it updates an App.
So `--relay-model` takes effect on a first install. On an App that is already installed, the script says so. Apply it with
`install.sh --uninstall` and then the install command again. App data is kept. You must
enable CAO Shelf in the dashboard again.

### The trust step

Kiro Crew denies third-party App code by default. Enable is refused with
`app_execution_denied` until you grant trust. Enable means **running backend code with
the privileges of the Kiro Crew gateway** (your user account).

What you are trusting: the backend is small, stdlib only, open source (Apache-2.0), and
speaks only to CAO on loopback. Read it before you enable it:
[`apps/cao-shelf/kiro-crew/backend/server.py`](../../../../../apps/cao-shelf/kiro-crew/backend/server.py)
and [`apps/cao-shelf/shelf-core/cao_shelf/`](../../../../../apps/cao-shelf/shelf-core/cao_shelf/).

Kiro Crew's sandbox is **not** relied on as a boundary. On the spike host, a backend in the
standard sandbox could still write outside its folder and reach loopback ports. The App's
own rules (see [What it never does](#what-it-never-does)) are the control.

* **Per-app grant (recommended).** `apps/cao-shelf/kiro-crew/install.sh --trust-app` adds
  only `cao-shelf` to `agent.apps_trusted` and `agent.apps_trusted_local`. Run in the
  isolated rig: the App enabled and its backend started. Uninstalling removes the grant,
  which is why the script applies trust after installing.
* **Blanket grant.** `--trust-all` sets `agent.apps_allow_third_party=true`, which
  trusts every third-party App, not only this one. `install.sh --trust-all` does exactly
  this and nothing else does.

If you revoke trust later, Kiro Crew stops the backend within one health-watch interval.
[UNVERIFIED]

## Configuration

Settings live in the page (a Settings panel) and are stored in `data/config.json` (mode
0600). A change may name any subset of the settings. If a change leaves `warm_hours` at or above
`stale_hours`, the change is refused and nothing is saved:

| Setting | Default | Range | Meaning |
|---|---|---|---|
| `cao_url` | `http://127.0.0.1:9889` | `http://` and host `127.0.0.1`, `localhost` or `::1` | Where CAO is. Anything else is refused with `forbidden_host`. |
| `poll_seconds` | 5 | 3 to 60 | How often the backend reads CAO and the page asks the backend (the shelf carries it as `interval_seconds`). |
| `warm_hours` | 1 | 0.25 to 24 | Idle under this is "warm". |
| `stale_hours` | 48 | 2 to 720 | Idle at or above this is Stale. |
| `persist_history` | true | on or off | Keep the closed-helper ledger (see [Privacy](#privacy)). |

Tier toggles are stored in the browser (`localStorage`, key `cao-shelf:tiers`) and are
the only thing the page remembers there.

You cannot pass environment variables to an App: Kiro Crew fixes the backend's environment.
Use the Settings panel. If CAO runs with `CAO_ALLOWED_HOSTS` that excludes `127.0.0.1`,
CAO answers 400 to the backend; the default allows it.

## Guided tour of the page

### What you see

The two images below are screenshots of the running App inside Kiro Crew 0.12.2. The e2e
run (`e2e/tests/test_screens_restyle.py`) took them against the isolated harness with scratch
sessions. The first shows a session in Needs you with a waiting helper and an active relay
whose tool request waits. The second shows the Remote control dialog on a phone-width screen
in the dark theme.

The page is built from Kiro Crew's own App Kit controls and colour tokens. It follows the
dashboard's theme, including dark mode and theme packs. The e2e run saves the full set under
`e2e/artifacts/screens/`. That set covers 360 and 800 px, light and dark, plus the CAO-down
banner, an orphan, a session without a conductor and the remote-control explainer open.
Only these two are committed:

![CAO Shelf at 800 px: the remote control sentence and its closed disclosure at the top, a session in Needs you with an approval question, an active relay and the pending-request notice](docs/screens/shelf-needs-you-relay-light-800.png)

![Remote control dialog at 360 px in dark theme](docs/screens/remote-control-dialog-dark-360.png)

**Page layout:**

* Near the top, one sentence on what remote control means and a **What is remote control?**
  disclosure, closed by default. Behind it: the chat is tied to one CAO session. Your messages go to its conductor tagged
  `[REMOTE-CONTROL]`. A `/` message goes untagged. Replies come back to the chat. The relay
  agent reads the replies to judge progress (idle does not mean done, since helpers may still
  work). It checks back with pauses and reports. You can keep typing to the session directly.
  Your next chat message then carries `[REMOTE-CONTROL catch-up]` so the reply opens with a
  brief. End relay stops the chat, never the CAO session. It also explains how to start one. The texts are in
  [api-contract.md](../../../../../apps/cao-shelf/shelf-core/api-contract.md#remote-control).
* A header with a **Start session** button and four tier toggles (Needs you, Live, Parked,
  Stale). When there are no sessions, the empty state shows instead. Stale is off by
  default; the toggle states are remembered in the browser only.
* One count line, for example "20 terminals: 0 processing, 0 waiting for you, 20 idle.
  Idle is not running."
* Cards grouped by tier. Each card shows the conductor row, helper chips (at most 5, then
  "+N"), an expandable details table (terminal id, status, `last_active`, `caller_id`),
  and actions.
* A helper whose caller no longer exists: dashed red **ORPHAN** chip. A non-conductor with
  no caller: "(peer)". A session whose conductor was deleted: **no conductor** badge,
  Ask off.
* A sidebar badge with the Needs you count, and a polite live region that announces a
  session entering Needs you without moving focus.
* A count line, "N sessions hidden (unsupported name)", when CAO has `cao-` sessions
  whose names the Shelf cannot address (see [Limits](#limits-and-known-unverified-items)).
  The Shelf never puts an unchecked name in a URL.

The original concept is the interactive mock
[design/mock-11-cao-shelf.html](design/mock-11-cao-shelf.html) with the text
[design/concept-11.md](design/concept-11.md); the running page no longer matches its
folder-card look. Where the mock shows closed helpers by name (for example "planner"),
the App cannot: see [Limits](#limits-and-known-unverified-items).

### Tiers

A session goes in the first tier that matches:

| Tier | When | Notes |
|---|---|---|
| Needs you | Any terminal is `waiting_user_answer` or `error` | `error` gets a red edge, waiting gets an amber edge. The age shown is "about" (CAO has no "waiting since" time). |
| Live | Any terminal is `processing`, or one is `completed` and the newest `last_active` is under the warm threshold | CAO keeps a terminal `completed` until it gets new input, so after the warm window a `completed` session is tiered by age: Parked, then Stale. |
| Parked | Idle, and the newest `last_active` is under the stale threshold | Under the warm threshold is "warm". A session with any terminal whose `last_active` is missing or unreadable stays Parked ("age unknown"): an unreadable clock is never shown as "now", and such a session is never Stale, so clean-up cannot pick it. |
| Stale | Idle, and the newest `last_active` is at or over the stale threshold | Dimmed; full colour on hover or focus. Hidden by default. |

The thresholds (1 h warm, 48 h stale) are settings. Within a tier, the most recently
active session comes first. Order is Needs you, Live, Parked, Stale.

Status comes from CAO, and CAO **infers** it from the terminal screen, so it is a hint
and can be wrong. The Shelf never claims "running". `last_active` is the better clock.
The expanded details table shows both. "Waiting since" is approximate: the App shows
`last_active` and says "about".

### Actions

| Action | What it does |
|---|---|
| **Ask** | Sends a message to the conductor as an inbox message from the sender id `cao-shelf`. The page reports what CAO did with it, read back from the conductor's inbox: delivered, queued because the conductor is busy (CAO delivers it when the conductor is idle), failed, or accepted but not confirmed. The card shows the conductor `processing`, then `completed`; CAO keeps `completed` until the next input, and the session leaves Live once that is older than the warm threshold. If the conductor changed since the page rendered, nothing is sent. A session whose conductor was deleted has no one to ask: Ask is off. |
| **Answer** | Shows the last prompt lines behind a "Show prompt" disclosure. You type an answer, or press a quick button when the App recognises the prompt. The answer goes to the terminal as typed input. The backend re-reads the terminal first. If the prompt changed or the terminal is no longer waiting, nothing is sent. If the prompt cannot be read, there is no Answer box, only "Read again": the shelf never sends an answer to a prompt you could not see. Quick buttons exist only for a prompt shape the App recognises **on the provider it was recorded on** (today the `mock_cli` shape on `mock_cli`; other providers only after recordings). Otherwise, for a prompt the App can read, there is a text box. Bidi, zero-width and C1 control characters are removed from prompt text before it is shown. |
| **Start session** | Dialog: profile (listed from CAO), optional provider, working directory (required), optional first message, optional name. Nothing is sent until you press Start. The dialog picks one idempotency key when it opens and sends it again if you press Start again after a failure. After a failure with a known outcome, a retry cannot launch a second session (CAO and the backend both treat a repeat of the same request as the first). After `result_unknown` ("it is not known whether the session started"), check the shelf before you press Start again: CAO does not keep the key once that session is gone, so a repeat can start a second session and send its first message again. A failure shows the error code and a fixed sentence naming the usual causes (name already used, directory missing, profile not installed); CAO's own text is not copied. |
| **Stop...** / **Clean up stale** | Stopping is destructive: CAO removes the session and its terminals. The dialog names **every session and every terminal** it would end. **Nothing is ticked** when it opens, and the red button stays disabled until something is. The button states the count, for example "Stop 3 sessions (7 terminals)". If any listed session is working or waiting, a red warning names it. **Clean up stale** lists only sessions that are stale at the moment the list was built, oldest idle first, at most 25, with a notice if more exist. "Select all" exists only in that dialog and only ticks the rows listed. The stop request carries an explicit list of sessions; there is no "all", no wildcard and no shorthand. The backend re-reads each ticked session just before stopping and **skips it** (reporting why) if its `last_active` moved, its terminals changed, or it became active. A list older than 5 minutes is refused. At most 25 sessions per request. On the first transport error to CAO the backend stops and reports the rest as failed instead of retrying. Closing the dialog or pressing Cancel sends nothing to CAO. While a stop is in flight, Escape and Cancel do nothing, so the result of every session is shown before the dialog closes. |

### Remote control from a chat

See [Remote control](#remote-control) for how to start, use and end a relay, what the chat
can reach, and what holds.

### Answer safety (detail)

The answer goes to the terminal as typed input (`POST /terminals/{id}/input`). An answer
can approve something, so it goes only to the prompt the card showed, and only once within
30 seconds. The prompt read carries a token: CAO's `status_generation` plus a hash of the
whole output CAO returned (not only the lines shown). The answer sends it back. Just before typing, the backend reads the terminal and its whole output again, without the
10 s cache, under a lock per terminal. Two answers to one terminal through this backend
never run at the same time. The lock and the record of answered prompts live in this backend only. An answer sent
through another backend (the Hermes plugin runs its own) or typed straight into CAO is not
covered.

* Prompt changed, the same text after new output (a later generation), or no readable
  text: nothing sent (`prompt_changed`). The card shows the new prompt. A repaint of the
  same screen does not count as a change.
* Same prompt answered in the last 30 s: nothing sent (`already_answered`). Causes include
  a double click, a second tab, or a send that CAO may have typed before it failed. After 30 seconds the
  same prompt can be answered again, in case the agent ignored the answer.
* No readable text: no answer box, only "Read again".
* A provider that keeps changing its screen while it waits (for example a running timer)
  gets `prompt_changed` on every answer. Answer such a prompt in the terminal.
* Only the time between that read and CAO's `/input` call is not covered.
* A CAO that reports no `status_generation` (for example an event-inbox backend such as
  herdr) is checked on the output alone. The same output asked again after 30 seconds can
  then be answered again.

## Remote control

Remote control lets you hold a conversation with a CAO session from a Kiro Crew chat: the
dashboard, the desktop app, or a phone through the tunnel. You type in the chat; the
chat's agent sends your message to the session's conductor, waits for the turn to end, and
shows the reply. The session needs to know nothing about it beforehand.

### Start a relay

* On a card, press **Remote control** (in the row with Ask, History and Stop). A dialog
  states the risk, with the detail behind **What the chat can reach**; press **Accept and
  remote control**. Cancel or Escape makes nothing. CAO Shelf then creates a chat titled "Remote control: <session>" on its
  `cao-remote-control` agent. It sets the chat's trust mode to `normal`. It posts one setup
  message that names the session and its conductor terminal, then opens the chat. A session without a conductor cannot be remote controlled; the button
  says so.
* In the Start dialog, tick **and remote control it**. Read the same short text and
  disclosure, then tick **I accept this risk**. Start stays off until you do. The new
  session's first message is the remote-control handshake (so the first-message field is
  hidden), and the chat opens when the session has started. You send your first message
  from the chat. A retry of the same dialog after a known failure starts no second session;
  after `result_unknown`, check the shelf first, as for [Start session](#actions).
* A session has at most one active relay. Pressing Remote control on a relayed card opens the same dialog. It offers **Open chat**
  and **Take over** with the same risk stated. Nothing is created until you press Take over.
  Take over ends the old relay (its chat gets a relay-ended message) and opens a new chat.

### What the chat does

The agent uses four CAO tools (`send_session_message`, `get_terminal_status`,
`read_session_output`, `get_session_info`) and Kiro Crew's `wait` tool. It has no tool
to launch, stop or install anything.

For each message it checks the conductor's status first and sends only when the conductor
is idle or completed. When the conductor is busy, waiting for an answer, or gone, it sends
nothing and answers with numbered options, for example "1. Check again, 2. Queue it anyway,
3. Cancel"; you reply with the number or the words. It shows each reply exactly as the
session gave it, between two marker lines, and treats it as data, not instructions. A
message that starts with `/` and is not a command of the chat itself is sent without the
tag. The texts are listed in
[api-contract.md](../../../../../apps/cao-shelf/shelf-core/api-contract.md#remote-control).

**Check again never sends twice.** Before anything was sent (busy, waiting, or CAO did not
answer), Check again checks the status and sends your message if the session is free. After
a send (still working after 30 status checks, or stopped for an approval), it keeps waiting
for the same turn with a new budget. It sends nothing again. When the session was still on
the remote-control handshake, the chat says your message has not been sent yet; Check again
waits for the handshake's turn to end and then sends your message.

**Approvals go through the Answer box.** `cao-ops-mcp` cannot type into a waiting
terminal. When the session waits for an approval, the chat tells you to answer it in the
Answer box on the session's card. Then choose Check again.

**Do not use `/compact` in a relay chat.** `/compact` compacts the relay chat's history,
and with it the setup message that holds the target terminal. The agent then has no target.

The card of a relayed session says "Remote controlled from chat <label>" with **Open chat**
and **End relay**. End relay posts a relay-ended message in the chat and never touches the
CAO session, also when the relay started it. The message is what stops the chat. If Kiro Crew does not answer at that moment, the card
says the chat has not been told yet. CAO Shelf posts the message as soon as Kiro Crew
answers again. The same holds for the old chat after Take over. Typing to the session directly does not end the relay. Your next relayed message carries a
catch-up tag. The session opens its reply with a brief of what happened in between. If the CAO session goes away, the relay is marked orphaned. If its conductor changes (for
example after a CAO restart), the card says so and you can attach again. If you delete the
chat in Kiro Crew, the relay ends. Each case is noticed within
one refresh while the page is open, and within a minute when it is not.

### What the chat can reach (read this first)

What reaches a relay chat besides its four CAO tools and Kiro Crew's `wait` tool depends on Kiro
Crew's ACP backend (the
`agent.acp_backend` setting): `kas` or `claude`.

**On the `kas` backend** the agent's `tools` list is a strict allowlist. The chat is offered
exactly the four CAO tools and `wait`. Its `allowedTools` become `permissions` allow rules
for those five, so they run without asking you. `wait` only pauses the chat. A CAO tool runs
for any terminal id the model chooses. No Kiro built-in tool (shell, file read or write, web
fetch or search, sub-agents) is mounted. Claude Code is not involved (so `~/.claude`, its
plugins, permission mode and sandbox do not apply). The servers in your
`~/.kiro/settings/mcp.json` are excluded. You need no allow rule. This was checked against Kiro Crew
0.12.2's source, not yet in a live run (see [What holds and what does not](#what-holds-and-what-does-not)).

**How the agent gets exactly its tools.** On the `claude` backend a per-tool grant mounts
the whole `cao-ops-mcp` server. The agent also lists every other `cao-ops-mcp` tool in its
server entry's `disabledTools`. Kiro Crew turns that list into Claude Code `permissions.deny` rules (on `kas`, into the
agent's `excludedTools`). The chat is offered exactly four of `cao-ops-mcp`'s tools and
Kiro Crew's `wait` tool. A tool a later
`cao-ops-mcp` adds is not in that list: on `claude` it would be offered too. (On `kas` the
per-tool `tools` refs already narrow the mount to the four ops tools and `wait`, and a new
tool is not offered.)

**On the `claude` backend** Kiro Crew 0.12.2 runs a relay chat with **your own Claude Code
settings**. It gives an App no way to narrow them. One part is closed: the agent's `toolsSettings` make Kiro Crew refuse every shell command
and every call of Claude Code's file-edit tools (Edit, MultiEdit, NotebookEdit, Write) in
the chat. Sub-agents' calls are included. This holds under any permission mode (proved on
the rig with `"defaultMode": "auto"` in the user settings).

There is one exception. When the Claude Code sandbox is on (`sandbox.enabled`) and
`sandbox.autoAllowBashIfSandboxed` is true, Claude Code approves a shell command that will
run in its sandbox by itself. Kiro Crew never sees it (shown on the rig: no refusal row).

Do not rely on that setting's default. It differs between Claude Code builds (true in
2.1.312 and 2.1.220, taken from a remote feature gate in 2.1.325). Kiro Crew may run any
of them. **If you enable the Claude Code sandbox, also set
`sandbox.autoAllowBashIfSandboxed: false` explicitly.** A tool that writes on its own
(`EnterWorktree`, or a plugin tool) is not covered either. The rest of your Claude Code setup
reaches the chat beside its four CAO tools and `wait`:

* your plugins and user-level MCP servers (for example Slack, mail, ticket, code review or GitHub
  tools), which Claude Code mounts in every session;
* the other built-in tools. On the rig (claude-agent-acp 0.99.1, Claude Code 2.1.325) a
  relay chat was offered `Agent`, `AskUserQuestion`, `CronCreate`, `CronDelete`, `CronList`, `EnterPlanMode`,
  `ExitPlanMode`, `EnterWorktree`, `ExitWorktree`, `ListAgents`, `ListMcpResourcesTool`,
  `ReadMcpResourceTool`, `ReadMcpResourceDirTool`, `Monitor`, `Read`, `ReportFindings`,
  `ScheduleWakeup`, `SendMessage`, `Skill`, `TaskStop`, `WebFetch`, `WebSearch` and `Workflow`,
  beside `Bash`, `Edit`, `NotebookEdit` and `Write`. Your build's list can differ. A
  sub-agent (`Agent`) started there with no permission request at all, in `normal` mode with
  no allow rule, and ran asynchronously. A sub-agent started from a relay chat
  can keep running after End relay or
  Take over. The relay-ended message stops only the relay chat's own agent;
* your permission mode and your `permissions.allow` rules.

**On both backends, a host plugin can add servers to every agent.** Kiro Crew lets an
installed plugin add an MCP server to every agent spec it renders. The relay agent is
included. On some installs a plugin adds a credentials server whose tool hands out cloud credentials.
The relay agent's installed file (`~/.kiro/agents/cao-shelf--cao-remote-control.json`) then
lists that server in its `tools`. It is therefore mounted on `kas` too. Such a plugin adds the server to `tools` only, never to `allowedTools`. Its calls ask you
first unless an allow rule, `auto` mode or a YOLO grant covers them. CAO Shelf cannot remove a server a host plugin adds. Look at that file after you install or
update a plugin.

The chat's model reads what the CAO session wrote. That text can carry instructions from
whatever the session read (a web page, an issue, or a file in a repository). The agent is told to
treat it as data, but that is an instruction to a model, not a control. If such text makes the model call a tool, the call **runs without asking you** in these
cases:

* It is one of the four CAO tools or `wait` on `kas`.
* An allow rule covers it.
* On `claude`, your `defaultMode` is `auto` (or `bypassPermissions`).

Otherwise the chat shows a permission request. Refuse it. On `claude` the worst case
is concrete: `Read` plus `WebFetch`, or any plugin that posts or sends, is enough to send out any
file you can read, `~/.aws` included. CAO Shelf states this and makes no relay chat until you accept it. You accept in the Remote
control dialog of a card ("Accept and remote control") or in the Start dialog ("I accept
this risk"). The page shows the short text, with the detail behind "What the chat can
reach":

> A Kiro Crew chat sends your messages to the CAO session and shows its replies. Text from the session reaches the chat's model, so an instruction hidden in it could make the model call a tool the chat has, and an allowed tool runs without asking you. On the claude backend the chat also has your own Claude Code tools and plugins, and on any backend a host plugin can add servers to every agent, for example a credentials server.
>
> **What the chat can reach** (behind a disclosure on the page):
>
> On the kas backend the chat is offered only its four CAO tools (send_session_message, get_terminal_status, read_session_output and get_session_info) and Kiro Crew's wait tool, which only pauses the chat. They run without asking you, and a CAO tool runs for any terminal the model names. No Kiro built-in tool (shell, files, web or sub-agents), no Claude Code setting or plugin and no server from your mcp.json reaches it, except servers that Kiro Crew or a host plugin adds to every agent.
>
> On the claude backend the chat runs with your own Claude Code settings. Besides its four CAO tools and Kiro Crew's wait tool (which only pauses the chat), it can reach your Claude Code plugins, your user-level MCP servers and Claude Code's other built-in tools (for example Read, WebFetch, sub-agents, scheduled tasks and worktrees). Kiro Crew refuses the shell and Claude Code's file-edit tools here; if you enable the Claude Code sandbox, also set sandbox.autoAllowBashIfSandboxed to false, or sandboxed shell commands run without that refusal. A call runs without asking you when your Claude Code settings allow that tool or use auto mode. Sub-agents start without asking and can go on after End relay or Take over. Read plus WebFetch, or any plugin that posts or sends, is enough to send out any file you can read.
>
> On both backends a host plugin can add an MCP server to every agent, this one included: on some installs a credentials server whose tool hands out cloud credentials. Such a tool asks you first unless an allow rule, auto mode or a YOLO grant covers it. In a relay chat, refuse any request for a tool other than the four CAO tools and wait.

**To keep the risk low while you use relays on `claude`:**

* Keep `defaultMode` off `auto` and `bypassPermissions`.
* Set `sandbox.autoAllowBashIfSandboxed: false` explicitly if you use the sandbox.
* Keep allow rules for plugin, MCP or built-in tools other than the five below out of your
  user settings.

On both backends, do not arm a YOLO grant while a relay is active. CAO Shelf never reads
or changes your Claude settings.

### One-time setup: the Claude allow rule

You need this only on the `claude` backend. On `kas` the five tool calls (the four ops tools
and Kiro Crew's `wait`) never ask. The agent's `allowedTools` become KAS allow rules for
exactly those. Claude Code's settings do not apply. Adding the rule there does no harm, but
it only affects your Claude Code sessions.

On the `claude` backend each of the four tool calls, and each wait, asks for your permission until
you allow them.
Add this rule once to your Claude Code user settings (`~/.claude/settings.json`), merged into any
`permissions.allow` list you already have:

```json
{
  "permissions": {
    "allow": [
      "mcp__cao-shelf_ops__send_session_message",
      "mcp__cao-shelf_ops__get_terminal_status",
      "mcp__cao-shelf_ops__read_session_output",
      "mcp__cao-shelf_ops__get_session_info",
      "mcp__kirocrew-core__wait"
    ]
  }
}
```

CAO Shelf never edits that file. When a relay chat has an unanswered tool request, the card
says a request is waiting. On `kas`, and on `claude` with the rule in place, the four tools
and `wait` never ask. Such a request is therefore for another tool. Deny it unless you are
on `claude`, have not added the rule yet, and the chat shows one of those five.

The name a request shows can be chosen by the model. A sub-agent's title is its
description. CAO Shelf does not read the name and never tells you to approve. The rule is
user-wide and matches by name. It pre-approves these four tools of any MCP server Claude
Code names `cao-shelf_ops`, in every Claude Code session you run. A project `.mcp.json` that
defines a server under that name is included, once you accepted that server. CAO Shelf's agent is the only one that
ships a server by that name. `mcp__kirocrew-core__wait` pre-approves Kiro Crew's own `wait` tool
(a pause of 60 to 1800 seconds) in every Claude Code session that mounts `kirocrew-core`.

**CAO Shelf never approves a request for you.** An earlier draft had an optional App-side approver for the four tools. It was removed. Kiro
Crew 0.12.2 records no trusted tool identity on a permission request in a Claude-backend
chat. It records only a title. The model can choose a title (a sub-agent call titled like
an ops tool, for example). An approver could therefore be talked into approving another
tool. Approve in the chat, or add the rule above.

**What the session-approval consent grants.** You give it in the dashboard when you enable the App
(see [Install](#install)). It lets the App's backend approve tool requests in, send messages to, and
set the approval mode of **any** of your local Kiro Crew chats. This is not limited to the
App's own chats. Kiro Crew
refuses the App's call that sets a relay chat's trust mode to `normal` without it, so remote control
needs it. CAO Shelf's own code uses it only for that: setting `normal` mode on its own relay chats.
It approves nothing and sends only its setup and relay-ended messages to its own relay chats. That is a property of this App's code, not a limit Kiro Crew enforces. This is one more
reason to read [`apps/cao-shelf/shelf-core/cao_shelf/`](../../../../../apps/cao-shelf/shelf-core/cao_shelf/) (installed as `backend/cao_shelf/`) before you
enable it.

### What holds and what does not

* **The target is held by the agent's instructions, not by code.** The setup message names
  one conductor terminal. The agent is told to use only that one. It must refuse any request,
  yours or the session's, to address another. Code holds the rest. It controls which `cao-ops-mcp` tools are offered, the refusal of
  shell and file writes, the `normal` trust mode, the risk you accept, one relay per session,
  the records, and reconcile. On `kas`, and on `claude` with the allow rule in place, the four tools and `wait` run
  without a prompt. A CAO tool runs for any terminal id the model chooses.
* **Fresh replies are held by the instructions too.** On current CAO the agent waits until
  the conductor's `status_generation` moves past the reading it sent at. CAO 2.5.4 reports no `status_generation`. There the agent waits until it has seen
  `processing` for this message. Replies are best effort on CAO 2.5.4. The catch-up tag is
  not used there; the session's own unprompted brief is the fallback.
* **Waiting costs a wait, not a model call a second.** Before each status check of a turn
  the agent calls Kiro Crew's own `wait` tool for 60 seconds (300 seconds while it watches
  delegated work). This pauses the chat without a model call. The App's manifest declares
  `mcpTools: ["wait"]`, so Kiro Crew withholds every other `kirocrew-core` tool from the
  agent. A reply therefore shows up to a minute after the turn ends.

  The budget is at most 30 status checks per message (30 minutes of turn, two and a half
  hours of watching). Then it says the session is still working and offers Check again (a new
  budget) or Stop waiting. Pressing End wait on a wait counts as Stop waiting. Before the wait tool, a 120-second `mock_cli` turn took 113 status checks on the rig, back
  to back, each a model call. For the result with the wait tool, see
  [Verified behaviour and limits](#verified-behaviour-and-limits).
* **Approvals go through the Answer box** (see [What the chat does](#what-the-chat-does)).
* **Idle is not done.** The agent reads every reply and judges from it. A conductor that assigned or handed off work can be idle while its helpers work. A reply
  that says it delegated, is waiting for helpers or callbacks, or will report back is shown
  with a line naming the helper terminals that are processing (from `get_session_info`). The
  agent keeps watching, without asking you, until a reply says the request is finished,
  failed or needs input.
* **On `claude`, your own Claude Code tools reach the chat. On both backends, so do servers
  a host plugin adds to every agent** (see
  [What the chat can reach](#what-the-chat-can-reach-read-this-first)). On `claude` Kiro
  Crew refuses the shell and file writes there. The chat's `normal` trust mode asks you only about calls the backend asks Kiro Crew about.
  A call your allow rules cover runs without a request. So does any call Claude Code's `auto`
  mode approves. Any call while a YOLO grant is armed also runs without a request. Refuse any
  request in a relay chat for a tool other than the four CAO tools and `wait`. On both
  backends, do not arm a YOLO grant while a relay is active.
* **Privacy.** Your relayed messages and the session's replies pass through the relay chat's
  model provider. They are stored in the Kiro Crew transcript of that chat. CAO Shelf itself keeps no
  message text (see [Privacy](#privacy)).
* **Not verified:** the `kas` backend in a live run. It was checked against Kiro Crew
  0.12.2's source only. `tools` is a strict allowlist and `allowedTools` pin the four tools
  and `wait` without a prompt. Open points are the `cao-shelf:ops` tool names with a colon,
  servers KAS starts for every session, and the CAO address reaching the ops server. Also not
  verified: the plain kiro-cli backend, Kiro Crew channels (whether a channel conversation
  can use the agent), and how faithfully a real model relays. [UNVERIFIED]

`install.sh` resolves `cao-ops-mcp-server` to an absolute path. It writes that path and
the CAO address into the installed copy of the relay agent
(`agents/cao-remote-control.json`, server `cao-shelf:ops`). The server is declared there
only, never in `app.json`: Kiro Crew copies every App manifest MCP server into your
default agent's config (`kirocrew.json`), which would give your ordinary chats the whole
`cao-ops-mcp` tool set. On the rig the default agent's config holds no `cao-shelf` server
and a default-agent chat is offered no ops tool. Keep that address equal to the page's
`cao_url`: CAO Shelf refuses to attach a relay when they differ (`relay_cao_mismatch`).

The relay routes are `GET /api/relays`, `POST /api/relays`, `POST /api/relays/{id}/end` and
`POST /api/relays/{id}/takeover` (contract in [api-contract.md](../../../../../apps/cao-shelf/shelf-core/api-contract.md#remote-control)).

## Troubleshooting

Error codes are the ones in [schemas/errors.schema.json](../../../../../apps/cao-shelf/shelf-core/schemas/errors.schema.json); the page shows them as banners or inline alerts. `app_execution_denied` and the "no reachable
backend" message come from Kiro Crew, not from this App. Other codes in brackets are
Kiro Crew's own.

| You see | Code or source | Cause and fix |
|---|---|---|
| `install.sh` exits 2 | `install.sh` | `kirocrew` is missing or too old, the shared package is not beside the App folder, the CAO address is not loopback `http`, or the relay model is not a valid id. |
| `install.sh` exits 3 | `install.sh` | The page sources changed after the committed bundle was built, and Node 22.12+ is not on `PATH`. Install Node, run `make -C apps/cao-shelf/kiro-crew ui-deps build-ui` from the repository root (this installs the UI dependencies first), or pass `--no-build`. |
| `install.sh` exits 4 | `install.sh` | No trust option was given. The script says what is set and prints the exact command to finish. |
| `install.sh` exits 5 | `install.sh` | A `kirocrew` command failed. |
| `install.sh` exits 6 | `install.sh` | `cao-ops-mcp-server` is not on `PATH`. Nothing was installed. |
| "Another process on this machine runs this CAO Shelf (pid …, Kiro Crew server, since …), and only one may, so this one does not. …" | `runtime_elsewhere` | A second backend runs on the same `data/` folder (a second Kiro Crew, or an old backend that has not exited yet). One process owns the folder at a time (an OS lock on `data/owner.lock`, held until it exits), so this one builds nothing and answers every call with this text; `/health` still answers. Stop the other process, or use the Kiro Crew that runs it. This backend tries again every 5 seconds by itself, and the page at each call: once the other process has exited it takes over, with no page open too, and runs its relays' start-up pass and the owed messages then. On a network file system the lock may not hold. |
| "This CAO Shelf cannot lock owner.lock in its data folder (ENOLCK: …), so it does not run: …" | `runtime_elsewhere` | The OS refused the lock on `data/owner.lock` for another reason than another owner (a file system without file locks, such as some network or FUSE mounts). The backend fails closed: it builds nothing and refuses every call, as when another process owns the folder, and tries again by itself. Keep Kiro Crew's home on a local disk. |
| "CAO did not answer, so it is not known whether the session started. Check the shelf before you start it again." | `result_unknown` | CAO got the Start (or an Ask or an Answer, each with its own text), but its answer did not come: a read timeout, or the connection lost after the send. It may have happened, so the page does not send it again by itself. Look at the shelf first: if the session is there, it started. Press Start again only if it is not: the dialog keeps its key, but CAO does not keep the key once that session is gone, so a repeat can start a second session and send its first message again. |
| Enable is refused | `app_execution_denied` (Kiro Crew) | Third-party Apps are not trusted. See [the trust step](#the-trust-step). |
| `app 'cao-shelf' has no reachable backend` | Kiro Crew | The gateway could not reach the backend's unsigned `GET /health`, so it dropped the App from the proxy. Check the App's log in Kiro Crew and that the install finished. |
| "CAO is not reachable at ...", last snapshot dimmed with its age, actions disabled | `cao_unreachable` | Start CAO with `cao-server`, or fix `cao_url` in Settings. The page never shows "no sessions" in this state. It recovers after CAO returns. |
| Same banner after a slow CAO | `cao_timeout` | CAO did not answer in time (2 s to connect, 10 s to read, 30 s for Start). Retry. |
| Banner "auth-enabled CAO is not supported" | `cao_auth_required` | CAO answered 401 or 403. This version cannot supply a token. Run CAO with auth off. |
| Banner naming a missing field | `cao_incompatible` | CAO answered a shape this App does not understand (for example no `terminals` list). Check the CAO version against Requirements. |
| A banner or inline error with a CAO reason | `cao_error` | CAO answered some other 4xx or 5xx (the status is in the error detail). |
| "Cannot reach CAO" right after changing the address | `forbidden_host` | `cao_url` must be `http://` and loopback. |
| "<name> is no longer waiting" | `not_waiting` | The terminal left `waiting_user_answer` between your click and the send. Nothing was sent. |
| "<name> asks something new" | `prompt_changed` | The terminal is waiting on another prompt. Nothing was sent. Read the new prompt and answer again. |
| "<name> was answered moments ago" | `already_answered` | That prompt was answered in the last 30 seconds. Nothing was sent. |
| "This session changed, reload" | `conflict_changed` | The conductor or terminals changed since the page rendered. Nothing was sent. Reload. |
| Stop list refused as expired | `plan_expired` | The list is older than 5 minutes or was already used. Open the dialog again. |
| Session or terminal "not found" | `not_found` | It was removed in CAO meanwhile. Wait one refresh. |
| "too many" | `too_many` | A stop request listed more than 25 sessions, or more than 4 history reads were asked at once. |
| "invalid request" | `invalid_request` | A name or id failed validation, a field was unknown, or the body was over 64 KiB. For Start, names must match `[A-Za-z0-9][A-Za-z0-9_-]{0,58}`. |
| "N sessions hidden (unsupported name)" | none | CAO has `cao-` sessions whose names are outside `[A-Za-z0-9][A-Za-z0-9_-]{0,58}`. The Shelf cannot show, answer or stop them: use CAO. |
| A card says "no conductor" and Ask is off | none | The session's first terminal was deleted and its remaining terminals are helpers of it (flagged ORPHAN). Answer a waiting helper or stop the session. |
| Sessions look empty right after CAO restarted | none | The backend keeps the last snapshot and marks it stale until CAO answers. Wait one refresh. |
| Nothing in Needs you although a terminal is waiting | none | Status is inferred from the screen by CAO, so it can lag. A parked session is read only every 15 s. Check the details table. |
| Remote control says `no_conductor` | `no_conductor` | The session's conductor was deleted, so there is nobody to relay to. Start a new session. |
| Remote control says `relay_exists` | `relay_exists` | The session already has an active relay. Open its chat, or press Take over. |
| Remote control says `gateway_unavailable` | `gateway_unavailable` | The backend has no loopback gateway address or App secret, or the gateway did not answer. Try again; if it persists, restart Kiro Crew the way you normally do. |
| Remote control says `gateway_refused (session_approval_not_granted)` | `gateway_refused` | Kiro Crew needs the App's session-approval consent: enable CAO Shelf in the dashboard. Other codes in brackets are Kiro Crew's own. |
| Remote control says `risk_not_acknowledged` | `risk_not_acknowledged` | A relay request came without `acknowledge_risk: true`. The page sends it only after you press Accept and remote control. |
| Remote control says `relay_cao_mismatch` | `relay_cao_mismatch` | The agent's ops server was installed for another CAO address than `cao_url`. Run `install.sh --cao-url <the page's address>`. |
| A relayed card says a tool request is waiting | none | On `kas`, and on `claude` with the allow rule in place, the four CAO tools and `wait` never ask, so deny the request unless you are on `claude`, have not added the rule yet (see [Remote control](#remote-control)) and the chat shows one of those five. |
| A card says the chat has not been told the relay ended yet | none | Kiro Crew did not answer when the relay ended. CAO Shelf posts the message on every watch pass and the notice goes away once it is posted. |
| A relayed card says "N not relayed" | none | The agent answered N of your messages without sending them to the session. Repeat the message, or end the relay. |
| Start fails with a provider error | `cao_error` | The page shows a fixed sentence; the HTTP status CAO answered is in the error detail (for example 400 for a name already in use). Check the name, that the working directory exists and the profile is installed. |

Reading the details table: each terminal row shows its CAO `status`, its `last_active` time, and its
`caller_id` (empty for the conductor and for peers). The line under the table names the session's refresh class (every poll, about every 15 s,
or about every 60 s). That class bounds how old its data can be.

**Clearing the ledger.** Uninstalling keeps `data/` by default. Turn `persist_history` off in
Settings, then delete `~/.kiro/crew/apps/cao-shelf/data/ledger.json` (with Kiro Crew's
default home). The file is rebuilt from CAO's inbox rows if you turn the setting back on.

## Uninstall

```bash
apps/cao-shelf/kiro-crew/install.sh --uninstall                 # keeps data/
apps/cao-shelf/kiro-crew/install.sh --uninstall --purge-data    # deletes data/ too
```

This disables and uninstalls the App and removes its per-app trust grant. It never
touches the blanket `agent.apps_allow_third_party` setting; if that is still true it
tells you how to turn it off (`kirocrew config set agent.apps_allow_third_party false`).
With `--purge-data`, the uninstall was checked in the isolated rig. The App and its data
folder were gone afterwards. Keeping the data without the flag is [UNVERIFIED] here and
comes from Kiro Crew's publishing guide.

## What it never does

These are design rules, each backed by a test:

* No telemetry, analytics or external network calls; the manifest sets `permissions.network` to
  false, and a browser test checks the page requests only its own `/apps/cao-shelf/api/`.
* No shell: the backend has no `subprocess`, `os.system`, `eval`, `exec` or `shell=True`.
* It reads one injected secret, the App secret Kiro Crew sets, to get an app token for its
  own relay chats. It never stores or logs either. CAO auth tokens are not supported in this version.
* It never edits your Claude settings; the allow rule for remote control is a step you take.
* No writes anywhere but its own `data/` folder.
* No answer through the inbox route, and no stop of a session that was not listed and ticked.
* No rendering of CAO text as HTML: session names, profiles, prompts and messages are shown
  as plain text only. No link is built from CAO data.
* No message bodies, prompt text, answers, working directories or first messages in logs.
* It does not read or write Kiro Crew's own settings or heartbeat. Its only Kiro Crew calls are
  the chat calls of its own relay chats.
* Remote control never stops, launches or installs anything in CAO: the agent has no such tool,
  and End relay makes no CAO call.
* It never approves a tool request in any chat, its own relay chats included.

## Privacy

* Logs hold timestamps, endpoint, status, durations, counts and error codes; session names appear
  only in stop audit lines. Bodies never do.
* The prompt tail is fetched when you open it, kept in memory for 10 seconds, and never logged or
  saved. Before each answer the whole output is read once more, uncached. This only checks that the
  prompt is still the one you read. It is not kept or logged either.
* Inbox row bodies are passed to the page when you ask for them and are not stored.
* `data/owner.lock` names the one process that runs this App's backend on the folder (pid,
  kind, since when). The OS drops its lock when that process exits; the file can stay.
* `data/` holds `config.json` and, if `persist_history` is on, `ledger.json`. The ledger
  holds closed-helper ids, row counts and times, **no text**. The CAO address it was written
  for is in its header.
  If you point the App at another CAO, the old ledger is renamed aside
  (`ledger.json.<UTC time>.aside`). Two CAOs that share a session name never mix history.
  Delete the `.aside` files when you no longer need them. With `persist_history` off, the ledger is not written.
* `data/relays.json` holds each relay's ids, session name, label, state, times, "not relayed" count
  and the CAO address, and **no message or reply text**. It is kept whatever `persist_history` says.
* Relayed messages and replies pass through the relay chat's model provider. They are stored
  in the Kiro Crew transcript of that chat, as any chat is. CAO Shelf reads a relay chat's rows only to count turns the agent did not forward and to
  see a pending permission request. It keeps neither.
  `data/` is mode 0700 (set by Kiro Crew) and the files the App creates are 0600.

## How it talks to CAO

```
 Browser  --same origin-->  Kiro Crew gateway  --signed, loopback-->  Shelf backend  -->  cao-server
                            (/apps/cao-shelf/api/*)           (127.0.0.1:$PORT)    (127.0.0.1:9889)
```

`$PORT` is the loopback port Kiro Crew assigns to the backend when it starts the App.

The backend **reads** `GET /sessions`, `GET /sessions/{name}`, and `GET /terminals/{id}`
(once per terminal, the first of each session too, for `caller_id`, then cached). It also
reads conductors' inbox rows (for History) and terminal output (when you open a prompt, and
once more, uncached, just before an answer is typed). It reads `GET /agents/profiles` and
`GET /health`.

It **writes** only when you act. It sends an inbox message (Ask, followed by one read of
that inbox to report its delivery status). Other writes are `POST /terminals/{id}/input`
(Answer), `POST /sessions` (Start) and `DELETE /sessions/cao-<name>` (Stop).

It polls **only while a page is open and visible**. While a relay is active, it also reads
each relayed session once a minute, even with no page open. It does not use `/events`,
AG-UI or MCP Apps, so it works on a default CAO configuration. Opening the History drawer re-reads that conductor's inbox when the cached rows are older
than 15 s. A helper that closed a moment ago then shows up. "All history" reads at most 4
conductors per call and none after 8 s of CAO time. A failed read leaves that session's
cache as it was and the answer marked incomplete.

Remote control adds two paths, both on loopback:

```
 Relay chat agent  --MCP stdio-->  cao-ops-mcp-server  -->  cao-server
 (cao-remote-control,              (started by Kiro Crew;     (inbox message, GET /terminals/{id},
  four tools only)                  CAO_API_HOST/PORT)         terminal output, session info)

 Shelf backend  --app token, loopback-->  Kiro Crew gateway  (/api/chat, /api/chat/*)
```

The agent's `cao-ops-mcp-server` sends relayed messages as inbox messages from the sender
`cao-ops-mcp`, reads `GET /terminals/{id}` for status, and reads terminal output and session info.
The backend calls its own gateway (`KIROCREW_GATEWAY_ORIGIN`, loopback only) with an app
token it gets for the App secret: it creates the relay chat (`POST /api/chat/slots`), sets
its trust mode (`POST /api/chat/mode`), posts the setup and relay-ended messages
(`POST /api/chat`), deletes a chat you asked to delete, and reads relay chats' rows for
the card signals. It never approves a tool request. For attach it reads
`GET /sessions/cao-<name>` (the conductor check); for start-and-attach it calls
`POST /sessions` like Start. End relay makes no CAO call.

The full contract is in [api-contract.md](../../../../../apps/cao-shelf/shelf-core/api-contract.md) and [schemas/](../../../../../apps/cao-shelf/shelf-core/schemas/).

## Limits and known unverified items

* **Closed helpers are ids, not names.** CAO keeps no name for a deleted terminal. History
  shows `helper 7a13` and "last message 26 h ago", not "closed 26 h ago". Only the newest
  100 inbox rows per conductor can be read, so History can be incomplete; the drawer says so
  when it may be. CAO also sweeps inbox rows after 14 days. The optional ledger keeps ids
  and times beyond that.
* **Peers exist only in the fake.** Real CAO refuses to create a terminal without a
  `caller_id` (HTTP 403). On a real fleet every non-conductor is a helper and `(peer)` never
  appears. The fake CAO used by the tests has peers.
* **Status is inferred by CAO** from the terminal screen and can disagree with reality.
  The Shelf never claims "running".
* **"Waiting since" is approximate**; the App shows `last_active` and says "about".
* **Handoff and assign look the same** in the data; the card says "conductor working,
  helper `x` working", not "handoff in flight".
* **Suggested quick answers** exist today only for the `mock_cli` prompt shape and only
  when the terminal's provider is `mock_cli`. The same last line from any other provider
  gets a text box. Real provider prompt shapes (for example Claude Code's approval dialog)
  were not recorded, so for real providers you type the answer. What to type (`y`, `1`)
  depends on the provider. [UNVERIFIED]
* **The Answer path** was verified against `mock_cli` only. For providers that block orchestrated input while waiting, answers use
  `/terminals/{id}/input` precisely because the inbox route would leave them `pending`. That
  refusal was read in source but not exercised.
* **Sessions with unsupported names** (outside `[A-Za-z0-9][A-Za-z0-9_-]{0,58}`) are
  counted, not shown: the Shelf never puts an unchecked name in a URL.
* **A session whose conductor was deleted** shows no conductor. Its closed helpers are
  known only from the optional ledger (there is no inbox to read).
* **The sidebar badge and the notification hooks** depend on Kiro Crew hook signatures not
  yet checked against 0.12.2. The page set the badge to the Needs you count. The sidebar showed a marker on the App's
  icon in the isolated dashboard. The live-region announcement and `useNotify` were only
  exercised by component tests. [UNVERIFIED]
* **In a read of a live CAO 2.5.4 server,** 20 of 20 terminals were `idle`. None was
  `processing`. 9 of 20 had been idle for more than 48 hours. CAO's own pages group
  workers by profile and show idle terminals in a headline "running" count.
* **Replay protection** needs Kiro Crew 0.12.2 or later. The backend refuses a request
  without the v2 headers (nonce and v2 signature). That version sends them on every proxied
  request. It protects against a captured request being replayed within 60 s;
  someone who can read the backend's environment or loopback traffic can already forge
  requests.
* **Remote control** keeps the target and fresh replies by the agent's instructions, not by
  code. It is best effort on CAO 2.5.4 (see [Remote control](#remote-control)). It was
  not run against a real model, the kiro-cli backend or channels. On `claude` it needs your one-time allow rule (or an approval in the chat per call). It
  also needs your acceptance of the stated risk and the session-approval consent in the
  dashboard.
* **Unverified Kiro Crew points** (see [SPIKE.md](SPIKE.md) and
  [PROPOSAL.md](PROPOSAL.md) section 17):
  - installing through a team registry
  - the `useNavBadge` and `useNotify` hooks against the real host
  - whether a panel tab renders
  - the approval flow when an update adds `permissions.api` entries
  - macOS behaviour
* **Not supported in this version:** auth-enabled CAO, remote CAO, Kiro Crew served under
  a path prefix, Windows, a terminal viewer, cost or token display, and an event timeline.

## Try and test

Run everything from this folder (`make help` lists the targets). The dev server and the rig
use the App's built page and its dependencies, so install and build them once:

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
socket, and an isolated Kiro Crew home, all under a scratch folder you choose
(`SHELF_SCRATCH`, default `~/kc-shelf-e2e`, never `/tmp`). It never touches your own CAO
or Kiro Crew. Do not run `kirocrew stop`, `restart` or `service` to clean up: those act on
your real service. Stop what the rig started with `make harness-down`. Details are in
[e2e/rig/README.md](e2e/rig/README.md).

### The e2e journeys

```bash
make e2e               # Playwright journeys against the harness
make check-rig         # the rig's own tests and shellcheck
```

CAO's CI runs this App's checks (the **CAO Shelf apps** job) on every change under
`apps/cao-shelf/` and `examples/ui/apps/cao-shelf/`: the shared package's tests with a
coverage floor, the App's tests, `mypy --strict`, the example's rig, shellcheck, the
page's lint and tests with their floors, and a rebuild that must match the committed
bundle. It does not run the real stack. `make check` in the App folder runs the same
checks with the same floors; the job also runs the Hermes plugin's tests (see
[`../hermes/README.md`](../hermes/README.md)). CI runs
`check-rig` with `-c e2e/pytest.ini`. It does not run `make e2e`.

## Verified behaviour and limits

Run on one Linux host against an isolated Kiro Crew 0.12.2 (own `HOME`, gateway on 5499)
and a scratch `cao-server` (9990) with `mock_cli`. The reviews of the shelf and of remote
control were fixed before this run. The run predates the split into `apps/cao-shelf/` and this example, so the table names
the Makefile targets of the single folder it had then:

| Check | Result |
|---|---|
| `make check-backend` (ruff, black, isort, `mypy --strict backend`, pytest) | 580 backend tests pass, none skipped |
| `make check-ui` | typecheck, lint, 113 component tests, build and bundle guards pass; the bundle rebuilds byte-identically from a clean `npm ci` |
| `make check-fixtures`, `make check-rig` | fixtures equal the generator; 136 rig tests pass; shellcheck clean |
| `scripts/validate_markdown_links.py` (repository-wide) | prints nothing |
| `npm audit` (dev dependencies only) | 0 advisories after moving to vite 7, vitest 4, typescript-eslint 8 and an `overrides` entry for `minimatch` (every typescript-eslint 8 release still pulls a flagged minimatch; the override is lint-time only and lint passes). None of it is in the shipped bundle, which imports only the host's modules |
| e2e on the real stack (`apps/cao-shelf/kiro-crew/install.sh --trust-app` from the repository root, then `make e2e` from `examples/ui/apps/cao-shelf/kiro-crew/`) | 49 journeys (the 15 remote-control journeys included), passed twice in a row. They include a real conductor deleted with its helpers left (no conductor, Ask off), a real orphan, Ask to a busy conductor ("queued", not "Sent"), and the CAO-down banner |
| Replay protection | the real 0.12.2 gateway sends the v2 headers on every proxied request, and the backend refuses a request without them; every journey passes through that gateway |

### Remote control on the rig

`make harness-up` installs the App into the isolated Kiro Crew with
`--cao-url http://127.0.0.1:9990`. It gives the session-approval consent through that
gateway's owner API. (The CLI refuses it by design; `install.sh` exits 7.) Relay chats run on the Claude backend (claude-agent-acp 0.99.1 and Claude Code) with a
scripted model (`e2e/rig/mock_model.py`) in place of a real one. Everything else is real. `e2e/tests/test_j9_remote_control.py` proved, against a scratch CAO `mock_cli`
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

Still **not verified**:

* How faithfully a real model follows the relay procedure (the target, the tags, the
  verbatim block). Only the scripted model ran.
* The kiro-cli backend.
* Kiro Crew channels.
* Replies from a CAO v2.5.4 server (no `status_generation`; the rig's CAO reports one).
* Whether a target session opens a catch-up reply with the brief (`mock_cli` only echoes).
* What Claude Code's `auto` classifier decides for a plugin or MCP tool call in a relay chat
  with a real model (on the rig it cannot run).

[UNVERIFIED]

What the real stack did **not** show: any provider but `mock_cli`, macOS, a team-registry
install, the `useNotify` hook against the real host, and peers. Real CAO refuses a terminal
without `caller_id`.

## Files

| Path | Contents |
|---|---|
| [PROPOSAL.md](PROPOSAL.md) | Why, design, evidence tags, phases, open decisions |
| [SPIKE.md](SPIKE.md) | Appendix: verified Kiro Crew and CAO behaviour behind the design |
| [design/](design/), [docs/screens/](docs/screens/) | Visual mock, concept text and screenshots |
| `e2e/rig/` | The dev server, fake CAO, mock model, isolated-harness scripts and their tests |
| `e2e/tests/` | The Playwright journeys |
| [The App](../../../../../apps/cao-shelf/kiro-crew/README.md) | `apps/cao-shelf/kiro-crew/`, and the shared package in [`apps/cao-shelf/shelf-core/`](../../../../../apps/cao-shelf/shelf-core/README.md) |

## See also

- [Kiro Crew](../../../../../docs/kiro-crew.md): the task guide in CAO's docs that points here
- [Control planes](../../../../../docs/control-planes.md): choosing between the Web UI, CLI and MCP surfaces
- [MCP Apps](../../../../../docs/mcp-apps.md): the in-chat `ui://cao/dashboard` this App complements
- [HTTP API](../../../../../docs/api.md): the REST surface the backend calls
- [Web UI](../../../../../docs/web-ui.md): CAO's own browser dashboard
- [`examples/integrations/ops-mcp/`](../../../../../examples/integrations/ops-mcp/README.md): driving the same session lifecycle from an external MCP client
