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

With several machines, these limits apply (details in
[Limits](../../../examples/ui/apps/cao-shelf/hermes/README.md#limits)):

- A secondary Hermes profile with the default `plugins.isolation: in_process` is read only when
  the focused agent is in that profile, over REST, as the one-machine page reads it. Its section
  for any other focus has no actions, and **Start session** does not offer it. Hermes runs that
  profile's REST routes in its plugin host but its plugin RPC in the gateway, and each profile's
  CAO Shelf data has one owner, so the RPC methods refuse there with `runtime_elsewhere`. Set
  `plugins.isolation: host` for the profile to use it from every section (Hermes issue:
  https://github.com/NousResearch/hermes-agent/issues/176343).
- On a URL connection that is not the window's own, Hermes Desktop sends a gateway call to the
  gateway's own profile (https://github.com/NousResearch/hermes-agent/issues/170968). So the page
  calls the `default` profile there through the gateway, and the focused agent's own named
  profile over REST only. Any other named profile there has no actions. Each call names the
  profile it is for, and each answer names the profile it ran in: a gateway launched as a named
  profile (`hermes -p work gateway`) refuses the `default` route's writes, and its section shows
  nothing and has no actions, unless the focused agent is on that route (then it is read over
  REST).
- A machine reached through a standalone `hermes dashboard` or `hermes serve` has two processes on
  one data directory. The first one that serves a call owns it (an OS lock on
  `plugin-data/cao-shelf/owner.lock`, held until that process exits); the other refuses every call
  with `runtime_elsewhere` and says which process runs it, and the page shows that line until the
  owner exits. Use the gateway for that machine. The lock may not hold on a network file system.
- A write that waits in the machine's Hermes behind a long call of the same connection sends
  nothing to CAO once the page has stopped waiting for it: it carries that time in the machine's
  clock (`expires_at`, from the clock the machine's answers carry) and the backend checks it
  before each CAO call and again before each part of the request it sends (past it after the
  headers went out: the rest is not sent, and the write is "not known"). A jump of the
  machine's clock between a read and the write moves that time by the same amount. CAO can still finish a request it got
  in time (type an answer, deliver an Ask) after the page said "not known".
- An Answer the machine has not answered may still be typed, so that terminal takes no other
  answer, on any card, until its reply comes. One sent through the gateway carries its time
  (`expires_at`): with no reply, the hold ends when that time runs out (at most 51 s after it was
  sent). One sent over REST carries none: it holds until its call ends, and Hermes Desktop ends a
  REST call after 30 s, after which the plugin may still type it.
- After a Start the page called "not known", Start is off on that whole machine (every profile),
  and no read turns it back on: CAO cannot tell a caller that a Start is over, and the page
  cannot tell which CAO a profile's backend sent it to. Once the start's time ran out and that
  machine's backend read CAO after the first answer the page got after that time (both on the
  machine's own clock: the answer's `served_at` and the shelf's `last_good_at`), the page
  offers **Start anyway**, over RPC or REST. Check the shelf first: that Start may still have
  made a session, and CAO answers a session listing that failed inside as an empty list
  (https://github.com/awslabs/cli-agent-orchestrator/issues/2075). A backend that sends no
  `served_at` (`main`'s) gets no Start anyway: the machine says to check the shelf and use
  **Reload desktop plugins** (or restart Hermes Desktop) to turn Start on again.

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
| `tests/` | Route tests, RPC method tests, plugin-loader isolation test and page tests (jsdom, with one machine and with several) |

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

CI runs the route tests in the **CAO Shelf apps** job on Python 3.12. The coverage floor is
94% (line and branch coverage combined). CI runs the tests again without the floor on
Python 3.11.
The **Hermes CAO Shelf page** job runs the full build pipeline (type check, lint, unit
tests, build, bundle guard, drift check) and then the page tests when the page, its
sources or its tests change.
