# CAO Shelf for Hermes

CAO Shelf shows your CAO sessions in the Hermes desktop app.

This example uses the same backend as the [Kiro Crew CAO Shelf](../kiro-crew/README.md). It does not keep a second copy of that backend. The file `dashboard/plugin_api.py` imports the package `cao_shelf` from `examples/ui/apps/cao-shelf/kiro-crew/backend`.

Only the host is different:

| Kiro Crew app | Hermes |
|---|---|
| `backend/server.py` and the signed proxy | `dashboard/plugin_api.py`. Hermes mounts it at `/api/plugins/cao-shelf/`. |
| The `ui/` React bundle | `desktop/plugin.js`. Hermes loads this file. You do not build it. |
| The remote-control chat | Not in this version. |

This version can ask a conductor, answer a waiting terminal, start a session, and stop a session. It does not open a chat. It does not read CAO output into a chat.

## What you need

1. Install CAO and Hermes on the same computer.
2. Start `cao-server` on `http://127.0.0.1:9889`. Leave CAO authentication off. Off is the CAO default.
3. Keep this repository checkout. Do not copy only this folder. The plugin loads the Kiro Crew backend from the sibling folder.
4. Use macOS or Linux. CAO needs tmux or herdr.

The page sends a request to the plugin every 5 seconds. If no page asks for the shelf for 30 seconds, the plugin stops its requests to CAO.

The plugin routes do not check a password or a signature themselves. The Hermes server does this for every path under `/api/`, and the plugin routes are under `/api/`. A request without the Hermes session token, or without a Hermes sign-in, gets 401. The plugin routes also refuse a body that is not JSON, a body that is not sent as `application/json` (415), and a body larger than 64 KiB (413).

## Install the plugin

Do these steps from the root of this repository.

1. Link the plugin folder:

```bash
ln -sfn "$PWD/examples/ui/apps/cao-shelf/hermes" ~/.hermes/plugins/cao-shelf
```

2. Make the desktop plugin folder:

```bash
mkdir -p ~/.hermes/desktop-plugins/cao-shelf
```

3. Link the page file. The file name must stay `plugin.js`. The folder name must stay `cao-shelf`.

```bash
ln -sfn "$PWD/examples/ui/apps/cao-shelf/hermes/desktop/plugin.js" ~/.hermes/desktop-plugins/cao-shelf/plugin.js
```

4. Enable the Python half of the plugin:

```bash
hermes plugins enable cao-shelf
```

5. Open the Hermes desktop app.
6. Run **Reload desktop plugins**. Open the command palette with ⌘K on macOS or Ctrl+K on Linux, then choose that command.
7. Open **CAO Shelf** in the sidebar.

Hermes loads the Python routes at the first request. You do not restart the messaging gateway for this plugin.

The plugin has two halves, and each has its own switch:

- The page (`plugin.js`). Hermes turns it on when it finds the file in step 6. Its switch is in **Settings → Capabilities → Plugins**.
- The routes (`dashboard/plugin_api.py`). The command in step 4 turns them on. It adds `cao-shelf` to `plugins.enabled`.

If only the page is on, Hermes does not import the Python, and the page cannot read CAO.

## Read the page

1. Read the line under the title. If CAO answers, the line shows the CAO address and the CAO version. If CAO does not answer, the line says that CAO is unreachable.

   - If CAO does not answer and the plugin has no earlier read, the page says **CAO is not reachable**. It does not say that there are no sessions.
   - If CAO does not answer and the plugin has an earlier read, the page shows that read and says so.
   - In both cases, **Start session**, **Ask**, **Answer** and **Stop…** are off until CAO answers again.
2. Read the count line. It gives the number of sessions in each tier: Needs you, Live, Parked, and Stale.
3. Read the cards. Each card is one session. The first row is the conductor. The chips under it are the helpers. A card shows five helper chips. If the session has more helpers, the last chip says **+N more**. Hold the pointer on it to see the other helpers.
4. Click **Show stale** if you want to see Stale sessions. Stale sessions stay hidden until you click that button.

A card with the badge **no conductor** has no conductor. **Ask** is not on that card.

## Ask the conductor

1. Find the session card.
2. Type the message in **Ask the conductor**.
3. Click **Ask**.

The page shows one of these results:

| CAO result | The page shows |
|---|---|
| `delivered` | delivered |
| `pending` | queued until the conductor is idle |
| `failed` | failed |
| `unknown` | not confirmed |

If the conductor changed after the page was drawn, nothing is sent. The page tells you to reload.

## Answer a waiting terminal

Do this only when a terminal status is `waiting_user_answer`.

1. Read the question on the card. It is the last line of the terminal that is not empty. Click **Last N lines** to see the lines before it.
2. Answer in one of two ways:
   - Click a suggested answer, such as **Approve** or **Deny**. The page sends it at once. There is no second click.
   - Type an answer, then click **Answer**.

The page reads the question again every 10 seconds and each time the terminal changes. If the question changes after you typed an answer, the page clears your answer and tells you. Read the new question before you answer.

The plugin reads the terminal again before it sends the answer, and sends it only to the question the page showed:

- If the terminal is no longer waiting, nothing is sent.
- If the terminal now asks something else, nothing is sent. The page reads the new question and clears your typed answer.
- If that question was answered in the last 30 seconds, for example from a second window, nothing is sent.
- If the question has no readable text, the page offers no way to answer until it can read one.

## Start a session

1. Click **Start session**.
2. Select a profile.
3. Type the full path of the working directory.
4. Type a session name if you want one. If you leave the name empty, CAO chooses the name.
5. Type a first message if you want one.
6. Click **Start**.

Nothing is sent before you click **Start**. If the start fails, click **Start** again in the same dialog. The same request is not a second session. When the start succeeds, the page shows the name of the new session.

## Stop a session

A stop removes the session in CAO. You cannot undo it.

1. On the session card, click **Stop…**.
2. Read the dialog. It names the session and each terminal that will stop.
3. If the text says that the session is working, read that warning. Then select **I understand this throws away work in progress**. **Stop session** stays off until you select it.
4. Click **Cancel** to send nothing. Or click **Stop session** to stop that session.

The plugin reads the session again before the stop. If the session changed, the plugin does not stop it. The page shows the result and the reason, for example `skipped, it changed since the list was made`.

## Run the tests

The tests do not use your `cao-server`. You can leave it running. The tests point the plugin at a closed port on `127.0.0.1`, so the shelf test checks that the response says CAO is unreachable and that the session list is empty.

1. From the repository root, run the Hermes route tests:

```bash
python -m pytest examples/ui/apps/cao-shelf/hermes/tests -q
```

2. From the repository root, run the backend tests. These tests cover the shared `cao_shelf` package in `examples/ui/apps/cao-shelf/kiro-crew/backend`, the same package the Hermes routes import:

```bash
python -m pytest \
  examples/ui/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_tiering.py \
  examples/ui/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_cao_client.py \
  examples/ui/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_poller.py \
  examples/ui/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_answer.py \
  examples/ui/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_stop.py \
  examples/ui/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_history.py \
  examples/ui/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_ledger.py \
  examples/ui/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_guards.py \
  examples/ui/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_contract.py \
  -q
```

3. Run the page tests. They render `desktop/plugin.js` in jsdom, with the React version of the Hermes desktop app, against a scripted plugin API. You need Node.js 20.6 or later.

```bash
cd examples/ui/apps/cao-shelf/hermes/tests/page
npm ci
npm test
```

CI runs the route tests in the **CAO Shelf apps** job, with a coverage floor of 94% (line and branch coverage combined) on Python 3.12 and again without the floor on Python 3.11, whenever anything under `examples/ui/apps/cao-shelf/` changes. It runs the page tests in the **Hermes CAO Shelf page** job when the page or its tests change.

## Where the plugin keeps its data

The plugin writes two files in `plugin-data/cao-shelf` under the Hermes home. For the default profile, that is `~/.hermes/plugin-data/cao-shelf`:

- `config.json`: the settings, such as the CAO address.
- `ledger.json`: the session history. It holds session names, terminal ids, counts and times. It holds no message text. It is on by default. To turn it off, set `persist_history` to `false` with `PUT /api/plugins/cao-shelf/config`.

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

3. If you also want to remove the settings and the session history, remove the data folder:

```bash
rm -r ~/.hermes/plugin-data/cao-shelf
```
