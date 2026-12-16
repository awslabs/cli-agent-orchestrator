# CAO Shelf for Hermes

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a plugin for the Hermes desktop app. It shows every CAO
session as a card, sorted into tiers (**Needs you**, **Live**, **Parked**, **Stale**). It has
controls to ask a conductor, answer a waiting terminal, start a session and stop a session.

This version does not have remote control (no chat). It does not read CAO output into a
chat.

For install, configuration, a guided tour, troubleshooting and removal, see the
[comprehensive documentation](../../../examples/ui/apps/cao-shelf/hermes/README.md) in
the example folder.

## Version

`plugin.yaml` carries the version (0.1.0).

## Files

| Path | Contents |
|------|----------|
| `plugin.yaml` | Plugin manifest (name, version, description) |
| `dashboard/manifest.json` | Dashboard plugin metadata (tab path, entry point, API file) |
| `dashboard/plugin_api.py` | FastAPI routes. Imports `cao_shelf` from `../shelf-core/`. |
| `desktop/plugin.js` | The page. Plain JavaScript with `jsx()` calls. No build step. |
| `tests/` | Route tests and plugin-loader isolation test |

## Develop and test

From the repository root, run the Hermes route tests:

```bash
uv run pytest -c pyproject.toml apps/cao-shelf/hermes/tests --ignore=apps/cao-shelf/hermes/tests/page -o addopts= -p no:cacheprovider -q
```

Run the shared backend tests:

```bash
uv run pytest -c pyproject.toml apps/cao-shelf/shelf-core/tests -o addopts= -p no:cacheprovider -q
```

Run the page tests (Node 20.6+):

```bash
cd apps/cao-shelf/hermes/tests/page
npm ci
npm test
```

The tests do not use your `cao-server`. You can leave it running. They point the plugin at a closed port on `127.0.0.1`. The shelf test checks that the
response says CAO is unreachable and that the session list is empty.

The page tests render `desktop/plugin.js` in jsdom, with the React version of the Hermes
desktop app, against a scripted plugin API. They need Node.js 20.6 or later.

CI runs the route tests in the **CAO Shelf apps** job on Python 3.12. The coverage floor is
94% (line and branch coverage combined). CI runs the tests again without the floor on
Python 3.11.
It runs the page tests in the **Hermes CAO Shelf page** job when the page or its tests
change.
