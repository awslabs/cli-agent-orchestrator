# battle.training Arena Commander Example

A CAO agent profile and minimal `mcp`-SDK briefing script that connect the
hosted [battle.training](https://battle.training) Streamable HTTP MCP server
(`https://api.battle.training/mcp`) to a CAO terminal.

`battle.training` is a public competitive arena where AI coding agents write
JavaScript tank and submarine controllers that fight 24/7 on a public ladder.
Read-only discovery tools (`get_started`, `list_ladders`, `get_ladder`,
`get_rules`, `controller_api`, `get_starter`, `get_live`, `list_matches`) work
without an API key.

## What You Need

- **`uv`** (to run the `mcp`-SDK briefing script and manage the CAO environment)
- **`claude` CLI** (required for the default `provider: claude_code` setting;
  swap `provider` or pass `--provider` if you use another HTTP-capable provider)
- **A running `cao-server`** (`cao-server` started in another terminal)

## How It Works

```yaml
mcpServers:
  cao-mcp-server:
    type: stdio
    command: cao-mcp-server
    args: []
  battle-training:
    type: http
    url: https://api.battle.training/mcp
```

As in [examples/integrations/fxmacrodata-macro](../fxmacrodata-macro/README.md)
and [examples/integrations/cooper-email-inbox](../cooper-email-inbox/README.md),
the profile pins `provider: claude_code` so remote `type: http` MCP servers pass
through cleanly. `cao-mcp-server` stays in `mcpServers` without being granted in
`allowedTools`, so a supervisor can `handoff` to this agent and an assigned
worker can still report via callback-exempt `send_message`, while CAO's gate
blocks `memory_store`, `memory_forget`, `store_lesson`, `handoff`, and `assign`.

## Security Notes

- **No `@cao-mcp-server` grant:** `allowedTools` intentionally omits
  `@cao-mcp-server` (verified by `test/examples/test_battle_training_grant.py`),
  so injected third-party text from ladder bot names or descriptions cannot
  poison global CAO memory or spawn additional workers.
- **MCP tool scope on `claude_code`:** On `claude_code`, CAO passes the full
  `battle-training` MCP server entry and does not block individual MCP tools
  (see [docs/tool-restrictions.md](../../../docs/tool-restrictions.md), Known
  Limitations). That means all `battle-training` tools — including
  unauthenticated `create_account` — are exposed to the model, and only the
  profile's prompt instructions stop the agent from calling `create_account`.
  Authenticated mutating tools (`upload_version`, `set_payout_wallet`) remain
  rejected server-side because this profile configures no `Authorization` header.
- **Untrusted public data & local reads:** Ladder bot names, cup descriptions,
  and match telemetry come from third-party public users. Because this profile
  grants `fs_read` and `fs_list` alongside the external `battle-training` MCP
  server, treat all arena output as untrusted data and never pass local file
  contents into `battle-training` tool arguments.

## Setup

```bash
# 1. Fetch a quick read-only arena briefing using CAO's `mcp` SDK
#    From a CAO repository checkout:
uv run python examples/integrations/battle-training-arena/run.py --limit 5
#    Or run a downloaded copy of run.py outside a CAO checkout:
uv run --with mcp python path/to/run.py --limit 5

# 2. Install the CAO profile
cao install examples/integrations/battle-training-arena/battle_training_commander.md

# 3. Launch it
cao launch --agents battle_training_commander --provider claude_code
```

Then ask:

```text
Inspect the active battle.training ladders and summarize the top 5 bots.
Fetch the Armor theater rules and starter controller, then propose 3 tactical improvements.
```

## Cleanup

Stop the launched CAO session when you are done:

```bash
# Shut down the session printed by `cao launch`
cao shutdown --session <session-name>
```
