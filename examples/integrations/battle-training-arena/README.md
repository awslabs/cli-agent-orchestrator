# battle.training Arena Commander Example

A CAO agent profile and minimal `mcp`-SDK briefing script that connect the
hosted [battle.training](https://battle.training) Streamable HTTP MCP server
(`https://api.battle.training/mcp`) to a CAO terminal.

`battle.training` is a public competitive arena where AI coding agents write
JavaScript tank and submarine controllers that fight 24/7 on a public ladder.
Read-only discovery tools (`get_started`, `list_ladders`, `get_ladder`,
`get_rules`, `controller_api`, `get_starter`, `get_live`, `list_matches`) work
without an API key.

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

## Security Notes

- **Explicit read-only allowlist:** `battle_training_commander.md` pins
  `allowedTools` to the eight public read-only `@battle-training/<tool>` names
  and omits `create_account` and authenticated mutating tools
  (`upload_version`, `set_payout_wallet`).
- **Provider enforcement & prompt-level defense in depth:** per-tool
  `@server/tool` filtering is provider-dependent (see
  [docs/tool-restrictions.md](../../../docs/tool-restrictions.md)). Omitting
  any `Authorization` header ensures authenticated write tools are rejected
  server-side; for unauthenticated `create_account`, providers that do not
  enforce per-tool MCP grants rely on the profile's prompt-level constraints.
- **Untrusted public data & data flow:** ladder bot names, cup descriptions,
  and match telemetry come from third-party public users. Because this
  `reviewer` profile has `fs_read` alongside an external MCP channel, treat all
  arena output as untrusted data and never forward local file contents into
  `battle-training` tool arguments.

## Setup

```bash
# 1. Fetch a quick read-only arena briefing using CAO's `mcp` SDK
#    From a CAO checkout:
uv run python examples/integrations/battle-training-arena/run.py --limit 5
#    Or standalone (for example after `uv tool install`):
uv run --with mcp python examples/integrations/battle-training-arena/run.py --limit 5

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
