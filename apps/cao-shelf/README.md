# CAO Shelf

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf shows every CAO session on one page. You can ask a conductor,
answer a waiting terminal, start a session and stop a session from it.

## Purpose

Operators who run many CAO sessions need one place to see which sessions need attention,
which are working, and which have been idle for days. The CAO Shelf sorts sessions into four
tiers (**Needs you**, **Live**, **Parked**, **Stale**) so one glance answers those
questions. CAO stays the source of truth: the Shelf keeps no orchestration state of its own.

## How the folders relate

One shared Python package (`cao_shelf`) holds the backend logic. It contains the CAO client,
the poller, the session projection into tiers, and the steering actions (ask, answer, start,
stop). Each host folder adds the page and the HTTP routes for one desktop app.

```
 apps/cao-shelf/
 ├── shelf-core/        ◄── shared cao_shelf package (Python, stdlib only)
 │     ├── cao_shelf/        the package
 │     ├── api-contract.md   the route contract
 │     ├── schemas/          JSON schemas for every response
 │     └── fixtures/         test data
 ├── kiro-crew/         ◄── Kiro Crew App (page + backend + remote control)
 │     ├── backend/          entry point
 │     ├── ui/               React page
 │     ├── agents/           relay agent for remote control
 │     └── install.sh        installer
 └── hermes/            ◄── Hermes desktop plugin (page + routes, no remote control)
       ├── dashboard/        FastAPI routes + manifest
       ├── ui/               React page (TSX), built into desktop/
       └── desktop/          built page (plugin.js)
```

| Folder | What it is | Version |
|--------|------------|---------|
| [`shelf-core/`](shelf-core/README.md) | The shared `cao_shelf` package, its contract, schemas, fixtures and tests | `cao_shelf.__version__` |
| [`kiro-crew/`](kiro-crew/README.md) | The Kiro Crew App: ask, answer, start, stop, and the remote-control chat | `app.json` and `package.json` |
| [`hermes/`](hermes/README.md) | The Hermes desktop plugin: the Kiro Crew page (ask, answer, start, stop, clean up stale) without remote control. It turns on shelf-core's host options (a long Start wait, Start error reasons, screen prompts with Claude Code menu answers); Kiro Crew leaves them off. | `plugin.yaml` |

## Install

- **Kiro Crew:** run `kiro-crew/install.sh --trust-app` from a clone. See the
  [comprehensive documentation](../../examples/ui/apps/cao-shelf/kiro-crew/README.md) or the
  [short task guide](../../docs/kiro-crew.md).
- **Hermes:** symlink the plugin folder and enable it. See the
  [comprehensive documentation](../../examples/ui/apps/cao-shelf/hermes/README.md).

## How-to material

Walkthroughs, the dev harness, the e2e rig and design notes are in
[`examples/ui/apps/cao-shelf/`](../../examples/ui/apps/cao-shelf/README.md).

## Add a host

To add a host app, add a folder here. Import `cao_shelf` from `../shelf-core/`, as
[`hermes/dashboard/plugin_api.py`](hermes/dashboard/plugin_api.py) does. Do not copy the
package into the repository. A host that installs a copy (as `kiro-crew/install.sh` does)
makes it at install time.
