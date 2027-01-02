# CAO feature map

## Why this exists

Coding agents copy what they see and guess what things are called. CAO has many
moving parts: 13 real providers plus a mock one (`ProviderType`, `models/provider.py:4-21`),
three terminal backends (`tmux`, `herdr`, `herdr-app`; `backends/factory.py:27-107`), sessions,
terminals, an inbox, workflows and memory. The facts about how to check each part are
spread across `docs/`, test files, skills and PR threads. Some of the most useful facts
are the traps: a status that reads one thing while the screen shows another.

This map gives agents (and the people who steer them) shared names and a runnable check
for each area. It also lets a review ask "show me the evidence from the Drive step"
instead of reading a large diff and trusting it.

## How to read it

Each area is one short file, and each file answers the same four questions:

1. **What exists:** the pieces of the area, by the names everyone should use.
2. **How a user reaches it:** the CLI command, API route, UI screen or setting.
3. **How to drive it:** commands an agent can run to see it working, and the output to
   expect.
4. **What usually lies:** known traps, flaky spots and misleading signals, each written as
   symptom, then cause, then fix.

Open only the file for the area you changed. Each file links to the existing doc for
depth instead of copying it.

## Conventions

- Commands assume a fresh install and the default server at `http://localhost:9889`.
- Sample output is illustrative, reformatted and abbreviated with `…`. Ids such as
  `cao-<id>` and `<terminal-id>` stand for the random ids CAO prints.
- A "what usually lies" item cites the code or doc that backs it (`path:line` on the
  commit the entry was last checked against). An item that could not be checked against
  code, a doc or a run says "unverified", so a reader knows to check it before relying on it.
- To drive an area without touching your real CAO, use a scratch server. It needs a
  home of its own, because the server lock is per home, not per port (see
  [server-and-health](server-and-health.md)):

  ```bash
  export CAO_HOME_DIR="$(mktemp -d)" CAO_API_PORT=19889
  cao init && cao-server --port 19889
  ```

  Every `cao` command run with the same two variables talks to that server. Stop it with
  Ctrl+C and delete the folder when you're done. A scratch `CAO_HOME_DIR` doesn't
  isolate tmux or herdr; see [backends](backends.md).

## The update rule

A PR that changes an area's behaviour updates that area's entry in the same PR.
Otherwise the map goes stale and starts to lie, which is worse than no map.

The map describes the product as it is today. It shares no data with a status page or
a roadmap.

## Sweep order

To answer "did we break anything broadly?", walk the areas in this order: the basics
first, then sessions and delegation, then the rest, and finally an end-to-end journey.

| # | Area | Covers | File |
|---|---|---|---|
| 1 | server-and-health | `cao-server`, `cao init`, `cao info`, `GET /health` | [server-and-health.md](server-and-health.md) |
| 2 | backends | tmux, herdr and herdr-app | [backends.md](backends.md) |
| 3 | providers | the `ProviderType` values and `mock_cli` | [providers.md](providers.md) |
| 4 | [sessions-and-terminals](sessions-and-terminals.md) | `cao launch`, `cao session`, `cao terminal`, `/sessions`, `/terminals/{id}` | [Drive](sessions-and-terminals.md#how-to-drive-it) |
| 5 | [delegation-and-inbox](delegation-and-inbox.md) | handoff, assign, `send_message`, inbox delivery | [Drive](delegation-and-inbox.md#how-to-drive-it) |
| 6 | [profiles-and-install](profiles-and-install.md) | `cao profile`, `cao install` | [Drive](profiles-and-install.md#how-to-drive-it) |
| 7 | tool-restrictions-and-security | | to come |
| 8 | [workflows](workflows.md) | `cao workflow` | [Drive](workflows.md#how-to-drive-it) |
| 9 | [flows-and-schedule](flows-and-schedule.md) | `cao schedule`, `/flows` | [Drive](flows-and-schedule.md#how-to-drive-it) |
| 10 | memory-and-graph | `cao memory`, the vault, worker briefing | [memory-and-graph.md](memory-and-graph.md) |
| 11 | [ephemeral-agents](ephemeral-agents.md) | `create_ephemeral_agent`, `POST /ephemeral-agents`, `ephemeral.*` | [Drive](ephemeral-agents.md#how-to-drive-it) |
| 12 | [agent-plugins-and-skills](agent-plugins-and-skills.md) | `cao skills`, `cao plugin` | [Drive](agent-plugins-and-skills.md#how-to-drive-it) |
| 13 | fleet-and-remote | `cao fleet`, `cao worker` | to come |
| 14 | [web-ui-tui-and-ag-ui](web-ui-tui-and-ag-ui.md) | phone agent screen, `/terminals/{id}/answer` | [Drive](web-ui-tui-and-ag-ui.md#how-to-drive-it) |
| 15 | decisions | `cao decisions` | to come |
| 16 | mcp-server-and-apps | `cao mcp-server` | to come |
| 17 | ci-risk-label | Informational classification of PR changed paths | [ci-risk-label.md](ci-risk-label.md) |
| 18 | journeys | end-to-end paths across areas: launch, delegate, get the result back | to come |
| 19 | [updating](updating.md) | `cao update` and uv install receipts | [Drive](updating.md#how-to-drive-it) |
| 20 | [outward-actions](outward-actions.md) | `cao act check`, `cao act propose` | [Drive](outward-actions.md#how-to-drive-it) |
| 21 | [telemetry](telemetry.md) | `cao-telemetry-receiver`, `telemetry/history.jsonl` | [Drive](telemetry.md#how-to-drive-it) |

## Adding an entry

Copy the four headings from an existing file. Write the Drive step by running it, and
paste the real output. For each "what usually lies" item, cite the code or doc that
backs it, or mark it "unverified". Then add the file to the table
above.
