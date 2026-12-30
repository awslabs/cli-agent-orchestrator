# CAO Shelf for Hermes

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a plugin for the Hermes desktop app. It shows every CAO
session as a card, sorted into tiers (**Needs you**, **Live**, **Parked**, **Stale**). It has
controls to ask a conductor, answer a waiting terminal, start a session and stop a session.

This version does not have remote control (no chat). It does not read CAO output into a
chat.

Which page shows depends on the machines Hermes Desktop has connected that the page can read. A
machine that is not connected (an SSH host not opened yet), not reachable, or run as another
profile cannot be read; it shows only its status line.

- Two or more machines the page can read: the machines page, with a section for each machine,
  and a **Machine** field in the **Start session** dialog.
- One machine the page can read, and it is the machine the page's own calls go to (the focused
  agent's machine, else the window's own): the one-machine page, with Settings.
- One machine the page can read, and the page's own calls go to another machine (for example the
  focused one is not reachable): the machines page, with a section for that machine.
- No machine the page can read: the one-machine page.

Each machine needs its own `cao-server` and this plugin. Each machine's backend talks only to the
CAO on its own loopback. See [Several machines](../../../examples/ui/apps/cao-shelf/hermes/README.md#several-machines).
For several machines, or one machine with agents on more than one Hermes profile, Hermes Desktop
needs the fix that sends a plugin's REST calls to the focused agent's machine and profile
(NousResearch/hermes-agent `f05d8aa717`, 10 Dec 2026; first in v1.0.3). Without it, those calls go
to the window's own machine and profile, so the page can show or change another machine's or
profile's sessions.

Each limit below is explained once, in
[Limits](../../../examples/ui/apps/cao-shelf/hermes/README.md#limits) in the guide. These apply
with several machines:

- A named profile on a URL connection that is not the window's own has actions only while the
  focused agent is in it.
- On such a connection, a gateway launched as a named profile (`hermes -p work gateway`) shows its
  `default` route with no sessions and no actions, unless the focused agent is on it.
- A secondary profile with the default `plugins.isolation: in_process` has actions only while the
  focused agent is in it.
- A write that waits in Hermes past the page's deadline sends nothing to CAO, except after a jump
  of that machine's clock, or a suspend or pause between the last check and the send.

These apply with one machine too:

- With a standalone `hermes dashboard` or `hermes serve` beside the gateway, only the first of
  the two processes to serve a call runs the CAO Shelf; the other refuses each call.
- After you update the plugin, restart every Hermes process that loads it.
- After a Start the page calls "not known", Start stays off on that machine until you choose
  **Start anyway**.
- On a Hermes Desktop with the list of machines (`host.agents`), also with one machine, an Answer
  with no reply yet holds its terminal: no other answer goes there for a while. A Desktop without
  that list holds nothing, as before.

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
| `__init__.py` | Registers the RPC methods with `ctx.register_rpc` (when Hermes has plugin RPC). |
| `dashboard/plugin_api.py` | FastAPI routes. Imports `cao_shelf` from `../shelf-core/`, and builds each data directory's runtime with every shelf-core host option on (`OPTIONS`; see [api-contract.md](../shelf-core/api-contract.md#hermes-only)), for the routes and the RPC methods alike. Kiro Crew's server turns none on. |
| `dashboard/plugin_rpc.py` | The `plugin.cao-shelf.<name>` RPC methods the page calls on each connected machine. Each makes the same `cao_shelf` call as its REST route, with the same checks (table in [api-contract.md](../shelf-core/api-contract.md#hermes-plugin-rpc-methods)). A call in a process that does not run the same profile's REST routes is refused with `runtime_elsewhere`; so is any call, on either door, while another process owns the data directory (`dashboard/runtimes.py`). |
| `dashboard/runtimes.py` | The runtime table both doors share and the owner lock of each data directory (`plugin-data/cao-shelf/owner.lock`, `own`, `runtime_for`). `plugin_api.py` loads it once per process under one fixed module name (`RUNTIMES_MODULE`), which a remount of the API keeps. Fork-safe: a child closes the lock files it inherited. |
| `desktop/plugin.js` | The page. **Build output** from `ui/src/`. Do not edit by hand. |
| `ui/` | TSX sources, Vite build config, vitest unit tests, build scripts. `ui/src/shared/` holds what this page adds to the shared `shelf-core/ui` modules: the machine rules and text, and the Hermes backend's own error codes and stop outcome. |
| `install.sh` | Installer: links the plugin and `desktop/` into the Hermes home, enables it; `--uninstall` |
| `tests/` | Route tests, RPC method tests, plugin-loader isolation test, installer tests and page tests (jsdom, with one machine and with several) |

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
alias; what only this page needs is in `ui/src/shared/`. `desktop/plugin.js` is committed. Rebuild it after every source change and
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

Run the page tests (Node 22.12+):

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
desktop app, against a scripted plugin API. They need Node.js 22.12 or later.

The installer tests run `install.sh` against a stub `hermes` (`tests/test_hermes_install_sh.py`).
`make -C apps/cao-shelf/hermes lint-sh` runs `shellcheck` on it, as CI does. The real-Hermes
test (`tests/test_hermes_install_rig.py`, marked e2e) is Linux only: it finds the Hermes
processes of its run in `/proc` to stop them, and skips where `/proc` is missing (macOS). It
needs a Hermes Agent checkout with its environment (`uv sync --frozen` in it). It runs every
Hermes command with the Hermes desktop rig's isolation variables, so your own `~/.hermes` is not
read or changed:

```bash
make -C apps/cao-shelf/hermes install-rig HERMES_AGENT_DIR=~/src/hermes-agent
```

CI runs the route tests in the **CAO Shelf apps** job on Python 3.12. The coverage floor is
94% (line and branch coverage combined). CI runs the tests again without the floor on
Python 3.11.
The **Hermes CAO Shelf page** job runs the full build pipeline (type check, lint, unit
tests, build, bundle guard, drift check) and then the page tests when the page, its
sources or its tests change.
