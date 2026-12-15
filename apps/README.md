# Apps

Shipped, versioned apps that bring CAO into another desktop app. Each one is a plugin of its host app: it adds a page there that shows CAO and talks to `cao-server`.

CI runs their tests (the **CAO Shelf apps** job; the shared package, the Hermes routes and the Kiro Crew page have coverage floors), and each app carries its own version number. How-to material for them (walkthroughs, the dev harness, the e2e rig, design notes) is in [`examples/ui/apps/`](../examples/ui/apps/README.md).

They are not [MCP Apps](../examples/ui/mcp-apps/README.md). MCP Apps are widgets that any MCP client can render; the apps here are written for one host app each.

| App | Shows |
|-----|-------|
| [`cao-shelf/`](cao-shelf/README.md) | The CAO Shelf: every CAO session on one page, with ask, answer, start and stop, for [Kiro Crew](cao-shelf/kiro-crew/README.md) and [Hermes](cao-shelf/hermes/README.md) |
