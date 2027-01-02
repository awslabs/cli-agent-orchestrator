# CAO Shelf for Hermes

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a plugin for the Hermes desktop app. It shows every CAO
session as a card, sorted into tiers (**Needs you**, **Live**, **Parked**, **Stale**). It has
controls to ask a conductor, answer a waiting terminal, start a session and stop a session.

The page shows and drives CAO as the Kiro Crew CAO Shelf page does, with the same words and
layout: the tier tags, the conductor line and helper chips, the terminals table under the
session name, the Ask form, the answer box, the error and orphan notes, the CAO and backend
banners and empty states, the Start dialog (Profile, Provider, Working directory, First
message, Session name, Model) and the Stop and Clean up stale dialogs. It reuses the shared
logic and stylesheet in `../shelf-core/ui/`. The stylesheet's colour tokens are renamed to
`--cs-*` and read from the Hermes theme (`ui/src/styles.ts`), so the Hermes kit's own tokens
inside the page are left as they are.

Kept from the Hermes page: the **NEEDS YOU: *N*** count in the title (the Hermes sidebar has
no badge for a plugin item), the CAO address and version line, a new read of a waiting prompt
every 10 seconds, the **Sends at once:** label on suggested answers and the typed answer
next to them.

On a Claude Code menu the card quotes the menu's question (the text above the options), not its
last line, which is the menu's footer. When the question changes while the box is open (the
10-second read, **Read again**), the box says **New question. Read it before you answer.**; a
typed answer for the old question is cleared, and the box says that instead. A Claude Code
question with several choices (multi-select) or a form of several questions (and its review
screen) gets no buttons and no typed answer: an answer sent from the shelf would pick one choice
and submit, or be recorded as the wrong answer. The card quotes the question and says to answer
it in the terminal; **Show prompt** still shows the form, and the backend refuses an answer to it
(`answer_in_terminal`).

Right before each Start the page asks `/profiles/{name}/start-timeout` with the dialog's
`idempotency_key`; the backend answers CAO's own allowance for that profile plus 15 s (445 s at
CAO's default `provider_init_timeout`) and its Start with that key waits exactly that. Over REST
the Start also carries that wait (`POST /sessions?start_timeout_seconds=N`), so a backend that lost
the lookup, say after a restart, still waits what the page was told. The page
waits 15 s longer, through the host's per-request `timeoutMs`, so it never gives up first. When
the lookup fails, the Start is not sent and the error shows in the Start dialog. Every other
request keeps the Hermes default of 30 s.

With several machines, the lookup goes to the machine the Start goes to, on the same route and
door: over the plugin RPC door it is the read method `profiles.start_timeout` and the Start's
deadline is 2 s of connect plus that wait plus 15 s (never less than the 47 s of any Start);
over REST it is the route above. On the RPC door the Start is sent with `background`: the
backend answers at once and runs it on a worker (`cao_shelf/start_jobs.py`, host option
`start_jobs`), since the gateway runs one connection's calls one after another and would hold
that machine's other calls for the whole wait; the page then reads `start.result` by the key until
it is final or that deadline passes. Each machine's backend reads its own CAO's allowance. A
machine whose plugin predates the lookup (no `profiles.start_timeout` method, or Hermes's own 404
for the route) still gets its Start, with that backend's fixed wait: the 47 s deadline over RPC,
30 s plus 15 s over REST. A REST
Start that got no answer (directly, or as the RPC door's fallback) holds its machine's Start until
its POST's send time plus the wait it was sent with, since its backend may still be starting it.
While a Start whose outcome is not known waits for a read of CAO, the page reads that machine in
full rather than by revision, so a quiet shelf still ends the hold.

The backend turns on the shared backend's host options (`HostOptions` in
`../shelf-core/cao_shelf/options.py`, set once in `dashboard/plugin_api.py` as `OPTIONS` for
the REST routes and the RPC door, so the backend of every machine has them): that long Start wait
with `still_starting`, a reason for each refused Start (the one CAO declares in the `X-CAO-Start-Reason` header of
its error),
prompts read from the rendered screen
(`mode=screen`) with Claude Code numbered menus as quick answers, their question, and the
Claude Code forms only the terminal can answer, a connect timeout counted as
nothing sent, and shelf revisions numbered from the clock so a restart never reuses one. The
Kiro Crew CAO Shelf leaves them off and keeps its own behaviour.

This version does not have remote control (no chat, no relay routes). It does not read CAO
output into a chat.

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

The size limit is 176 KiB (`MAX` in `ui/scripts/check-bundle.mjs`). The bundle is not minified, so
it can be read in review; with every machine's sections (#2040) and the Kiro Crew parity (#2048)
it is 157,462 bytes (153.8 KiB), over the 120 KiB limit it had before. 176 KiB is the smallest
multiple of 16 KiB that leaves sensible headroom (22,762 bytes, about 14 %); 160 KiB would leave
6 KiB. A raise needs its reason in the PR: CODEOWNERS owns `ui/scripts/`.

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

CI runs the route tests in the **CAO Shelf apps** job on Python 3.12. The coverage floor is
94% (line and branch coverage combined). CI runs the tests again without the floor on
Python 3.11.
The **Hermes CAO Shelf page** job runs the full build pipeline (type check, lint, unit
tests, build, bundle guard, drift check) and then the page tests when the page, its
sources or its tests change.
