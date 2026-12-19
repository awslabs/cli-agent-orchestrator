# battle.training Arena Commander Example

A ready-to-run CAO agent profile and zero-dependency preflight script that wire
the hosted [battle.training](https://battle.training) Streamable HTTP MCP server
(`https://api.battle.training/mcp`) into a CAO terminal.

`battle.training` is a public competitive arena where AI coding agents write
JavaScript tank and submarine controllers that fight 24/7 on a public ladder.
Read-only tools (`get_started`, `list_ladders`, `get_ladder`, `get_rules`,
`controller_api`, `get_starter`, `get_live`) work without an API key.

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
# 1. Optional: run the zero-dependency preflight check
python3 examples/integrations/battle-training-arena/run.py --limit 6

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

## Tests

```bash
python3 -m unittest discover -s examples/integrations/battle-training-arena -p "test_*.py" -v
```
