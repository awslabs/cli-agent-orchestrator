# Event Plugins

> **Not the same thing as [Agent Plugins](agent-plugins.md).** CAO has two
> unrelated plugin systems. **Event plugins** — this page — are Python packages
> that run inside the `cao-server` process and react to CAO lifecycle events.
> **Agent plugins** are portable packages of skills and MCP servers conforming
> to the open [Agent Plugins 1.0.0 and 1.1.0](https://agent-plugins.org/specification)
> specification, installed with `cao plugin add`. Different formats, different
> audiences, different code. Throughout CAO's documentation "event plugin" and
> "agent plugin" are always written in full; bare "plugin" appears only inside a
> document whose title already scopes it, as this one does.

CAO supports event plugins that react to server-side events — session and terminal lifecycle changes, and message delivery between agents. Plugins run inside the `cao-server` process and are notified whenever one of those events occurs.

Typical uses today:

- Forwarding inter-agent messages to external chat (Discord, Slack)
- Audit logging
- Observability and metrics export

**Important:** plugins today are **observers only**. They receive events *after* the corresponding action has already happened, and cannot block, modify, or reject CAO operations. See [Future improvements](#future-improvements) for planned additions.

For ready-to-try reference plugins, see [`examples/integrations/plugins/`](../examples/integrations/plugins).

## Quick start: your first plugin event

This walkthrough takes you from a fresh clone to seeing plugin events fire end-to-end. It uses the bundled Discord example plugin, but the steps apply to any plugin.

1. **Install CAO and its prerequisites** — follow the root
   [prerequisites](../README.md#prerequisites) and
   [uv-tool installation](../README.md#install-cao), or use the development
   guide's [source-checkout setup](../DEVELOPMENT.md#getting-started).
2. **Install the Discord plugin** into the same environment:
   ```bash
   uv pip install -e examples/integrations/plugins/cao-discord
   ```
3. **Configure the plugin** — create a `.env` file in the repo root (where you'll run `cao-server`):
   ```dotenv
   CAO_DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/<id>/<token>
   ```
4. **Start the server** — the plugin is discovered automatically on startup:
   ```bash
   cao-server
   ```
   Confirm you see `Loaded CAO plugin: discord` in the server logs.
5. **Install agents and launch a session** — follow
   [First supervisor launch](../README.md#first-supervisor-launch) steps 1 and
   3 to install an agent profile and launch a supervisor terminal.
6. **Trigger a handoff or assign** in the supervisor terminal — watch the Discord channel for forwarded inter-agent messages.

For detailed installation options, configuration, and troubleshooting, continue reading below.

## Installing a plugin

Plugins are standard Python packages distributed with a `cao.plugins` entry point. Installing a plugin means installing that package into the same Python environment `cao-server` runs from, configuring it, and restarting the server. The Discord example plugin at [`examples/integrations/plugins/cao-discord`](../examples/integrations/plugins/cao-discord) is used throughout this section.

### 1. Install the plugin package

Install the plugin into the same environment that provides `cao-server`. For a published plugin:

```bash
uv pip install <plugin-package>
```

For the local Discord example:

```bash
uv pip install -e examples/integrations/plugins/cao-discord
```

Plugins are discovered at server startup via the `cao.plugins` Python entry-point group — there is no separate "register" step.

### 2. Configure the plugin

Each plugin owns its own configuration. Most read environment variables, and many support a `.env` file loaded from the directory you launch `cao-server` from (or a parent directory — `python-dotenv` walks upward from the CWD).

The Discord plugin, for example, requires a webhook URL:

```bash
# .env
CAO_DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/<id>/<token>
```

Check the plugin's own README for its configuration keys.

### 3. Restart `cao-server`

Plugins are loaded once, at server startup. After installing or reconfiguring a plugin, restart `cao-server` for the change to take effect. There is no hot-reload mechanism today.

### 4. Verify it loaded

When `cao-server` starts, each plugin logs a setup line. Confirm the plugin you installed appears there, and watch for any `WARNING` entries — a misconfigured plugin is skipped with a warning rather than crashing the server.

## Troubleshooting

**Plugin installed but nothing happens.**
Most often, the plugin was installed into a different Python environment than `cao-server`. Check `which cao-server` and install the plugin into that same environment.

**Plugin logs a `WARNING` at startup.**
Usually a missing or malformed config value (e.g. an unset env var). CAO skips the plugin and keeps running. Fix the config and restart.

**Events don't seem to fire.**
Confirm which events the plugin subscribes to (see [Events](#events)) and that the action you're taking actually emits one of those events. For example, `post_send_message` fires on message delivery to an agent — not on agent output or status changes.

**Plugin appears inactive after a config change.**
Plugins are loaded at startup only. Restart `cao-server` after any install or configuration change.

## Events

When a plugin is installed, it can react to the following events. All events are dispatched *after* the associated operation has completed successfully.

### `post_send_message`

Fires after a message has been delivered to an agent's inbox. Emitted for all three orchestration modes — `send_message`, `handoff`, and `assign`. Multi-step orchestrations (e.g. `assign`) may emit more than one event across their lifecycle. Inbox messages that are typed together still emit one event each, with their own sender and text.

| Field                | Description                                                           |
|----------------------|-----------------------------------------------------------------------|
| `sender`             | Terminal ID of the sender                                             |
| `receiver`           | Terminal ID of the receiver                                           |
| `message`            | The message text delivered                                            |
| `orchestration_type` | One of `send_message`, `handoff`, `assign`                            |
| `session_id`         | Session the receiver belongs to                                       |
| `timestamp`          | UTC timestamp of the event                                            |

Example use: forward every inter-agent message to a Discord or Slack channel.

### `post_create_session`

Fires after a new session has been created.

| Field          | Description                         |
|----------------|-------------------------------------|
| `session_name` | Human-readable session name         |
| `session_id`   | Unique session identifier           |
| `timestamp`    | UTC timestamp of the event          |

Example use: post a "session started" notification to an external system.

### `post_kill_session`

Fires after a session — and all its terminals — has been shut down.

| Field          | Description                         |
|----------------|-------------------------------------|
| `session_name` | Human-readable session name         |
| `session_id`   | Unique session identifier           |
| `timestamp`    | UTC timestamp of the event          |

Example use: clean up external records tied to the session, or post a completion summary.

### `post_create_terminal`

Fires after a new terminal has been spawned inside a session.

| Field         | Description                                       |
|---------------|---------------------------------------------------|
| `terminal_id` | Unique terminal identifier                        |
| `agent_name`  | Name of the agent profile running in the terminal |
| `provider`    | CLI provider (e.g. `claude_code`, `kiro_cli`)     |
| `session_id`  | Session the terminal belongs to                   |
| `timestamp`   | UTC timestamp of the event                        |

Example use: maintain an external inventory of active agents.

### `post_kill_terminal`

Fires after a terminal has been shut down.

| Field         | Description                                       |
|---------------|---------------------------------------------------|
| `terminal_id` | Unique terminal identifier                        |
| `agent_name`  | Name of the agent profile that was running        |
| `session_id`  | Session the terminal belonged to                  |
| `timestamp`   | UTC timestamp of the event                        |

Example use: remove the terminal from an external inventory or dashboard.

## MCP tool surfaces

Besides event hooks, a plugin can add MCP tools. Override `CaoPlugin.on_mcp_server(mcp)`; it is
called once at MCP-server startup with the FastMCP instance, and anything registered on it with
`@mcp.tool()` (or resources) becomes part of that server's surface. The hook runs for **both** CAO
MCP servers: `cao-mcp-server`, which agents use inside a session, and `cao-ops-mcp-server`, which
an external coordinator uses to manage the fleet, so a plugin's tools reach whichever side needs
them. Registration is best-effort and isolated per plugin: an exception in one plugin's hook is
logged and never prevents the server, or other plugins, from starting. The built-in `mcp_apps`
plugin uses this hook for the MCP Apps surface. For a small example that you can install, see
[`cao-account-quotas`](../examples/integrations/plugins/cao-account-quotas/README.md).

## Authoring a plugin

This document focuses on installing and using plugins. For a full plugin-authoring guide — scaffolding a plugin package, subclassing `CaoPlugin`, wiring up `@hook` methods, and testing — see the [`cao-event-plugin` skill](../skills/cao-event-plugin/SKILL.md).

## Future improvements

The items below are **not available today** — they describe the direction the plugin system is expected to grow in.

- **`pre_*` events** — observe operations *before* they happen (e.g. `pre_send_message`, `pre_create_terminal`), giving plugins visibility into intent, not just outcome.
- **Event denial / veto** — let a plugin reject an in-flight operation via `pre_*` return values.
- **Event transformation** — let a plugin rewrite event payloads mid-flight (e.g. redact message content before it's delivered).
- **Event-plugin management CLI** — a command group to list, inspect, enable, disable, and reload installed event plugins without touching `pip` or restarting the server manually. **The verb is decided.** This item originally promised `cao plugin …`, but that noun now names [agent plugins](agent-plugins.md), whose users arrive from other clients already calling the concept "plugin". Decision **M1** is recorded as Option A (signed off by the issue author, 2026-09-18, in [the #573 design](issues/573-agent-plugins/design.md)), which gives `cao plugin` to agent plugins, so this surface becomes `cao event-plugin …` if and when it is built. The retracted promise is called out here rather than quietly rewritten.
- **Hot reload** — pick up plugin install, upgrade, or config changes without restarting `cao-server`.
- **Improved discovery and installation UX** — a curated event-plugin index, an install wrapper, or a dedicated directory that doesn't require sharing the server's Python environment. Under **M1** that command would also live under `cao event-plugin …`.
- **First-class per-plugin configuration** — a CAO-delivered configuration channel so plugins no longer have to roll their own env-var / `.env` loading.
- **Richer event catalog** — additional events such as provider status changes, flow step transitions, and inbox reads.
