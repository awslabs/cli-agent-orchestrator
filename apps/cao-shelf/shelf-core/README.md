# CAO Shelf core

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a page that shows every CAO session on one screen. It has controls
to ask a conductor, answer a waiting terminal, start a session and stop a session.

This folder holds the shared Python package `cao_shelf`. Every host of the CAO Shelf imports
it. A host adds only its own page and the HTTP routes it serves. It does not copy this
package into the repository. The `ui/` folder holds host-neutral TypeScript modules for the
page. Each host imports them through a build alias (see `ui/README.md`).

## How hosts use it

| Host | How it imports `cao_shelf` |
|------|---------------------------|
| [Kiro Crew](../kiro-crew/README.md) | `install.sh` copies `cao_shelf/` into the installed App's `backend/`. When you run from the repository, `backend/server.py` imports it from this folder. |
| [Hermes](../hermes/README.md) | `dashboard/plugin_api.py` (the REST routes) and `dashboard/plugin_rpc.py` (the `plugin.cao-shelf.*` RPC methods the gateway calls, registered by `__init__.py`) import it from this folder. Both make the same `cao_shelf` calls, on one runtime per data directory (the Hermes host's own `dashboard/runtimes.py`). |

## Version

`cao_shelf.__version__` in [`cao_shelf/__init__.py`](cao_shelf/__init__.py).
The Kiro Crew App's `app.json` and `package.json` carry the same version. The manifest test
checks that they match.

## Architecture

The package has three layers. They are a read-only CAO client, a cache that the poller fills,
and a steering module that is the only writer to CAO.

```
 Host HTTP routes (Kiro Crew: http.py + auth.py; Hermes: plugin_api.py + the Hermes auth_middleware)
 Host RPC methods (Hermes: plugin_rpc.py, called by the gateway, which checks session:control)
       │
       ├── reads ──► Poller cache (poller.py)
       │                  │
       │                  └── GET only ──► CAO REST API (cao.py, loopback)
       │
       └── writes ──► Steering (actions.py)
                          │
                          └── GET then POST/DELETE ──► CAO REST API
```

Each host supplies its own authentication. The Kiro Crew host requires the gateway's
proxy signature on every request except `GET /health`. The Hermes host has two doors. Its REST
routes rely on the Hermes server's `auth_middleware`. Its RPC methods (`plugin_rpc.py`) are
called by the Hermes gateway, which runs a plugin method only for a connection that has the
`session:control` capability (Hermes `gateway/session_plugin_rpc.py` `call_plugin_rpc`), the
gate of a plugin slash command. Each check runs before the route or the method. A request body
(an RPC method's `body` too) must be at most 64 KiB.

The package uses only the Python standard library (3.11 or newer). Nothing in it needs installing.

## Modules

| Module | Purpose |
|--------|---------|
| `cao_shelf/tiering.py` | Pure functions: tiers, roles, orphans, counts, ordering and change signature. No I/O. |
| `cao_shelf/history.py` | Pure functions: closed helpers rebuilt from inbox rows, ledger merge. No I/O. |
| `cao_shelf/cao.py` | Read-only CAO client. Loopback only, no redirects, 4 MiB cap, timeouts. |
| `cao_shelf/poller.py` | Poller thread, cadence classes, caches and revisions. Reads only. |
| `cao_shelf/actions.py` | The only module that writes to CAO: ask, answer, start (with an optional `model`), stop plan and execute. |
| `cao_shelf/relays.py` | Remote-control relays: chat on `cao-remote-control` agent drives one CAO session. |
| `cao_shelf/http.py` | HTTP layer: `ThreadingHTTPServer` on loopback, the routes of the API contract, logging. |
| `cao_shelf/auth.py` | Proxy-signature verification: v1 and v2 (with a nonce cache). Both are required. |
| `cao_shelf/config.py` | Settings in `data/config.json` (mode 0600) and the atomic file writer. |
| `cao_shelf/ledger.py` | On-disk ledger of closed helpers in `data/ledger.json` (mode 0600). The header holds the CAO address; a ledger of another address is renamed aside. Ids, counts and times only. |
| `cao_shelf/prompts.py` | Prompt tail cleaning and the recognised prompt shapes (`mock_cli` yes/no, and Claude Code numbered menus from rendered screen text for a host with `screen_prompts`, with their question and the multi-select and multi-question forms only the terminal can answer: `read_screen`). |
| `cao_shelf/text.py` | Removes bidi, zero-width and C1 control characters. |
| `cao_shelf/gateway.py` | Calls to the Kiro Crew gateway for relay chats. Loopback only. |
| `cao_shelf/validation.py` | Closed-schema validator for request bodies. Unknown fields are rejected. |
| `cao_shelf/errors.py` | Error envelope and the codes the API contract allows. |
| `cao_shelf/served.py` | Hermes only: the profile a host served a call in (`served_profile`) and the check of the profile a write expects (`expect_profile`, `wrong_profile`); the backend clock on every RPC answer and on the REST shelf route's (`served_at`; `stamped`) and a write's time limit in it (`expires_at`, `request_expired`), which `actions.py` keeps before each CAO call. |
| `cao_shelf/options.py` | `HostOptions`: what a host turns on beyond the behaviour every host shares, all off by default. Kiro Crew's server (`http.App`) turns none on, so it behaves as it always has. The Hermes host turns them all on (`hermes/dashboard/plugin_api.py`, `OPTIONS`): `result_unknown` for a write CAO got but did not answer, the ask's check budget and the stop lock wait (`write_bounds`), connecting to `localhost`'s loopback numbers resolved once (`loopback_numbers`), a connect timeout counted as nothing sent (`connect_timeout_not_sent`), the Start wait from CAO's own allowance (`start_wait_from_cao`), a reason per refused Start (`start_error_reasons`), prompts read with `mode=screen` (`screen_prompts`) and Starts run on a worker thread whose result the page reads by key (`start_jobs`: `Actions.start_begin` and `start_result`, the plugin RPC's `start` with `background` and `start.result`). See api-contract.md, "Hermes only" and "Host options". |

## Files

| Path | Contents |
|------|----------|
| `cao_shelf/` | The package (see the module table above) |
| [ui/](ui/README.md) | Shared front-end modules (TypeScript, host-neutral). No host SDK imports. |
| [api-contract.md](api-contract.md), [schemas/](schemas/) | The contract between the backend and every page. The Kiro Crew page generates its TypeScript types from the schemas. |
| [fixtures/](fixtures/README.md) | Invented CAO data and the expected shelf output, made by `fixtures/_gen/make_fixtures.py` |
| `scripts/check_fixtures.py` | Checks that the committed fixtures equal the generator output and validate against `schemas/` |
| `tests/` | The package's tests. `cao_shelf_support.py` is shared with the Kiro Crew App's tests. |

## Develop and test

### Run the backend by hand

Kiro Crew starts the backend as `python backend/server.py` in the installed App and sets the
environment. From the repository, run the Kiro Crew entry point. It imports the package from
this folder:

```bash
PORT=9993 KIROCREW_PROXY_SECRET=dev-secret CAO_SHELF_DATA_DIR=<scratch>/data \
  python3 ../kiro-crew/backend/server.py
```

| Variable | Set by | Meaning |
|---|---|---|
| `PORT` | Kiro Crew (or `--port N`) | Port to listen on. Always bound to `127.0.0.1`; any other address is refused. |
| `KIROCREW_PROXY_SECRET` | Kiro Crew | Key for the proxy signature. Empty means every route except `/health` answers 401. |
| `CAO_SHELF_DATA_DIR` | Tests and the dev harness only | Where `config.json` and `ledger.json` live. Ignored when `KIROCREW_SPAWNED` is set; the default is `<app>/data`. |
| `CAO_SHELF_CAO_URL` | Tests and the dev harness only | Overrides `cao_url`. Ignored when `KIROCREW_SPAWNED` is set. Must be `http://127.0.0.1:<port>`, `localhost` or `[::1]`. |

Health route: `GET /health` returns `{"status":"ok"}`, needs no signature and never calls CAO.
Every other route needs the gateway's signature headers. To call the backend by hand, build
them with `cao_shelf.auth.signed_headers(secret, method, raw_target, body)`. The signed
target is the exact request-line target, query included.

SIGTERM and SIGINT shut it down cleanly (exit code 0). `--port` is the only argument.

### Run the checks

From this folder, `make check` runs all checks with the coverage floor (`make help` lists
the targets). The tests alone run with:

```bash
uv run --project ../../.. python -m pytest tests -q
```

`uv run` supplies pytest, pytest-cov, jsonschema, ruff, black, isort and mypy.

CI runs the same checks in the **CAO Shelf apps** job, and runs the tests again on
Python 3.11.

From the repository root:

```bash
uv run python -m pytest apps/cao-shelf/shelf-core/tests -q
uv run ruff check apps/cao-shelf/shelf-core
uv run black --check -l 100 apps/cao-shelf/shelf-core/cao_shelf apps/cao-shelf/shelf-core/tests apps/cao-shelf/shelf-core/scripts
uv run isort --check-only --profile black -l 100 apps/cao-shelf/shelf-core/cao_shelf apps/cao-shelf/shelf-core/tests apps/cao-shelf/shelf-core/scripts
uv run mypy --strict --config-file mypy.ini apps/cao-shelf/shelf-core/cao_shelf
```

Test servers use loopback ports 9991 to 9995 and pick the first free one. Tests that need no
socket use an in-process fake CAO (`tests/cao_shelf_support.py`).

### Behaviour worth knowing

* `revision` ignores the clock. `generated_at`, `snapshot_age_seconds` and every
  `idle_seconds` are left out of the change signature. Tier, `warm` and `poll_class` carry
  the thresholds the clock can cross, so a quiet fleet keeps its revision and gets the stub.
  The page computes ages from `last_active` itself.
* A history request (drawer or "All history") re-reads an inbox whose cache is older than 15 s
  (`HISTORY_OPEN_MAX_AGE`). The background poller still re-reads at most once per 5 minutes
  and only when the conductor's `last_active` moved. "All history" reads at most 4 sessions
  per call and none after 8 s of CAO time, oldest cache first. A failed read leaves that
  session's cache as it was and the answer marked incomplete.
* A host chooses some behaviours with `HostOptions` (`cao_shelf/options.py`) and the `Poller`'s
  `revision_base`. All are off by default,
  which is the Kiro Crew host (`cao_shelf/http.py` `App`); the Hermes plugin turns them all
  on. See [api-contract.md](api-contract.md#host-options).
* A failed Start returns `cao_error` with `detail.cao_status` and a fixed message. With the
  `start_error_reasons` option (Hermes) it also has `detail.reason`, the reason CAO declared
  on its error (the `X-CAO-Start-Reason` header, with `X-CAO-Start-Provider` and
  `X-CAO-Start-Init-Timeout-Follows-Setting`, `X-CAO-Start-Init-Timeout-Seconds` and
  `X-CAO-Start-Init-Timeout-Setting`, CAO releases after 2.8.0; the list is in
  [api-contract.md](api-contract.md#status-codes)), and this app's fixed message for that
  reason. A CAO that sends no such header is `unknown`. CAO's body is never read. Start accepts an optional `model` (1 to 128 characters of
  `[A-Za-z0-9._:/-]`). When set, the backend sends it as the `model` query parameter to
  CAO's `POST /sessions`. Send `null` or leave the field out for no model override; an empty
  string is refused.
* A Start waits 30 s for CAO. With the `start_wait_from_cao` option (Hermes) it waits CAO's
  own allowance for the started profile (`start_allowance_seconds` from CAO's
  `GET /agents/profiles/{name}/start-allowance`, in CAO releases after 2.8.0) plus 15 s:
  445 s at CAO's default `provider_init_timeout` of 60 s. A CAO that does not report it gets
  the fixed `FALLBACK_START_ALLOWANCE` (430 s) plus 15 s; an allowance that cannot be read
  is an error and the Start is not sent. `GET /api/profiles` then returns the server-wide
  value as `start_timeout_seconds`. If that runs out, CAO may still be starting the session:
  the answer is `504 cao_timeout` with `retryable` false and `detail.reason` `still_starting`,
  or, with the `result_unknown` option too (Hermes turns on both), `502 result_unknown` with
  `START_UNKNOWN_MESSAGE` and the same `detail.reason`; the Hermes page then closes the Start
  dialog and holds Start as for any Start whose outcome is not known. A provider that ran out of its own start time is
  `detail.reason` `provider_not_ready` (with `start_error_reasons`). See
  [api-contract.md](api-contract.md#start-wait).
* `GET /health` of CAO is read at start, after an outage and every 5 minutes (not every
  minute): the design budget of about 2.75 requests per tick leaves no room for it.
* Closed-helper history is read four sessions per tick. `history_total` stays `null` until
  every session was read once.
* `GET /api/status` reports `cao_error` as the error code string or `null`.
* The ledger also keeps `last_status` for each helper (a status word, never text).
