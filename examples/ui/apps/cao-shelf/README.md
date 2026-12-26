# CAO Shelf examples

The CAO Shelf shows every CAO session on one page inside a desktop app, with controls to
ask, answer, start, stop and remote control. The app code is in
[`apps/cao-shelf/`](../../../../apps/cao-shelf/README.md). This folder holds the material
for trying, testing and understanding each host.

Both host apps import the shared backend package `cao_shelf` from
[`apps/cao-shelf/shelf-core/`](../../../../apps/cao-shelf/shelf-core/README.md). Only the host
is different:

| Part | Kiro Crew | Hermes |
|------|-----------|--------|
| Routes | `backend/server.py` with signed proxy | `dashboard/plugin_api.py`, mounted at `/api/plugins/cao-shelf/` |
| Page | `ui/` React bundle | `ui/` React bundle, written to `desktop/plugin.js` |
| Remote control | Yes (chat on `cao-remote-control` agent) | Not in this version |

## What you can try

### Kiro Crew

The Kiro Crew App adds a sidebar page with session cards, tier toggles, and remote control
from a chat. You need Kiro Crew 0.12.2, `cao-server` and `cao-ops-mcp-server` on `PATH`.

| What | Command (from `kiro-crew/`) | What you see |
|---|---|---|
| The page without Kiro Crew | `make dev` | Fake CAO, real backend, SDK stub at `http://127.0.0.1:8765/` |
| An isolated Kiro Crew | `make harness-up` | Kiro Crew on port 5499, scratch CAO on 9990, the App installed |
| Playwright journeys | `make e2e` | 49 journeys against the harness |
| The rig's own tests | `make check-rig` | Fake CAO, mock model, dev server and shellcheck |

Build the dependencies first: `make -C ../../../../../apps/cao-shelf/kiro-crew ui-deps build-ui`
(run from `kiro-crew/`).

Full documentation (install, configure, architecture, security, tour, remote control,
troubleshooting): [`kiro-crew/README.md`](kiro-crew/README.md).

### Hermes

The Hermes plugin adds a sidebar page with session cards, tier toggles, history, settings,
ask, answer, start and stop. No remote control in this version. You need Hermes, `cao-server` and this
repository checkout.

Full documentation (install, configure, tour, troubleshooting, remove):
[`hermes/README.md`](hermes/README.md).

| Example | Shows |
|---------|-------|
| [`kiro-crew/`](kiro-crew/README.md) | The page without Kiro Crew, an isolated Kiro Crew with scratch CAO, the Playwright journeys, and the design notes |
| [`hermes/`](hermes/README.md) | Install, configure, use, troubleshoot and remove the Hermes plugin |
