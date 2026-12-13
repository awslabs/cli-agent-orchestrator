# CAO Shelf for Hermes

The Hermes version of [kiro-crew-cao-shelf](../kiro-crew-cao-shelf). It does not
keep a second copy of the backend: `dashboard/plugin_api.py` imports
`cao_shelf` from that example (`examples/kiro-crew-cao-shelf/backend`). What
changes is the host:

| Kiro Crew app | Hermes |
|---|---|
| `backend/server.py` plus the signed proxy | `dashboard/plugin_api.py`, mounted at `/api/plugins/cao-shelf/` inside the Hermes gateway. It imports the sibling `cao_shelf` package. |
| `ui/` React bundle | `desktop/plugin.js`, a native desktop page (no build step) |
| Remote-control chat and relay agent | Not in this version. The page asks, answers, starts and stops. It does not open a chat that reads CAO output. |

CAO must be on the same machine as the Hermes gateway, at `http://127.0.0.1:9889`
by default (auth off, which is CAO's default). The page polls every 5 seconds.
While nothing is asking, the backend stops polling CAO after 30 seconds.

## Install

From a checkout of this repository (the plugin imports the sibling example, so
copying this folder out on its own will not load):

```bash
ln -sfn "$PWD/examples/hermes-cao-shelf" ~/.hermes/plugins/cao-shelf
mkdir -p ~/.hermes/desktop-plugins/cao-shelf
ln -sfn "$PWD/examples/hermes-cao-shelf/desktop/plugin.js" ~/.hermes/desktop-plugins/cao-shelf/plugin.js
hermes plugins enable cao-shelf
```

Then in the desktop app, run **Reload desktop plugins** and open **CAO Shelf**
in the sidebar. The Python routes mount on the first request; the messaging
gateway does not need a restart for that.

`plugins.enabled` must list `cao-shelf`. Enabling the desktop half alone does
not import the Python.

## Tests

Engine tests (tiering, the CAO client, ask/answer/stop) stay with the Kiro Crew
example and run against its copy of the package:

```bash
cd examples/kiro-crew-cao-shelf
python -m pytest tests/test_cao_shelf_tiering.py tests/test_cao_shelf_cao_client.py \
  tests/test_cao_shelf_poller.py tests/test_cao_shelf_answer.py tests/test_cao_shelf_stop.py \
  tests/test_cao_shelf_history.py tests/test_cao_shelf_ledger.py tests/test_cao_shelf_guards.py \
  tests/test_cao_shelf_contract.py -q
```

The Hermes routes:

```bash
python -m pytest examples/hermes-cao-shelf/tests -q
```

`cao-server` does not have to be running. The shelf route then reports CAO
unreachable and an empty session list.
