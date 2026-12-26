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
| `desktop/plugin.js` | The page. **Build output** from `ui/src/`. Do not edit by hand. |
| `ui/` | TSX sources, Vite build config, vitest unit tests, build scripts |
| `install.sh` | Installer: links the plugin and `desktop/` into the Hermes home, enables it; `--uninstall` |
| `tests/` | Route tests, plugin-loader isolation test, installer tests and page tests (jsdom) |

## Build the page

Prerequisites: Node 20.19+ or 22.12+ (Vite requires it), and `python3` (the build
writes the inputs hash).

```bash
cd apps/cao-shelf/hermes/ui
npm ci
npm run build          # writes ../desktop/plugin.js and ../desktop/.inputs-sha256
npm run check:bundle   # size limit, import allowlist, no injection sinks
```

The build imports shared modules from `shelf-core/ui/` through the `shelf-core-ui`
alias. `desktop/plugin.js` is committed. Rebuild it after every source change and
commit the result.

## Develop and test

Type check, lint and run the vitest unit tests:

```bash
cd apps/cao-shelf/hermes/ui
npm run typecheck
npm run lint
npm run test:coverage   # coverage floors in vitest.config.ts
```

From the repository root, run the Hermes route tests:

```bash
uv run pytest -c pyproject.toml apps/cao-shelf/hermes/tests --ignore=apps/cao-shelf/hermes/tests/page -o addopts= -p no:cacheprovider -q
```

The tests do not use your `cao-server`. You can leave it running. They point the plugin at
a closed port on `127.0.0.1`. The shelf test checks that the response says CAO is
unreachable and that the session list is empty.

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

Check that the committed bundle matches the sources (drift check). The check runs the Kiro Crew
hasher with this page's stamp file: the committed inputs hash must be current, and a rebuild must
leave `desktop/` unchanged:

```bash
make -C apps/cao-shelf/hermes bundle-drift
```

The page tests render `desktop/plugin.js` in jsdom, with the React version of the Hermes
desktop app, against a scripted plugin API. They need Node.js 20.6 or later.

The installer tests run `install.sh` against a stub `hermes` (`tests/test_hermes_install_sh.py`).
`make -C apps/cao-shelf/hermes lint-sh` runs `shellcheck` on it, as CI does. The real-Hermes
test (`tests/test_hermes_install_rig.py`, marked e2e) needs a Hermes Agent checkout with its
environment (`uv sync --frozen` in it). It runs every Hermes command with the Hermes desktop
rig's isolation variables, so your own `~/.hermes` is not read or changed:

```bash
make -C apps/cao-shelf/hermes install-rig HERMES_AGENT_DIR=~/src/hermes-agent
```

CI runs the route tests in the **CAO Shelf apps** job on Python 3.12. The coverage floor is
94% (line and branch coverage combined). CI runs the tests again without the floor on
Python 3.11.
The **Hermes CAO Shelf page** job runs the full build pipeline (type check, lint, unit
tests, build, bundle guard, drift check) and then the page tests when the page, its
sources or its tests change.
