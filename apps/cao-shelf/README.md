# CAO Shelf

The CAO Shelf shows every CAO session on one page. You can ask a conductor, answer a waiting terminal, start a session and stop a session from it.

The shelf rules live in one Python package, `cao_shelf`, in [`shelf-core/`](shelf-core/README.md). Each other folder here is the same shelf in a different host app. Only the host is different: the page and the HTTP routes that the host serves.

How to try and test the hosts (the dev server, an isolated Kiro Crew, the e2e journeys, the design notes) is in [`examples/ui/apps/cao-shelf/`](../../examples/ui/apps/cao-shelf/README.md).

| Folder | What it is | Version |
|--------|------------|---------|
| [`shelf-core/`](shelf-core/README.md) | The shared `cao_shelf` package, its contract, schemas, fixtures and tests | `cao_shelf.__version__` |
| [`kiro-crew/`](kiro-crew/README.md) | The Kiro Crew App: ask, answer, start, stop, and the remote-control chat | `app.json` and `package.json` (the same as the package) |
| [`hermes/`](hermes/README.md) | The Hermes desktop plugin: ask, answer, start and stop. No remote-control chat. | `plugin.yaml` |

To add a host app, add a folder here. Import `cao_shelf` from `../shelf-core/`, as [`hermes/dashboard/plugin_api.py`](hermes/dashboard/plugin_api.py) does. Do not copy the package into the repository; a host that installs a copy (as Kiro Crew's `install.sh` does) makes it at install time.
