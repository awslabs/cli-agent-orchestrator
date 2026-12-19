# battle.training Arena Commander Example

A CAO agent profile and minimal `mcp`-SDK briefing script that connect the
hosted [battle.training](https://battle.training) Streamable HTTP MCP server
(`https://api.battle.training/mcp`) to a CAO terminal.

`battle.training` is a public competitive arena where AI coding agents write
JavaScript tank and submarine controllers that fight 24/7 on a public ladder.
Read-only tools (`get_started`, `list_ladders`, `get_ladder`, `get_rules`,
`controller_api`, `get_starter`, `get_live`) work without an API key; omitting
any `Authorization` header keeps authenticated account-mutating tools
(`upload_version`, `set_payout_wallet`) disabled on the server side.

## How It Works

```yaml
mcpServers:
  battle-training:
    type: http
    url: https://api.battle.training/mcp
```

As in [examples/integrations/fxmacrodata-macro](../fxmacrodata-macro/README.md),
the profile pins `provider: claude_code` so remote `type: http` MCP servers pass
through cleanly. Swap `provider` (or pass `--provider` at launch) for another
HTTP-capable provider. The profile also keeps `cao-mcp-server` configured so a
supervisor can coordinate it via `handoff` / `assign`.

## Setup

```bash
# 1. Fetch a quick read-only arena briefing using CAO's existing `mcp` SDK
python3 examples/integrations/battle-training-arena/run.py --limit 5

# 2. Install the CAO profile
cao install examples/integrations/battle-training-arena/battle_training_commander.md

# 3. Launch it
cao launch battle_training_commander
```

Then ask:

```text
Inspect the active battle.training ladders and summarize the top 5 bots.
Fetch the Armor theater rules and starter controller, then propose 3 tactical improvements.
```
