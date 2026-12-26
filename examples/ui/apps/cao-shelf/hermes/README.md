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
5. Have `python3` on PATH. The installer uses it, also for `--uninstall`.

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

1. The user clicks **Answer** on a card and types a response.
2. The page sends `POST /api/plugins/cao-shelf/terminals/{id}/answer` through the Hermes
   plugin API (`pluginCtx.rest`).
3. The Hermes server's `auth_middleware` checks the session token. Without a valid token,
   it answers 401.
4. The plugin route checks that the body is JSON, is `application/json`, and is at most
   64 KiB.
5. The `cao_shelf.actions` module re-reads the terminal and its full output from CAO to
   confirm the prompt has not changed.
6. If the prompt matches, it sends `POST /terminals/{id}/input` to `cao-server`.
7. The response flows back through Hermes to the page.

**Polling cadence.** The page requests the shelf again after the `interval_seconds` of the
last response (the `poll_seconds` setting, 5 by default). After an error, it waits two times
longer each time, up to 60 seconds. If no request arrives
for 30 seconds, the plugin stops its requests to CAO.

This version does not have remote control (no chat forwarding to a conductor).

## Security model

**Authentication.** The plugin routes do not check a password or signature themselves.
The Hermes server checks every path under `/api/` with its `auth_middleware`. A request
without the Hermes session token, or without a Hermes sign-in, gets 401.

**Body checks.** The plugin routes refuse a body not sent as `application/json` (415),
not valid JSON (400), or larger than 64 KiB (413).

**Loopback only.** The backend talks only to CAO on `127.0.0.1`, `localhost` or `::1`.

**The steering module is the only writer.** `cao_shelf.actions` is the only module that
writes to CAO. Ask, Answer and Stop re-read CAO first. Start relies on its idempotency key.

**One runtime per data directory.** Hermes runs another profile's plugins in that profile's
host. The runtime is keyed by the data directory, so each profile keeps its own
configuration, history and CAO address.

## Install

Do these steps from the root of this repository.

1. Run the installer:

   ```bash
   apps/cao-shelf/hermes/install.sh
   ```

   It does these steps:

   - It checks that `hermes` is on PATH.
   - It links `apps/cao-shelf/hermes` to `~/.hermes/plugins/cao-shelf` (the Python routes).
   - It links `apps/cao-shelf/hermes/desktop` to `~/.hermes/desktop-plugins/cao-shelf` (the page).
   - It runs `hermes --profile default plugins enable cao-shelf`. The links are in the root
     home, so it enables the plugin there, also when `hermes profile use` chose another profile.

   Add `--cao-url http://127.0.0.1:PORT` when CAO is not on the default address. Add
   `--dry-run` to see the commands and run none. It uses `$HERMES_HOME` when you set it.
Like Hermes, it adds `$HERMES_DATA_DIR_SUFFIX` to `~/.hermes` (`-dev` gives `~/.hermes-dev`).
If Hermes is running when you use `--cao-url`, restart Hermes. A loaded plugin keeps its old
settings in memory, and a later Settings save writes them back. Or set the address in Settings.

2. Open the Hermes desktop app.
3. Run **Reload desktop plugins**. Open the command palette (⌘K on macOS, Ctrl+K on
   Linux), then choose that command.
4. Open **CAO Shelf** in the sidebar.

Hermes reads the page through a linked **folder**. It does not read a linked `plugin.js`
file. An older install linked the file, so the page did not load. Run the installer again:
it replaces that link with the folder link. Run it again also after you move this checkout.

| Exit code | Meaning |
|---|---|
| 0 | Done. |
| 1 | A file step failed (`mkdir`, `ln`, `rm` or the settings write). Fix the cause and run it again. |
| 2 | Usage: `hermes` or `python3` missing, shelf-core missing, a bad CAO address, a `HERMES_HOME` that is not the root home, or a path that is not the installer's. Nothing is changed. |
| 5 | A `hermes` command failed. |

To install by hand, do the same steps. The `rm` line removes the folder of an older
install. First check that the folder holds only `plugin.js`, and maybe `.hermes-package.json`
and `.inputs-sha256`. The `plugin.js` must be a link to a CAO Shelf `desktop/plugin.js`, or a
copy whose `.hermes-package.json` names `cao-shelf`. The installer makes the same check.
If you skip it, `ln` makes a link inside the old folder, and the page does not load.

```bash
mkdir -p ~/.hermes/plugins ~/.hermes/desktop-plugins
[ -L ~/.hermes/desktop-plugins/cao-shelf ] || rm -rf ~/.hermes/desktop-plugins/cao-shelf
ln -sfn "$PWD/apps/cao-shelf/hermes" ~/.hermes/plugins/cao-shelf
ln -sfn "$PWD/apps/cao-shelf/hermes/desktop" ~/.hermes/desktop-plugins/cao-shelf
hermes --profile default plugins enable cao-shelf
```

Hermes loads the Python routes at the first request. You do not restart the messaging
gateway for this plugin.

The plugin has two halves, and each has its own switch:

- The page (`plugin.js`). Hermes turns it on when it finds the file in step 3. Its switch
  is in **Settings → Capabilities → Plugins**.
- The routes (`dashboard/plugin_api.py`). `hermes plugins enable cao-shelf` turns them on. It adds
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

### Read the page

1. Read the line under the title. If CAO answers, it shows the CAO address and version.
   If CAO does not answer, it says CAO is unreachable.
   - CAO down and no earlier read: the page says **CAO is not reachable**. It does not
     say there are no sessions.
   - CAO down and an earlier read: the page shows that read and says so.
   - In both cases, **Start**, **Ask**, **Answer** and **Stop** are off until CAO answers again.

   When a session needs you, the title shows **NEEDS YOU: *N***. The Hermes sidebar has no
   count for a plugin item, so the count is in the page header.
2. Read the tier buttons. Each gives the number of sessions in one tier: Needs you, Live,
   Parked and Stale, over *N* h (where *N* is the `stale_hours` threshold). Click a button
   to show or hide that tier. Stale is hidden at first. The page keeps your choice.
3. Read the line under the buttons. It counts the terminals by status. Idle is not running.
4. Read the cards. Each card is one session. The first row is the conductor. The chips are
   the helpers. A card shows five chips. If there are more, the last says **+N more**.
   Hold the pointer on it to see the other helpers and their status. A Stale card is dimmed.
   A card with the badge **no conductor** has no conductor. **Ask** is not on that card.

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

1. Find the session card.
2. Type the message in **Ask the conductor**.
3. Click **Ask**.

| CAO result | The page shows |
|---|---|
| `delivered` | Message delivered to the conductor of *name*. |
| `pending` | Message queued: the conductor of *name* is busy and CAO will deliver it when it is idle. |
| `failed` | CAO could not deliver the message to the conductor of *name*. |
| `unknown` | CAO accepted the message for *name*; its delivery could not be confirmed. |

If the conductor changed after the page was drawn, nothing is sent. The page tells you to reload.

### Answer a waiting terminal

Do this only when a terminal status is `waiting_user_answer`.

1. Read the question on the card (the last non-empty line). Click **Last N lines** to
   see the lines before it.
2. Answer:
   - Click a suggested answer (**Approve** or **Deny**). The page sends it at once. There is no second click.
   - Or type an answer, then click **Answer**.

The page reads the question again every 10 seconds and each time the terminal changes. If
the question changes after you typed, the page clears your answer and tells you.

The plugin reads the terminal again before it sends, and sends only to the question the
page showed:
- Not waiting: nothing sent.
- Different question: nothing sent. The page reads the new question and clears your typed answer.
- Answered in the last 30 seconds: nothing sent.
- No readable text: no way to answer until one is available.

### Start a session

1. Click **Start session**.
2. Select a profile.
3. Type the full path of the working directory.
4. Type a session name (optional; CAO chooses if empty).
5. Type a first message (optional).
6. Type a model identifier (optional). Leave it empty to use the profile's model, or the
   provider's default. CAO can refuse to apply the model. When it does, the dialog stays
   open and tells you. The session runs with a different model.
7. Click **Start**.

Nothing is sent before you click **Start**. When the start succeeds, the page shows the
name of the new session. If the start fails, click **Start** again in the same dialog
(same request, not a second session).

### Stop a session

A stop removes the session in CAO. You cannot undo it.

1. On the card, click **Stop…**.
2. Read the dialog. It names the session and each terminal that will stop.
3. If it says the session is working, read that warning. Select **I understand this throws
   away work in progress**. **Stop session** stays off until you do.
4. Click **Cancel** to send nothing, or **Stop session** to stop.

The plugin reads the session again before the stop. If it changed, nothing is stopped. The
page shows the result and the reason, for example `skipped, it changed since the list was made`.

## Where the plugin keeps its data

The plugin writes to `plugin-data/cao-shelf` under the Hermes home. For the default
profile, that is `~/.hermes/plugin-data/cao-shelf`:

- `config.json`: settings (CAO address, thresholds, persist_history).
- `ledger.json`: closed-helper history. It holds session names, terminal ids, counts and
  times. It holds no message text. It is on by default.

## Troubleshooting

| You see | Cause and fix |
|---|---|
| "CAO is not reachable" and no sessions | Start `cao-server`, or fix the CAO address in **Settings** (or with `PUT /api/plugins/cao-shelf/config`). |
| CAO down with an earlier read | The page shows the old read and says so. It recovers when CAO returns. |
| Start, Ask, Answer, Stop are off | CAO is not answering. Start it or wait for it to return. |
| "forbidden_host" after changing the address | `cao_url` must be `http://` and loopback only. Fix it in **Settings** (or with `PUT /api/plugins/cao-shelf/config`). |
| "<name> is no longer waiting" | The terminal left `waiting_user_answer`. Nothing sent. |
| "<name> asks something new" | The prompt changed. Read the new question and answer again. |
| "answered moments ago" | Same prompt answered in last 30 s. Wait and try again. |
| "This session changed, reload" | The conductor or terminals changed. Reload. |
| Session name refused | Names must match `[A-Za-z0-9][A-Za-z0-9_-]{0,58}`. |
| 401 on every request | Sign in to Hermes. The plugin routes require a session token. |
| Page shows but cannot read CAO | Run `hermes --profile default plugins enable cao-shelf`, or run the installer again. |
| No CAO Shelf in the sidebar after Reload desktop plugins | `~/.hermes/desktop-plugins/cao-shelf` must be a link to the `desktop` folder, not a folder with a linked `plugin.js`. Run the installer again. |

## Remove the plugin

Run the installer with `--uninstall`. It does not remove the files in this repository.

```bash
apps/cao-shelf/hermes/install.sh --uninstall
```

It runs `hermes --profile default plugins disable cao-shelf` and removes the two links, or the
`plugin.js` link of an older install. It leaves a link that points to another checkout, and does
not disable that install. It works when `hermes` is gone too: it then skips the disable. Settings and history stay in `~/.hermes/plugin-data/cao-shelf`.
To remove them too, add `--purge-data`. It refuses `--purge-data` while the plugin link points to another
checkout, because the data belongs to that install.
