# CAO Shelf

The CAO Shelf shows every CAO session on one page. You can ask a conductor, answer a waiting terminal, start a session and stop a session from it.

The shelf rules live in one Python package, `cao_shelf`. Each folder here is the same shelf in a different host app. Only the host is different: the page and the HTTP routes that the host serves.

| Host app | Example | Status |
|----------|---------|--------|
| Hermes desktop | [`hermes/`](hermes/README.md) | Ask, answer, start and stop. No remote-control chat. |
| Kiro Crew | [`../../../showcases/kiro-crew-cao-shelf/`](../../../showcases/kiro-crew-cao-shelf/README.md) | The first host, with the remote-control chat. `cao_shelf` lives in its `backend/` folder. |

To add a host app, add a folder here. Import `cao_shelf` from the Kiro Crew example's `backend/` folder, as [`hermes/dashboard/plugin_api.py`](hermes/dashboard/plugin_api.py) does. Do not copy the package.
