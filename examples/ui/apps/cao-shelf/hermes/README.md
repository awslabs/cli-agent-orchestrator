# CAO Shelf for Hermes

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a plugin for the Hermes desktop app. It adds a sidebar page that shows every CAO session as a card, sorted into tiers (**Needs
you**, **Live**, **Parked**, **Stale**). It has controls to ask a conductor, answer a
waiting terminal, start a session and stop a session.

This plugin uses the same backend as the
[Kiro Crew CAO Shelf](../../../../../apps/cao-shelf/kiro-crew/README.md). It does not keep
a second copy of that backend. The file `dashboard/plugin_api.py` imports the package
`cao_shelf` from [`apps/cao-shelf/shelf-core`](../../../../../apps/cao-shelf/shelf-core/README.md).
This document is the full reference: install, configure, use, troubleshoot and remove.

## Requirements

1. Install CAO and Hermes on the same computer.
2. Start `cao-server` on `http://127.0.0.1:9889`. Leave CAO authentication off. Off is the CAO default.
3. Keep this repository checkout. Do not copy only the plugin folder. The plugin loads the
   shared backend package from the sibling folder `shelf-core/`.
4. Use macOS or Linux. CAO needs tmux or herdr.

To see the sessions of more than one machine on one page, each machine needs its own
`cao-server` and the plugin. See [Several machines](#several-machines).

For several machines, or one machine with agents on more than one Hermes profile, use a Hermes
Desktop with the fix that sends a plugin's REST calls to the focused agent's machine and profile
(NousResearch/hermes-agent commit `f05d8aa717`, 10 Dec 2026; first in Hermes v1.0.3). An older
Desktop that already tells the page the focused agent still sends them to the window's own
machine and profile, while the page takes them to go to the focused agent's. The page can then
show one machine's or profile's sessions under another's name, and an action sent over REST can
change sessions on the wrong machine or profile.

## Architecture

The plugin has two halves: a Python backend (`dashboard/plugin_api.py`) and a page
(`desktop/plugin.js`). The Hermes server mounts the Python routes at
`/api/plugins/cao-shelf/`.

```
 Hermes desktop app
   │
   └── plugin.js (page, built from apps/cao-shelf/hermes/ui)
          │
          └── pluginCtx.rest(/api/plugins/cao-shelf/*) ──► Hermes server
                                                    │
                                                    │  auth_middleware checks session token
                                                    │
                                                    └──► plugin_api.py (FastAPI routes)
                                                              │
                                                              └── cao_shelf package ──► cao-server
                                                                  (shelf-core)          (127.0.0.1:9889)
```

**One action end to end (Answer):**

1. The user types a response on a card and clicks **Send answer**.
2. The page sends `POST /api/plugins/cao-shelf/terminals/{id}/answer` through the Hermes
   plugin API (`pluginCtx.rest`).
3. The Hermes server's `auth_middleware` checks the session token. Without a valid token,
   it answers 401.
4. The plugin route checks that the body is JSON, is `application/json`, and is at most
   64 KiB.
5. The `cao_shelf.actions` module re-reads the terminal and its output from CAO to confirm
   the prompt has not changed: the rendered screen (`mode=screen`) when CAO has it, the full
   output (`mode=full`) from a CAO that refuses `mode=screen` (`Actions._fresh_tail`).
6. If the prompt matches, it sends `POST /terminals/{id}/input` to `cao-server`.
7. The response flows back through Hermes to the page.

**Polling cadence.** The page requests the shelf again after the `interval_seconds` of the
last response (the `poll_seconds` setting, 5 by default). Each request after the first sends
the last revision it saw (`GET /shelf?since=N`); when nothing changed, the backend answers
`unchanged` and the page keeps its cards. The plugin numbers revisions from the clock
(hundredths of a second), so after Hermes restarts the plugin, a revision the open page kept
from before is never a current one, and the page gets the whole shelf. After an action, the
page reads the whole shelf again. While the browser reports the page hidden (`document.visibilityState`), it sends no
requests; it reads again at once when the page shows.
After an error, it waits two times
longer each time, up to 60 seconds. If no request arrives
for 30 seconds, the plugin stops its requests to CAO.

This version does not have remote control (no chat forwarding to a conductor).

**Several machines.** On the machines page (shown with two or more machines the page can read, or
with one that the page's own calls do not go to; see [Several machines](#several-machines)), the
page does not use `pluginCtx.rest` for every machine: that call goes to the focused agent's machine, or to
the window's own connection when no agent is focused. It calls each machine's own Hermes gateway with `host.requestProfile(route,
"plugin.cao-shelf.<name>", params)`. The Python half (`__init__.py`) registers these methods
with `ctx.register_rpc`. `dashboard/plugin_rpc.py` makes the same `cao_shelf` calls as the REST
routes, with the same checks (the table is in
[api-contract.md](../../../../../apps/cao-shelf/shelf-core/api-contract.md#hermes-plugin-rpc-methods)).
It adds the checks of the
[Hermes-only section](../../../../../apps/cao-shelf/shelf-core/api-contract.md#hermes-only):
a write for another Hermes profile is refused (`wrong_profile`), a write without a valid
`expires_at` is refused (`invalid_request`), and one past it sends nothing (`request_expired`). A
call is served only in the process that runs the same profile's REST routes; anywhere else it is
refused with `runtime_elsewhere`. An Answer's checks must end within 24 seconds.
Config has no RPC method. If the gateway of the machine that
`pluginCtx.rest` goes to has none of these methods (an older Hermes, or a gateway that has not
loaded its plugins since the install), that machine's section reads over `pluginCtx.rest`, as
the page does with one machine. This holds only while `pluginCtx.rest` goes to that section's
own route: the focused agent's machine and profile. After the focus moves, that section makes no
call until the page reads the machines again. The page asks a gateway that refused again within
about a minute, and it never uses both ways for one route at the same time. A write whose
refusal comes after the page's deadline for it (Hermes counts a gateway call's time only from
when its connection is open) is not sent over `pluginCtx.rest`: the page has stopped holding it,
so it says "not known" instead.

On a URL connection that is not the window's own, the focused agent's named profile is read
over REST only (`restOnly` in `ui/src/rpc.ts`): a gateway call there would run as the gateway's
own profile. Each call goes out only while `pluginCtx.rest` still goes to that route.

Every gateway call names the Hermes profile its route is for (`expect_profile`), and every
answer names the profile it ran in (`served_profile`: the profile whose Hermes home the call is
served in). The backend refuses a write for another profile before any CAO call
(`wrong_profile`), and the page shows a read answered by another profile as that: no sessions,
no actions. This covers a gateway launched as a named profile, which serves even the `default`
route of a secondary URL connection in that profile.

One page owner (`ui/src/owner.tsx`) sits above the one-machine page and the machines page and
never unmounts. It holds the notice, each machine's view, the dialog holds, the open **Stop**
dialog, the tier choice, which History drawers are open on which route, what is typed in the
Ask and Answer boxes and the Asks on their way, so an operation in flight is not dropped when a
section goes away or the page switches between one machine and several. It also keeps the list of machines for the calls an operation
keeps (a Stop whose plan comes after a switch still reaches its machine while that machine is
listed and ready, and nothing is called once the page is closed). The page decides which of the
two it shows from the current list of machines each time it draws, except while a dialog holds it.
The page's Starts are recorded apart from the page, in `ui/src/starts.ts`, for as long as the
plugin is loaded (see [the limit](#limits) on writes that wait in Hermes).

```
 Hermes Desktop ── plugin.js
   │
   ├── host.requestProfile(this computer) ──► gateway ──► plugin_rpc.py ──► cao-server (127.0.0.1)
   │
   └── host.requestProfile(Build VM) ──► gateway on the VM ──► plugin_rpc.py ──► cao-server on the VM (127.0.0.1)
```

## Security model

**Authentication.** The plugin routes do not check a password or signature themselves.
The Hermes server checks every path under `/api/` with its `auth_middleware`. A request
without the Hermes session token, or without a Hermes sign-in, gets 401.

**Body checks.** The plugin routes refuse a body not sent as `application/json` (415),
not valid JSON (400), or larger than 64 KiB (413).

**Loopback only.** The backend talks only to CAO on `127.0.0.1`, `localhost` or `::1`.

**The steering module is the only writer.** `cao_shelf.actions` is the only module that
writes to CAO. Ask, Answer and Stop re-read CAO first. Start sends an idempotency key, but the
page does not send a Start again after an outcome it could not learn.

**One runtime per data directory.** Hermes runs another profile's plugin REST routes in that
profile's host. The runtime is keyed by the data directory, so each profile keeps its own
configuration, history and CAO address. The RPC methods for several machines are not always
run there: with the default `plugins.isolation: in_process`, Hermes runs a secondary profile's
plugin RPC in the gateway. So the RPC methods refuse with `runtime_elsewhere` in a process that
does not own the profile's CAO Shelf, and build no runtime there. A standalone `hermes dashboard`
or `hermes serve` beside the gateway is refused too: one process holds the OS lock on
`plugin-data/cao-shelf/owner.lock`, and every other one refuses each call while it does, also when
the lock cannot be taken at all. See [Limits](#limits).

**Several machines.** Each machine's backend talks only to the CAO on its own loopback. The
page never sends a CAO address to another machine. The RPC methods have the same checks as
the REST routes (session name, terminal id, a JSON object body of at most 64 KiB). The Hermes
gateway lets a client call them only when it has the `session:control` capability. Hermes gives
that capability only to the connections it treats as the machine's operator: the Desktop app on
that machine, and a client signed in to that machine's Hermes dashboard or Webapp (also through
the dashboard's relay). These are the clients that can call the REST routes too, and a worker that
Hermes launched has neither. The page's calls name no chat, so each such client can call every
method, as it can call every REST route. The page never changes the focused agent.

## Install

Do these steps from the root of this repository.

Before the move to `apps/cao-shelf/hermes` the plugin was in `examples/ui/apps/cao-shelf/hermes`. A
link to that path breaks when you pull. Re-point both links and reload:

```bash
ln -sfn "$PWD/apps/cao-shelf/hermes" ~/.hermes/plugins/cao-shelf
ln -sfn "$PWD/apps/cao-shelf/hermes/desktop/plugin.js" ~/.hermes/desktop-plugins/cao-shelf/plugin.js
```

Then open the command palette (⌘K on macOS, Ctrl+K on Linux) and run **Reload desktop
plugins**.

1. Link the plugin folder:

   ```bash
   ln -sfn "$PWD/apps/cao-shelf/hermes" ~/.hermes/plugins/cao-shelf
   ```

2. Make the desktop plugin folder:

   ```bash
   mkdir -p ~/.hermes/desktop-plugins/cao-shelf
   ```

3. Link the page file. The file name must stay `plugin.js`. The folder name must stay
   `cao-shelf`.

   ```bash
   ln -sfn "$PWD/apps/cao-shelf/hermes/desktop/plugin.js" ~/.hermes/desktop-plugins/cao-shelf/plugin.js
   ```

4. Enable the Python half:

   ```bash
   hermes plugins enable cao-shelf
   ```

5. Open the Hermes desktop app.
6. Run **Reload desktop plugins**. Open the command palette (⌘K on macOS, Ctrl+K on
   Linux), then choose that command.
7. Open **CAO Shelf** in the sidebar.

Hermes loads the Python routes (`dashboard/plugin_api.py`) at the first request. The page with
one machine uses only these routes, so it needs no restart. The page with several machines also
calls the plugin's RPC methods (`__init__.py`). The gateway registers them only when it loads
its plugins. Step 4 asks a running gateway to load them. If no gateway was running, run
`hermes gateway restart` once. If you update a plugin that was already enabled, restart every
Hermes process that loads it on that machine: `hermes gateway restart`, and stop and start again
any standalone `hermes dashboard` or `hermes serve`. A process that keeps the old plugin takes no
lock, so two processes could write one data folder (see "Limit: updating from a plugin without
the lock" in [Limits](#limits)). An open page asks that gateway again within about a minute, so
you do not need to reopen it.

The plugin has two halves, and each has its own switch:

- The page (`plugin.js`). Hermes turns it on when it finds the file in step 6. Its switch
  is in **Settings → Capabilities → Plugins**.
- The routes (`dashboard/plugin_api.py`). The command in step 4 turns them on. It adds
  `cao-shelf` to `plugins.enabled`.

If only the page is on, Hermes does not import the Python, and the page cannot read CAO.

## Configuration

Change the settings in the page: click **Settings** under the cards, edit the fields and
click **Save**. **Settings** stays on when CAO is not reachable, so you can fix a wrong
address. A value out of range is refused, and the page shows why.

Settings are stored in `plugin-data/cao-shelf/config.json` under the Hermes home (default
`~/.hermes/plugin-data/cao-shelf/config.json`). The page reads and writes them through the
plugin's HTTP routes, which you can also call yourself:

| Route | What it does |
|---|---|
| `GET /api/plugins/cao-shelf/config` | Returns the current settings as JSON. |
| `PUT /api/plugins/cao-shelf/config` | Writes one or more settings. Send a JSON object with only the fields to change. |

Both routes require the Hermes session token (the same `auth_middleware` that guards
every `/api/` path). `PUT` requires `Content-Type: application/json` and a body under
64 KiB.

The Hermes web server checks every `/api/` request with its `auth_middleware`. It accepts
the session token in an `X-Hermes-Session-Token` header (or as `Authorization: Bearer
<token>`). By default the token is generated per server start and stored in the browser through a
one-use launch link. Outside the browser, set the environment variable
`HERMES_DASHBOARD_SESSION_TOKEN` before you start the server. You can also point it at a
file with `file:/path`. The default port is 9119.

Example — set `persist_history` to false (replace the token and port):

```bash
curl -X PUT http://127.0.0.1:9119/api/plugins/cao-shelf/config \
  -H "Content-Type: application/json" \
  -H "X-Hermes-Session-Token: $HERMES_DASHBOARD_SESSION_TOKEN" \
  -d '{"persist_history": false}'
```

There is no way to read the auto-generated token from the command line. If you need
`curl` access, set `HERMES_DASHBOARD_SESSION_TOKEN` before you start the Hermes server.
Use the `PUT /api/plugins/cao-shelf/config` route above.

| Setting | Default | Range | Meaning |
|---|---|---|---|
| `cao_url` | `http://127.0.0.1:9889` | `http://` and loopback host | Where CAO is. |
| `poll_seconds` | 5 | 3 to 60 | How often the backend reads CAO. The backend sends `interval_seconds` in each shelf response. The page waits `interval_seconds` between reads and backs off after an error. |
| `warm_hours` | 1 | 0.25 to 24 | Idle under this is "warm". |
| `stale_hours` | 48 | 2 to 720 | Idle at or above this is Stale. |
| `persist_history` | true | on or off | Keep the closed-helper ledger. |

## Guided tour of the page

The page has the layout and the words of the Kiro Crew CAO Shelf page, without remote
control. The Hermes page adds the **NEEDS YOU: *N*** count in the title, the CAO address and
version line, the **Sends at once:** label on suggested answers, a typed answer next to them,
and a new read of a waiting prompt every 10 seconds.

### Read the page

1. Read the lines under the title. The first counts the sessions. When CAO answers, the
   second shows the CAO address and version. When a session needs you, the title shows
   **NEEDS YOU: *N***. The Hermes sidebar has no count for a plugin item, so the count is in
   the page header.
2. When something is wrong, the page says what:
   - CAO down and no earlier read: **Cannot reach CAO.** with the address, and an **Open
     Settings** button. A CAO with authentication on shows **This CAO needs a sign-in.** The
     page does not say there are no sessions.
   - CAO down after an earlier read: a banner names the problem and says **Showing the last
     snapshot, *N* old. Actions are off until CAO answers.** The cards stay, dimmed.
   - The plugin backend stops answering after an earlier read: **Lost contact with the CAO
     Shelf backend.**, with the same snapshot line. Before any read: **Cannot reach the CAO
     Shelf backend.** and a **Try again** button.
   - CAO up and no sessions: **No CAO sessions yet.** with the one **Start session** button.
   - While CAO or the backend is down, **Start session**, **Ask**, the answer buttons,
     **Stop...** and **Clean up stale** are off. Each says why and points at the banner.
     **History**, **All history** and **Settings** stay on.
3. Read the tier buttons. Each gives the number of sessions in one tier: Needs you, Live,
   Parked and Stale, over *N* h (where *N* is the `stale_hours` threshold). Click a button
   to show or hide that tier. Stale is hidden at first. The page keeps your choice.
4. Read the line under the buttons. It counts the terminals by status. Idle is not running.
   If CAO has sessions whose names the shelf cannot address, a note says how many are hidden.
5. Read the sections: **Needs you**, **Live now**, **Parked, idle under *N* h** and **Stale,
   over *N* h, dimmed**, each with its count. An empty Needs you says **Nothing needs you.**;
   an empty Live now says **Nothing is working.**
6. Read the cards. Each card is one session:
   - The name, and a tag for its tier: **NEEDS YOU** (or **NEEDS YOU, error**), **LIVE**,
     **WARM, idle *N***, **PARKED, idle *N*** or **STALE, idle *N***.
   - The conductor line, for example **conductor (developer)**, with its status and age.
   - One chip per helper, with its status and age, **ORPHAN** when the terminal that created
     it is gone, and **(peer)** for a peer. A card shows five chips. If there are more, the
     last is **+*N***. Click it to open the details.
   - Click the session name to open the details: a table of every terminal (terminal,
     status, last_active, caller_id) and the poll class. Status is read off the screen, so
     treat it as a hint; last_active is the better clock.
   - A card with **no conductor** has a chip for its first terminal. **Ask** is off there,
     and a note says why. You can still answer a waiting helper or stop the session.
   - **conductor working, waiting on helper *name*** when the conductor waits on a helper.
   - A terminal in error says **reported an error**. The shelf cannot answer an error; look
     at that terminal in CAO.

When a session comes to need you, the page says so once (screen readers read it too).

### Read the history

CAO deletes a helper's terminal when the helper ends. The backend rebuilds the closed
helpers from the conductor's inbox rows.

1. Click **History** on a card. The number is the count of closed helpers. The drawer lists
   each closed helper, its row count, its last message time and its last status.
2. Click **inbox rows** to read the 3 newest rows of one helper. Each row is cut at 2,000
   characters.
3. Click **All history** under the cards to see the closed helpers of every session, newest
   first.

If only part of the inbox was read, the page says that older helpers may be missing.

### Ask the conductor

1. On the card, click **Ask**. A field opens with the cursor in it. Press Escape to close it.
2. Type the message (at most 8,000 characters).
3. Click **Send**.

The card says what CAO reported:

| CAO result | The card shows |
|---|---|
| `delivered` | Message delivered to the conductor of *name*. The button says **Sent**. |
| `pending` | Message queued: the conductor of *name* is busy and CAO will deliver it when it is idle. |
| `failed` | CAO could not deliver the message to the conductor of *name*. |
| `unknown` | CAO accepted the message for *name*; its delivery could not be confirmed. |

If the conductor changed after the page was drawn, nothing is sent. The card says **This
session changed, reload. Nothing was sent.** and offers **Reload**.

### When CAO does not answer

When CAO got an Ask, an Answer, a Start or a Stop but its answer did not come in time (or the
connection broke after the request went out), it may have done it. The page says so and does
not send it again by itself. The Ask or Answer box is cleared only if it still holds what was
sent: a newer draft typed while the call ran stays.

| Action | The page shows | What to do |
|---|---|---|
| Ask | CAO did not answer, so it is not known whether the message was sent. … | Check the conductor's chat before you ask again. |
| Answer | … not known whether the answer was typed. … | The page reads the question again and clears your answer. Read it before you answer. When the machine itself did not answer, that terminal takes no other answer for up to a minute: see "Limit: an Answer the machine did not answer" in [Limits](#limits). |
| Start | … not known whether the session started. … Check the shelf before you start it again. | The dialog closes and the shelf is read again. Start stays off on that whole machine until you choose **Start anyway**: see "Limit: Start after a not-known Start" in [Limits](#limits) for the steps. |
| Stop | `<name>: not known whether it stopped` | The next read shows whether the session is gone. The plan is used, so open **Stop…** again if it is still there. |

A Start over REST (`pluginCtx.rest`) that fails without the plugin's own error is "not known"
too: the page ends a REST Start 15 seconds after the plugin's Start wait (460 seconds at CAO's
default `provider_init_timeout` of 60 s; see [Start a session](#start-a-session)), and a call can
also fail before that (a dropped connection), while the plugin may still make the session.
A Start the plugin refused with its own error is a known failure, and so is a plain 4xx, which
Hermes answers before the plugin runs (a 401 from its sign-in check, a 404).

With several machines, the text starts "No answer from this machine in time" when the machine
itself did not answer. A refused connection to CAO, or a connection that timed out before it was
made, proves nothing was sent: the page shows the usual error (CAO is not reachable, or did not
answer in time), and you can try again.

### Answer a waiting terminal

Do this only when a terminal status is `waiting_user_answer`.

1. Read the question on the card and how long it has waited (**about *N* min**). On a Claude
   Code menu read from the screen, the question is the text above the options (for example
   **asks: "Which colour do you prefer?"**), not the menu's footer; otherwise it is the last
   non-empty line. Click **Show prompt** to see the lines before it.
2. Answer:
   - Click a suggested answer after **Sends at once:** (**Approve** / **Deny** for
     `mock_cli`; on this plugin, numbered menu options for `claude_code` when CAO supports
     `mode=screen` (older CAO servers show no suggestions for Claude Code)). The page sends it
     at once.
     There is no second click.
   - Or type an answer (at most 2,000 characters) next to them, then click **Send answer**.
   - A Claude Code question with several choices (multi-select), or a form of several questions
     (and its review screen, **1. Submit answers** / **2. Cancel**), has no buttons and no typed
     answer. The card quotes the question and says to answer it in the terminal. Recorded on
     Claude Code 2.1.358: an answer sent from the shelf there picks one choice and submits the
     form, or is recorded as the text of the first answer. **Show prompt** still shows the form,
     and the plugin refuses an answer to it from any page (`answer_in_terminal`, nothing typed).

The page reads the question again every 10 seconds and each time the terminal changes. When
the question changes while the box is open, the box says **New question. Read it before you
answer.**, so two questions with the same options (**1. Yes** / **2. No**) are told apart. If
you had typed an answer for the old question, the page clears it and says that instead. If the
prompt cannot be read, or has no readable text yet, the card says so and offers **Read
again**.

The plugin reads the terminal again before it sends, and sends only to the question the
page showed. The card says what happened:
- Not waiting: **is no longer waiting. Nothing was sent.** in place of the answer box,
  until a read shows a new question from that terminal; then the answer box is back.
- Different question: **asks something new. Nothing was sent.** The page reads the new
  question and clears your typed answer.
- Answered in the last 30 seconds: **was answered moments ago. Nothing was sent.**
- No readable text: no way to answer until one is available.
- With several machines, an Answer sent to a machine's gateway waits for another answer to the same
  terminal, makes these checks and starts to send the answer within 24 seconds; after that nothing
  is typed and the page says "Another answer to this terminal, or CAO, took too long, so nothing
  was typed. …". Read the question again and answer. That time is part of the page's own deadline for the Answer, so the
  page does not report "not known" while the Answer still waits.

### Start a session

1. Click **Start session**. The dialog **Start a session** opens.
2. Select a **Profile**. Its description shows under the list. While the profiles load, the
   list says **Loading profiles...**; with none, it says **No profiles found** and **Start**
   stays off.
3. Type a **Provider (optional)**, for example `claude_code`. The field shows the profile's
   provider as its placeholder, or "profile default" when the profile names none. Leave
   it empty to use the profile's provider; CAO falls back to `kiro_cli` when the profile
   names none.
4. Type the full path of the **Working directory (required)**.
5. Type a **First message (optional)**.
6. Type a **Session name (optional)**; CAO chooses one if it is empty. A name must start
   with a letter or digit and hold only letters, digits, dash and underscore, up to 59
   characters. The dialog says so at once, and **Start** stays off.
7. Type a **Model (optional)**. Leave it empty to use the profile's model, or the
   provider's default. CAO can refuse to apply the model. When it does, the dialog stays
   open and tells you. The session runs with a different model.
8. Click **Start**.

Nothing is sent before you click **Start**. A field left empty is not sent. Once you have
typed in the dialog, Escape and a click outside it do not close it; **Cancel** does. While
**Starting...** shows, nothing closes the dialog and **Cancel** is off: closing would not stop
the start, and a new dialog would start a second session. When the start succeeds, the dialog
closes, the page shows the name of the new session and reads the shelf again. If the start
fails with a known error, the dialog stays open with the error; change the form or click
**Start** again in the same dialog (same request, not a second session). If it is not known
whether it started, the dialog closes: see [When CAO does not answer](#when-cao-does-not-answer).

CAO answers a Start only once the CLI is ready, which can take minutes. **Start** reads
**Starting...** until then. The page waits as long as the backend does plus 15 s, in place of
the Hermes default of 30 s: right before each Start the page asks
`GET /api/plugins/cao-shelf/profiles/{name}/start-timeout?idempotency_key=...`, which answers CAO's
own allowance for that profile plus 15 s (445 s at CAO's default `provider_init_timeout` of 60 s;
CAO releases after 2.8.0 report it, an older CAO gets a fixed 445 s), and the backend's Start with
that key waits exactly that, while the page waits 15 s more (over a machine's gateway 17 s: the
connect too, so 462 s at the default). If the lookup fails, the Start is not
sent and the dialog shows the error. Only the Start waits longer; every other request keeps the
Hermes default.

With several machines, the wait is that of the machine you chose: the page asks that machine's
backend, on the same route as the Start (the RPC method `profiles.start_timeout`, or the
`start-timeout` route above when the page falls back to REST), and that backend reads its own
CAO's allowance.

The long Start wait, the reasons below, the `mode=screen` prompt read and the Claude Code menu
answers are options of the shared backend that this plugin turns on (`HostOptions` in
`cao_shelf/options.py`, set in `dashboard/plugin_api.py` for the backend of every machine). The Kiro Crew CAO Shelf leaves them
off and keeps its own behaviour: a 30 s Start wait, one message for a refused Start, and quick
answers for `mock_cli` only.

The reason a Start was refused is CAO's: CAO releases after 2.8.0 say it in an
`X-CAO-Start-Reason` header of their error, and the plugin shows its own message for it (CAO's
text is never shown). An older CAO says none, so the
Start error is the general one (the name may be in use, the folder missing or the profile not
installed).

- **CAO did not answer, so it is not known whether the session started. Check the shelf before
  you start it again.** The backend's wait (CAO's own start allowance plus 15 s) ran out while
  CAO may still be at work: the backend answers `502 result_unknown` with `detail.reason`
  `still_starting`. The Start dialog closes, the Start is not sent again with its key, and
  **Start session** stays off on that machine until the shelf was read after the Start's time
  ran out (then **Start anyway**). Watch the shelf for the session before you start it again.
- **The kiro_cli CLI started but did not become ready within CAO's start limit. Raise CAO's
  provider_init_timeout (now 60 s), or choose another provider.** CAO gave up on the CLI. The
  provider is named (here `kiro_cli`, which CAO uses when neither you nor the profile chose
  one). The number is the `provider_init_timeout` the provider's wait read, as that machine's
  CAO said it with the failure. When CAO says that value was the profile's own, the sentence
  says **Raise the profile's provider_init_timeout**: set `provider_init_timeout` in the
  profile. Otherwise set `CAO_PROVIDER_INIT_TIMEOUT` for `cao-server`: `kiro_cli`, `cursor_cli`
  and `omp` read only that one, whatever the profile sets. A CAO that did not say the number gets
  the sentence without one. Or type another **Provider**.
- **The mcode CLI started but did not become ready within its own start limit, which CAO's
  provider_init_timeout does not change.** The provider waited a fixed time, or a floor above
  `provider_init_timeout` (MiniMax Code and Kimi 120 s, Qwen and Antigravity 180 s, at CAO's
  default 60 s), so raising the setting below that floor changes nothing. Check that the CLI
  starts by itself, or type another **Provider**.

### Stop a session, or clean up stale ones

A stop removes the session in CAO. You cannot undo it.

1. On the card, click **Stop...**. Or, under the cards, click **Clean up stale (*N*)...**
   to stop stale sessions. It is off while nothing is stale. With several machines, each
   machine's section has its own **Clean up stale (*N*)...**, which plans and stops on that
   machine only. One Stop runs at a time, and its dialog stays open, with its results, after
   the stopped sessions leave the cards.
2. The dialog makes the list (**Making the list...**). It names each session, how long it
   has been idle, and each terminal that will stop. Nothing is ticked at first.
3. Tick the sessions to stop. In **Clean up stale sessions**, **Select all** ticks them all.
4. If a listed session is working or waiting for you, a **Heads up:** warning says so. To
   stop such a session from its card, first tick **I understand this throws away work in
   progress**.
5. Click **Cancel** to send nothing, or the red **Stop *N* sessions (*M* terminals)** button.

The plugin reads each session again before the stop. If one changed, it is not stopped.
The dialog lists the result for each session, for example `skipped, it changed since the
list was made`, and closes with **Done**. If the list is too old, it says **This list
expired. Close the dialog and open it again.**

## Several machines

Hermes Desktop can connect to more than one machine: this computer, an SSH host, a remote
gateway. Which page shows depends on the machines the page can read. A machine that is not
connected (an SSH host not opened yet), not reachable, or run as another profile cannot be read.

- Two or more machines the page can read: the machines page, with a section for each machine,
  and a **Machine** field in the **Start session** dialog.
- One machine the page can read, and it is the machine the page's own calls go to (the focused
  agent's machine, else the window's own): the one-machine page, with **Settings**.
- One machine the page can read, and the page's own calls go to another machine (for example the
  focused one is not reachable): the machines page, with a section for that machine.
- No machine the page can read: the one-machine page.

The one-machine page lists the other machines under **Other machines**. Each shows its name and
status line (for example `Lab box · Not connected. …`), with no sessions and no actions, so a
machine that is down stays in sight.

On the machines page, a section has the machine's name, a status line, that machine's tier
buttons and terminal counts, its sessions and its **All history** button.

In this section and the ones below, a machine's **route** is that machine and one of its Hermes
profiles: the page reads and calls a machine through one route, the focused agent's profile when
the focused agent is on that machine, else `default`. Another profile on the same machine is
another route. (Elsewhere in this guide, "routes" are the plugin's HTTP routes.)

### What each machine's section shows

- The tier buttons count that machine's sessions. The choice is one for the page: a tier you
  turn on or off in one section is on or off in every section, and on the page with one machine
  (it is stored as before).
- **History** on a card, its inbox rows and **All history** read that machine's backend only.
- The title's **NEEDS YOU: *N*** counts the sessions that need you on every machine shown. The
  page has one live region; when a session starts to need you it says so with the machine's name,
  for example `Build VM: pay needs you`.
- **Settings** is on the page only when it can read one machine, the one the page's own calls go
  to (a machine that is not connected, not reachable or run as another profile does not count).
  Each machine keeps its own
  settings, and the plugin reads and saves them over REST only, which reaches only the focused
  agent's machine. The machines page says so at the bottom.
- A session of the same name on two machines shows in each machine's section.

### Focus and the list of machines

- The page reads the list of machines again every 30 seconds. Until the first read answers,
  it shows **Reading CAO…** and reads nothing. After 4 seconds without an answer, it shows the
  one-machine page until the list of machines answers.
- When the focus moves to a chat in another Hermes profile on a machine, that machine's
  section starts again for the new profile. It shows nothing of the old profile.
- When the focus moves between machines and the list of machines stays the same, the page follows
  it at its next read of the machines (within 30 seconds): for example back to the page with one
  machine, with **Settings**.
- While a **Start session** or **Stop** dialog or **Settings** is open, the page does not switch
  between one machine and several. It switches at the next check after you close it.
- An open **History** drawer or **All history** stays open when a read moves its session to another
  tier or the list of machines changes. When the page switches between one machine and several, it
  stays open for the focused agent's machine and profile, the one the page with one machine reads.
  Other drawers close; open them again in their machine's section.
- Text typed in an **Ask** or **Answer** box stays when the page switches between one machine and
  several, on the same card of the focused agent's machine and profile, as an open drawer does. An
  Answer you typed is for the question it was typed under: when the box reads a new question, it is
  cleared and the box says so. A draft ends when what was sent is answered, or when a read no
  longer shows its session (for an Answer, its waiting terminal). A reply clears the box only if it
  still holds the text that was sent, for the same question, so text typed since (also in the box
  of the other page kind, after a switch) stays.
- Drafts, open drawers and a **Stop** pressed on the page with one machine also stay when Hermes is
  slow to tell the page its machine, and when a second machine connects at the same time. A reply
  that comes later still clears the sent text, and a Stop plan that comes later still opens the
  **Stop** dialog with Stop on.
- Limit: with no focused agent, a draft does not stay when the page switches. The page then reads
  the window's own Hermes profile, which the desktop app does not tell, so it cannot tell which
  machine section shows the same sessions. Copy the text first, or focus an agent of that machine.
- While an **Ask** is on its way, that card's **Ask** and **Stop** stay off, also after the page
  switches between one machine and several, and also with no focused agent. Its result shows when
  it comes, as before.
- On a Hermes Desktop with several machines, the page learns the machine and profile its REST
  calls go to before it shows anything, so its drawers stay open when a second machine connects.
- A **Start session**, **Settings** or **Stop** opened on the page sends only to the machine and
  profile its REST calls went to when it opened. After the focus moves to another machine or
  profile, it sends nothing and says so. Close it and open it again.
- With no focused agent, that is the Hermes window's own connection and profile. Once an agent is
  focused, or the window's connection changes, it sends nothing.
- When Hermes does not tell the window's own connection, or the focused agent cannot be read
  (Hermes gives no answer or only part of one), the page cannot name the machine, so these send
  nothing and say to focus an agent of the machine. A Hermes Desktop too old to tell the focused
  agent sends REST calls to the window's own connection, so there the page uses that one.
- When the list of machines is not read within 4 seconds, the page shows the page with one
  machine, and these rules stay as they are: a dialog sends only to the machine and profile its
  REST calls went to when it opened, and sends nothing when the page cannot name that machine.
- On the machines page, while the focused agent cannot be read, each machine is still read on
  its `default` profile (else its first), as with no focused agent, but **Start session** sends
  nothing on any machine.
  The dialog says "The desktop app does not tell which agent is focused, …". Focus an agent, then
  open Start again.
- Before the page's first read of CAO, its **Stop** is off (`Reading CAO…`).

### Actions and calls that get no answer

- Ask, Answer and Stop on a card go to the card's machine only. The notice starts with the
  machine's name, for example `Build VM: Message delivered to the conductor of pay.`
- One **Stop** runs at a time on the page: from the moment you press **Stop…** until its dialog
  closes, the other **Stop…** buttons are off and say why (`Another Stop is being planned. Wait
  for it, or cancel it.` while its plan is read). While the plan is read, a dialog says `Reading
  what Stop would end…` and has **Cancel**, which ends that Stop; a plan that comes after that is
  dropped. The page holds the Stop while it reads the plan, so a change between one machine and
  several does not lose it. A Stop's deadline counts its sessions: a one-session Stop gives up
  after the time of one session, not of 25.
- A **Stop** dialog stays open when its machine stops answering, its session leaves the list or
  the machine leaves the page. **Stop session** is then off and the dialog says why. A stop already
  sent still shows its result. The page sends nothing to a machine that left or cannot be read.
- A machine whose view has actions off (its CAO or its API does not answer, or it is not
  connected) is not called for questions either: the Answer box reads the question again when
  the machine answers.
- When a machine does not answer an Ask, an Answer, a Start or a Stop in time, the page says that
  it is not known whether it happened, and does not send it again by itself. See
  [When CAO does not answer](#when-cao-does-not-answer). When Hermes refused the call before it
  ran (for example `permission_denied` or `runtime_retired`), or the call never left (no
  connection to that machine), the page says so and that nothing was sent: the Ask text stays,
  and a **Stop** dialog stays open.
- When a **Start session** fails with a known reason (CAO refused it, say), the dialog keeps the
  form, with what you typed, and the page notice says it too, with the machine's name. If the
  machine's Hermes profile changed while it ran, the form starts again for the new profile, and
  the notice still says why the Start failed.

### The page with one machine

- With one machine, the page works as before, except for these changes:
  - On every Hermes Desktop, **Start session** stays off after a Start whose result is not
    known (see "Limit: Start after a not-known Start" in [Limits](#limits)).
  - On a Hermes Desktop that lists several machines (`host.agents`), also: the **Other
    machines** list; the card calls (below) and the **Start session**, **Settings** and **Stop**
    dialogs send only to the machine and profile they were read or opened on (see
    [Focus and the list of machines](#focus-and-the-list-of-machines)); an Answer with no reply
    holds its terminal (see "Limit: an Answer the machine did not answer"); and the page reads
    nothing while the machine its REST calls go to is not connected (below).
- On the page with one machine, every call of a card (**Ask**, **Answer** and the question it
  reads, **History**, **Stop**) and **All history** go to the machine and profile the cards were
  read from. After the focus moves, a session of the same name elsewhere is another session, so the
  cards' actions are off and say why, and none of their calls is sent, until the page has read the
  new machine or profile (at its next read, within a few seconds). That read's cards then act on
  it, also when the page reads it before its next read of the machines.
- When the machine the page's REST calls go to is not connected (an SSH host not opened yet), or
  every machine in the list is not connected, the page reads nothing and offers nothing: it shows
  each machine's name and status line, and reads the machine once Hermes has connected it. When
  the list of machines cannot be read, the page reads over REST as before.

### Status lines

The status line under each machine's name:

| Status line | Meaning |
|---|---|
| Reading CAO… | The first read of that machine has not answered yet. No actions until it does. |
| `http://127.0.0.1:9889 · <version>` | CAO on that machine answers. |
| CAO unreachable: … | `cao-server` on that machine does not answer. Start it there. |
| The CAO Shelf plugin is not enabled on this machine. | Hermes on that machine does not serve the plugin's methods. Set up the machine (below). |
| The CAO Shelf API on this machine is not answering: … | The machine is in the list, but its gateway did not answer. |
| This machine is not reachable: … | Hermes cannot reach the machine. |
| Not connected. … | An SSH machine that Hermes connects only when you open it. The page does not open the connection. Open the machine in Hermes (for example, start a chat on it), and the page reads it at its next check. |
| On this Hermes profile the CAO Shelf runs in the profile's plugin host, … | A secondary Hermes profile with `plugins.isolation: in_process` (see [the limit](#limits)). No actions on that machine. |
| This Hermes version does not tell the CAO Shelf which process runs this profile's shelf, … | The Hermes on that machine does not have the calls the plugin uses to tell which process owns the profile's data (a Hermes this plugin was not made for), so its RPC methods refuse rather than risk a second copy. The machine's gateway log has the reason once. If that machine's Hermes is older than the plugin (it lacks `HOST_PROCESS_ENV` in `hermes_cli/plugin_isolation.py` or `secondary_profile_home` in `hermes_cli/web_server_plugin_profiles.py`), update Hermes there; if Hermes is newer, update the CAO Shelf plugin there. No actions on that machine. |
| The desktop app sends this page's calls on this connection to the profile its gateway runs as, … | A named profile on a URL connection that is not the window's own, and not the focused agent's profile (see [the limit](#limits)). No actions on that machine. |
| This machine's backend runs this page's calls as another profile than this one, … | The machine's gateway answered as another Hermes profile than the route's, for example a gateway launched with `hermes -p work gateway` on a URL connection that is not the window's own. Its sessions are not shown, and no write is sent (the backend refuses one). Focus an agent of that route's profile (the section then reads over REST), or make the connection the window's own. |
| This machine's backend cannot tell which profile it serves, … | The Hermes on that machine could not name the profile whose home serves the page's calls (its `hermes_constants` lacks the call the plugin uses, or the call failed). Its sessions are not shown, and the backend refuses every write. Focusing another agent does not help: the gateway log on that machine says why, once. Update Hermes or the CAO Shelf plugin there. |

A machine that cannot be read does not stop the page or the other machines.

### Start a session on a chosen machine

With two or more machines, the **Start session** dialog has a **Machine** field.

1. Click **Start session**. It is off when no machine's CAO answers.
2. Choose the **Machine**. The default is the machine of the focused agent (the chat you have
   open). With no chat open, it is the machine of the Hermes window. The list has only the
   machines whose CAO answers. When the default machine cannot start a session, no machine is
   chosen: the field says "The default machine cannot start a session now. Choose a machine.",
   and **Start** stays off until you choose one.
3. Select a profile. The list comes from the chosen machine's CAO. When you change the
   machine, the page reads its profiles and clears the working directory. The same happens
   when the machine's Hermes profile changes while the dialog is open. **Start** stays off
   until the new profiles are read. When the focus moved to another Hermes profile on the
   machine since the page last read the machines, the dialog reads them again first, and asks
   nothing of the old profile.
4. Type the working directory: a path on the chosen machine.
5. Fill in the other fields and click **Start**, as in [Start a session](#start-a-session).
   The session starts on the chosen machine's CAO. When the focus moved to another Hermes
   profile on that machine since the page last read the machines, **Start** sends nothing, the
   dialog says "This machine's Hermes profile changed since Start opened, so nothing was sent.
   Open Start again.", and the page reads the machines again. Close the dialog and open Start
   again.

While a start is sent, the fields and the machine are off, and a change of the machine's Hermes
profile meanwhile does not change the form. **Start session** stays off on that machine until the
start has an answer, also if you leave the page and come back.

When its outcome is not known, the dialog closes, says to check the shelf, and that machine is
read again. **Start session** then stays off on that whole machine until you choose **Start
anyway**: see "Limit: Start after a not-known Start" in [Limits](#limits). A Start after that is
a new request with a new key.

After a known outcome (an error), the fields are on again; a changed form gets a new key.

### Set up a second machine

First check that Hermes Desktop on your computer has the REST fix named in
[Requirements](#requirements). Then do these steps on the second machine (for example, a VM that
Hermes Desktop reaches over SSH):

1. Install CAO and start `cao-server` on `http://127.0.0.1:9889` there.
2. Clone this repository there, and go to the root of the clone (`cd cli-agent-orchestrator`).
   The next step links to a path under it.
3. From the root of the clone, link and enable the plugin in the Hermes home that the desktop
   connects to:

   ```bash
   ln -sfn "$PWD/apps/cao-shelf/hermes" ~/.hermes/plugins/cao-shelf
   hermes plugins enable cao-shelf
   ```

4. Run `hermes gateway restart` on that machine if the page still says **The CAO Shelf plugin
   is not enabled on this machine.** The gateway registers the plugin's methods when it loads
   its plugins. The open page asks that machine again within about a minute.

The second machine does not need the page file (`desktop-plugins/cao-shelf/plugin.js`): the
page runs in Hermes Desktop on your computer. Each machine keeps its own settings and
history in its own `plugin-data/cao-shelf`.

The page calls one Hermes profile on each machine: the focused agent's profile when that
agent is on the machine, else `default`, else the first profile by name. Enable the plugin
in that profile.

### Limits

**Limit: a named profile on a URL connection that is not the window's own.** On a URL or
cloud connection other than the window's primary connection, Hermes Desktop sends the page's
calls to the profile that machine's gateway runs as, not to the profile asked for
(https://github.com/NousResearch/hermes-agent/issues/170968). REST calls (`pluginCtx.rest`) do
reach the profile asked for, but they go only to the focused agent's profile. So on such a
connection the page calls the `default` profile through the gateway, and the focused agent's own
named profile over REST only: that section reads and acts while the focus stays on it, and
**Start session** offers it. After the focus moves, it makes no call until the page reads the
machines again. Any other named profile there has no actions, and **Start session** does not
offer it. Focus an agent of that profile, or make that connection the window's own.

**Limit: a gateway launched as a named profile.** A gateway started as a named profile (for
example `hermes -p work gateway`) serves every gateway call of a URL connection that is not the
window's own in that profile, the `default` route's included. Each call names the profile its
route is for, and each answer names the profile it ran in, so the page shows such a route as run
as another profile: no sessions and no actions, and the backend refuses its writes
(`wrong_profile`) before any CAO call. A route whose profile is the focused agent's is read over
REST instead. Focus an agent of the profile you want, or make that connection the window's own.

**Limit: a secondary profile with `plugins.isolation: in_process`.** A Hermes profile other
than the one its gateway runs as, with the default `plugins.isolation: in_process`, is not
offered on the page from other machines. Its section shows the status line above and has no
actions, and **Start session** does not offer it. The reason is one owner for the profile's
CAO Shelf data (`plugin-data/cao-shelf`): Hermes runs that profile's plugin REST routes in the
profile's plugin host, but its plugin RPC in the gateway, so the RPC methods refuse there
instead of starting a second copy. On the focused agent's machine the section reads that
profile over REST, as the one-machine page does. To use the profile from every machine, set
`plugins.isolation: host` for it and restart its gateway. The open page asks it again within
about a minute. Hermes issue: https://github.com/NousResearch/hermes-agent/issues/176343.

**Limit: a standalone `hermes dashboard` or `hermes serve`.** When a machine is reached through
a standalone `hermes dashboard` or `hermes serve` (both deprecated by Hermes for this use), or
through a Desktop SSH connection to a remote Hermes too old for `hermes gateway tickets`, that
process runs the plugin's REST routes, and it passes the page's RPC calls on to the machine's
gateway, which runs them. Two processes then serve one `plugin-data/cao-shelf`. Only one of them
runs the CAO Shelf: the first one that serves a call takes an OS lock on
`plugin-data/cao-shelf/owner.lock` and keeps it until it exits. The other one builds nothing and
answers every call with "Another process on this machine runs this CAO Shelf (pid …, hermes …,
since …), and only one may, so this one does not. …". So the page on the other door shows that
line, with no actions, until the first process exits. The page asks again by itself (a machine
section within about a minute, the one-machine page at its next read), and the OS drops the lock
when the owner exits, after a crash too, so there is no stale owner to remove. Reach that machine
through its gateway instead (Hermes Desktop's own connection, `hermes webapp`, or a current
Hermes on the SSH remote), or stop the other process. The lock is `flock` (on Windows,
`msvcrt.locking`): on a network file system it may not hold, so keep the Hermes home on a local
disk. When the OS refuses the lock for another reason than another owner (a file system without
file locks: `ENOLCK`, `EOPNOTSUPP`), the process does not run the CAO Shelf either (it fails
closed): every call answers "This CAO Shelf cannot lock owner.lock in its data folder (…), so it
does not run: …", with the OS error. A gateway restart can show the line for a few seconds, while the old process finishes
exiting.

**Limit: updating from a plugin without the lock.** A Hermes process that loaded an older CAO
Shelf plugin (one without `owner.lock`) keeps running that code until it exits: it takes no lock,
so a process with the new plugin cannot see it, takes the lock beside it, and both then write the
same `plugin-data/cao-shelf` (its history can be overwritten). So after you update the plugin,
restart every Hermes process that loads it on that machine: `hermes gateway restart`, and stop
and start again any standalone `hermes dashboard` or `hermes serve`. From then on, the lock
keeps one process per data folder.

**Limit: a write that waits in Hermes before it runs.**

*What you see.* A Hermes gateway runs the calls of one connection one after another. So an Ask,
an Answer, a Start or a Stop can wait there behind a long call of the page on that machine, such
as a Stop of many sessions. A Start is not such a long call: the plugin answers it at once and
makes the session beside the machine's other calls, and the page reads the Start's result
(`start.result`) every 2 seconds until it is known, so the shelf of that machine, its questions,
Ask, Answer and Stop keep working while CAO starts the CLI. The page may say "No answer from this machine in time" first. A
write that runs after the page stopped waiting does nothing: the plugin refuses it with "This
request reached this machine too late …, so nothing was sent to CAO".

*What the plugin guarantees.* Every write carries the time, in that machine's clock, when the
page stops waiting for it (`expires_at`). The page learns that clock from the plugin's answers
(`served_at`), so the machines' clocks do not need to agree. The page sends no write to a
machine before it has read that machine's clock once. After that time, the plugin sends nothing
of the write to CAO:

- Before each CAO call, it checks that the call can end in the time left.
- After it connects to CAO, it checks the time again before each part of the request.
- When the time runs out after part of a request went out, the rest is not sent and the write
  is "not known". A Stop marks the sessions it has not stopped yet "not stopped".

This bounds the plugin's own request only. CAO finishes a request it got in time: it types an
accepted answer, and delivers a stored Ask message when the conductor is ready. So a write can
still take effect after the page said "not known". How the page sets the time is in
[api-contract.md](../../../../../apps/cao-shelf/shelf-core/api-contract.md#the-write-expiry-served_at-expires_at).

*The remaining limits.* A jump of that machine's clock (set by hand, or a large NTP step)
between the page's read and the write moves that time by the same amount. And the plugin's last
check of the time and its send to CAO are two steps: if the machine sleeps, or the plugin is paused,
between them, the write can still go out after that time. CAO takes no deadline of its own, so
only CAO could close this.

**Limit: an Answer the machine did not answer.** While an Answer waits for its machine's reply,
or after the machine did not answer it (the text starts "No answer from this machine in time"),
that Answer may still wait in its Hermes and be typed. So the page offers no other answer to that
terminal: its buttons are off and it says "Answering is off for this terminal: …". Leaving the page
or coming back, and a switch between one machine and several, keep it. A reply ends it at once.
With no reply, the hold of an Answer sent through the machine's gateway ends 51 seconds after you
pressed it, the page's deadline for that call. The Answer carries a time a little before that
(`expires_at`), after which the plugin does nothing of it. The buttons come back at the next read
of the question. An Answer sent over REST (the one-machine page, or a machine
read over REST) carries no time, so it holds until its call ends. Hermes Desktop ends a REST call
with no reply after 30 seconds (desktop `electron/hardening.ts` `DEFAULT_FETCH_TIMEOUT_MS`; the
web app's `src/lib/browser-transport.ts` `DEFAULT_TIMEOUT_MS`): the hold ends then, and the plugin
may still type that answer. A reply that says "not known" turns nothing more off: the plugin itself
refuses a second answer to the same question for 30 seconds. On a Hermes Desktop without
`host.agents`, the page holds nothing, as before.

**Limit: Start after a not-known Start.** After a Start the page calls "not known", or one
still waiting for its answer, the page keeps Start off on that whole machine, every profile of
it, and offers **Start anyway** only after that start's time has run out (the steps below). Over
RPC that time comes after the Start's `expires_at`, after which the plugin sends nothing of the
Start, so a second start cannot go out while the plugin could still send the first. A Start over
REST carries no `expires_at`: there the time bounds the page's wait, not the plugin's send, and the
plugin may still make the session after it (see
[When CAO does not answer](#when-cao-does-not-answer)). No read turns
Start back on: CAO cannot say that a Start is over, and the page cannot tell which CAO a
profile's plugin sent it to (that profile's `cao_url` can change in Settings, and `localhost` and
`127.0.0.1` can be one CAO). A Start whose result is known (it started, or CAO refused it) ends
its hold at once. The page keeps this record while the plugin is loaded: leaving the page and
coming back, or a switch between one machine and several, keeps it, also on a Hermes Desktop
without several machines. To start again after a not-known Start:

1. Wait until the start's time has run out: the plugin's Start wait for that profile plus
   about 17 seconds after you pressed Start (over a machine's gateway the connect's 2 s and 15 s;
   over REST 15 s). At CAO's default `provider_init_timeout` of 60 s the wait is 445 s, so that is
   about 462 seconds (7.7 minutes); a profile with its own 300 s waits 1275 s, about 1292 seconds
   (21.5 minutes). A Start whose result came back (it started, or CAO refused it) holds nothing.
   Until
   then the machine says "Start is off on this machine: the last start's result is not known.
   It stays off until that start's time has run out and this machine has read CAO since then."
2. Wait for a read of that machine that its backend made after that time, of any profile. That
   is about one more read: the first answer the page gets after the start's time ran out can
   still show a list read before it, so the page waits for a read of CAO that began after that
   answer. Both times are the machine's own clock (the answer's `served_at` and the shelf's
   `last_good_at`), so a machine clock that is off from yours does not matter. A read that does
   not reach CAO does not count. The machine then offers **Start anyway** and says that start
   may still have made a session.
3. Check the shelf for the session that start may have made.
4. If it is not there, press **Start anyway**. Start is on again on that machine, and the next
   Start is a new request. A retry with the same key is not offered, because CAO does not keep
   the key once that session is stopped. Start pressed on a machine that is still held (the
   focus moved there since the page last drew its button) is refused with the same text, and
   nothing is sent.
5. If a second session shows up later, the first start made it: stop the one you do not need.

The steps are the same over REST (the one-machine page, and a machine the machines page reads
over REST): the plugin's shelf answers carry the machine's clock there too, for step 2 only. A
machine whose CAO Shelf plugin is older and sends no clock never gets step 2. It says "This
machine's answers do not carry its clock, …". Check the shelf, then run **Reload desktop
plugins** from the command palette (⌘K or Ctrl+K), or restart Hermes Desktop: a new load of the
plugin starts with no record of Starts, so Start is on again.

**Limit: CAO cannot say that a Start is over.** A Start's time bounds the plugin's request to
CAO, not CAO's own work. CAO makes the session in a worker that keeps running when the request
that started it has gone (`create_terminal` in CAO's `terminal_service.py`), and that worker can
wait or run after the plugin gave up. CAO keeps a Start's request key only with the session it
made, and cannot tell a caller that the request of a key is still running or is over. So no read
shows that the first start made no session, and the page leaves that choice to you (**Start
anyway**). CAO also answers a session listing that failed inside as an empty list
(`GET /sessions` gives `200 []` when `list_sessions` in CAO's `session_service.py` hits an
error), and the plugin cannot tell that from a machine with no sessions, so the shelf you check
can miss that session.
CAO issue: https://github.com/awslabs/cli-agent-orchestrator/issues/2075.

## Where the plugin keeps its data

The plugin writes to `plugin-data/cao-shelf` under the Hermes home. For the default
profile, that is `~/.hermes/plugin-data/cao-shelf`:

- `owner.lock`: the lock of the one process that runs this CAO Shelf (its pid, kind and since
  when). The OS drops it when that process exits; the file itself can stay. Do not remove it,
  or the folder, while a Hermes process that loaded the plugin still runs (see
  [Remove the plugin](#remove-the-plugin)).
- `config.json`: settings (CAO address, thresholds, persist_history).
- `ledger.json`: closed-helper history. It holds session names, terminal ids, counts and
  times. It holds no message text. It is on by default.

## Troubleshooting

| You see | Cause and fix |
|---|---|
| "Cannot reach CAO." and no sessions | Start `cao-server`, or fix the CAO address in **Settings** (or with `PUT /api/plugins/cao-shelf/config`). |
| CAO down with an earlier read | The banner says "Showing the last snapshot". The page recovers when CAO returns. |
| "Lost contact with the CAO Shelf backend." | The plugin routes stopped answering. Check that Hermes is running and the plugin is enabled. |
| Start, Ask, answers, Stop are off | CAO or the backend is not answering. The banner says which. Start it or wait for it to return. |
| "forbidden_host" after changing the address | `cao_url` must be `http://` and loopback only. Fix it in **Settings** (or with `PUT /api/plugins/cao-shelf/config`). |
| "<name> is no longer waiting" | The terminal left `waiting_user_answer`. Nothing sent. |
| "<name> asks something new" | The prompt changed. Read the new question and answer again. |
| "answered moments ago" | Same prompt answered in last 30 s. Wait and try again. |
| Start says "it is not known whether the session started" and the dialog closed | The backend stopped waiting before CAO answered (`502 result_unknown`, `detail.reason` `still_starting`). Watch the shelf for the session; start again (**Start anyway**) only if it does not appear. |
| Start says the CLI "did not become ready within CAO's start limit" | Raise `provider_init_timeout` (`CAO_PROVIDER_INIT_TIMEOUT`) for `cao-server`, or choose another provider. |
| "This session changed, reload" | The conductor or terminals changed. Reload. |
| Session name refused | Names must match `[A-Za-z0-9][A-Za-z0-9_-]{0,58}`. |
| 401 on every request | Sign in to Hermes. The plugin routes require a session token. |
| Page shows but cannot read CAO | Run `hermes plugins enable cao-shelf` (step 4 of install). |
| A machine says "The CAO Shelf plugin is not enabled on this machine." | If the plugin is not installed there, set up that machine: [Set up a second machine](#set-up-a-second-machine). If it is installed and enabled (also after you update it), that machine's gateway has not loaded the plugin's methods yet: run `hermes gateway restart` there. The page asks again within about a minute; you do not need to reopen it. Check that the plugin is enabled in the Hermes profile the page calls (see the end of that section). |
| A machine, or the page, says "Another process on this machine runs this CAO Shelf (pid …)" | A standalone `hermes dashboard` or `hermes serve` and the gateway serve the same Hermes home, and the other one runs its CAO Shelf. Use that machine through its gateway, or stop the other process. The page asks again by itself; see [Limits](#limits). |
| A machine says "Not connected." | Open that machine in Hermes. The page does not open an SSH connection itself. |
| A machine, or the page, says "This CAO Shelf cannot lock owner.lock in its data folder (ENOLCK: …)" | The Hermes home is on a file system without file locks (some network or FUSE mounts). The plugin refuses to run there rather than risk two copies on the same data. Move the Hermes home to a local disk. See [Limits](#limits). |

## Remove the plugin

1. Disable the plugin:

   ```bash
   hermes plugins disable cao-shelf
   ```

2. Remove the two links. Do not remove the files in this repository.

   ```bash
   rm ~/.hermes/plugins/cao-shelf
   rm ~/.hermes/desktop-plugins/cao-shelf/plugin.js
   ```

3. If you also want to remove settings and history, first make every Hermes process that loaded
   the plugin on this machine exit: `hermes gateway stop` (or restart it), and stop any
   standalone `hermes dashboard` or `hermes serve`. Disabling the plugin does not unload it from
   a process that runs it: that process keeps its CAO Shelf runtime and the open lock on
   `owner.lock`, and can still write `ledger.json`. Removing the folder under it would let
   another process take a new lock beside it and write the same data. Then remove the data
   folder:

   ```bash
   rm -r ~/.hermes/plugin-data/cao-shelf
   ```
