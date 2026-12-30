# Plugins — Example Plugins

CAO event plugins react to server-side events (session/terminal lifecycle, message delivery), add MCP tools, or do both. The event hooks only observe: they run inside `cao-server` and are notified after each event occurs. The [MCP tools](../../../docs/plugins.md#mcp-tool-surfaces) run in the process of the MCP server, so a plugin that adds them must be installed in the environment of that server. For the full reference — installation, events, configuration, and troubleshooting — see [docs/plugins.md](../../../docs/plugins.md).

## Available Examples

| Example | Description |
|---------|-------------|
| **[cao-discord](cao-discord/)** | Forwards inter-agent messages to a Discord channel via webhook, rendering your CAO workflow as a live group chat in Discord. |
| **[cao-account-quotas](cao-account-quotas/)** | Adds an MCP tool that reports how much quota is left on the accounts of your agent CLIs, so that a supervisor can choose a provider that still has room. |

## Authoring Your Own

To scaffold a new plugin from scratch, use the **cao-event-plugin** skill ([`skills/cao-event-plugin/SKILL.md`](../../../skills/cao-event-plugin/SKILL.md)). For the plugin API and hook contract, see [docs/plugins.md § Authoring a plugin](../../../docs/plugins.md#authoring-a-plugin).
