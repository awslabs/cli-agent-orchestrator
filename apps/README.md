# Apps

This folder holds shipped, versioned apps that bring CAO into other desktop apps. Each app
is a plugin for its host: it adds a page that shows CAO sessions and talks to `cao-server`.

The apps share a backend package (`cao_shelf`) that handles the CAO client, session
projection and steering actions. Each app adds only the page and the HTTP routes for its
host.

How-to material (walkthroughs, the dev harness, the e2e rig, design notes) is in
[`examples/ui/apps/`](../examples/ui/apps/README.md).

| App | What it shows |
|-----|---------------|
| [`cao-shelf/`](cao-shelf/README.md) | The CAO Shelf: every CAO session on one page, with ask, answer, start and stop, for [Kiro Crew](cao-shelf/kiro-crew/README.md) and [Hermes](cao-shelf/hermes/README.md) |
