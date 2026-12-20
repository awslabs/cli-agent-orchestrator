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
  `grok_cli` also supports remote `type: http` MCP servers and enforces
  `allowedTools` natively, but its deny-by-default filter drops the ungranted
  `cao-mcp-server`, so `send_message` is unavailable when running as an
  assigned worker; soft/prompt-only providers such as `mcode`, `codex`, or
  `kimi_cli` do not natively enforce tool restrictions and can still read local
  files — see [docs/tool-restrictions.md](../../../docs/tool-restrictions.md))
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
through cleanly. `allowedTools` grants `["@battle-training"]` only — no native
file, shell, or web tools and no `@cao-mcp-server` grant — while
`cao-mcp-server` stays in `mcpServers`. On `claude_code`, CAO blocks native
file-reading tools (`Read`, `Glob`, `Grep`), and the allowlist gate prevents
this agent from calling `memory_store`, `memory_forget`, `store_lesson`,
`handoff`, or `assign`. A separate supervisor with `@cao-mcp-server` can still
hand off work to this agent, and this agent can still report back via
callback-exempt `send_message`.

## Security Notes

- **No local file reads & no `@cao-mcp-server` grant:** `allowedTools` is
  strictly `["@battle-training"]` (verified by
  `test/examples/test_battle_training_grant.py`). On `claude_code` and
  `grok_cli`, native `Read`/`Glob`/`Grep` tools are disallowed so untrusted
  arena text (bot names, descriptions, match logs) cannot read local files and
  exfiltrate them to a third-party server, nor poison global CAO memory or
  spawn workers. Note that on `grok_cli`, dropping the ungranted
  `cao-mcp-server` also disables `send_message`; on soft/prompt-only providers,
  tool restrictions are not enforced natively (see
  [docs/tool-restrictions.md](../../../docs/tool-restrictions.md)).
- **MCP tool scope on `claude_code`:** On `claude_code`, CAO passes the full
  `battle-training` MCP server entry and does not block individual MCP tools
  (see [docs/tool-restrictions.md](../../../docs/tool-restrictions.md), Known
  Limitations). That means all `battle-training` tools — including
  unauthenticated `create_account` — are exposed to the model, and only the
  profile's prompt instructions stop the agent from calling `create_account`.
  Authenticated mutating tools (`upload_version`, `set_payout_wallet`) remain
  rejected server-side because this profile configures no `Authorization` header.
- **Terminal output sanitization:** `run.py` escapes non-printable/control
  characters from third-party bot and ladder names before printing in text mode
  so public arena text cannot inject terminal escape sequences.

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
