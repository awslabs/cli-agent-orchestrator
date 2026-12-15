# CAO Shelf for Hermes

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a plugin for the Hermes desktop app. It shows every CAO
session as a card, sorted into tiers (**Needs you**, **Live**, **Parked**, **Stale**), with
controls to ask a conductor, answer a waiting terminal, start a session and stop a session.

This version does not have remote control (no chat). It does not read CAO output into a
chat.

The plugin imports the shared backend package `cao_shelf` from
[`../shelf-core/`](../shelf-core/README.md). It does not keep a second copy. Only the host
is different:

| Part | Kiro Crew | Hermes |
|------|-----------|--------|
| Routes | `backend/server.py` with signed proxy | `dashboard/plugin_api.py`, mounted at `/api/plugins/cao-shelf/` |
| Page | `ui/` React bundle | `desktop/plugin.js` (plain JavaScript, no build step) |
| Remote control | Yes (chat on `cao-remote-control` agent) | Not in this version |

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

The tests do not use your `cao-server`. They point the plugin at a closed port on
`127.0.0.1`.
