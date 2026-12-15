---
feature: add-ons
title: Set up server add-ons that survive CAO updates
applies_to: cao update, agent plugin add and list, and agent send-message
user_steps: [4, 7, 8, 9]
consent_before: [3, 4, 5, 6, 7, 8, 9, 10]
touches: [server Python, uv tool receipt, server launch environment, agent plugin store, provider marketplace, webhook destination]
undo: false
---

# Set up server add-ons that survive CAO updates

Ask your agent to “set up CAO add-ons and check that they survive an update.”

**Why a runbook.** Most failures are quiet.

- An event plugin installed outside the server's Python never appears in its
  startup log.
- A plugin added with `uv pip install` can load today and disappear during an
  upgrade. An already-running server keeps its old plugin loaded.
- The Discord example looks for `.env` from the server's launch directory upward.
  A variable set only in your interactive shell may be missing at server startup.
- The agent-plugin API returns HTTP 404 with its release gate off. A projected
  skill can be present even when the provider cannot load the plugin's MCP servers.

See [Event plugins](../plugins.md), [Agent plugins](../agent-plugins.md), and
[Updating CAO](../updating.md) for the full references.

## Before you start

- Use macOS or Linux, a running CAO server managed by `uv tool`, and a local CAO
  checkout. Keep the event-plugin source at a stable absolute path.
- Choose the CAO instance, its launch directory and log, and the plugin sources
  with the user. For other installation methods, use the server's package manager.
- For a live message test, use two CAO terminals the user chose. For an offline
  rehearsal, use `mock_cli` and a private loopback HTTP receiver.

### Rules for the agent

1. **Stop at the first failed check.** Match the actual error and report the step.
2. Get the user's explicit OK before installing or reinstalling packages, changing
   launch configuration, restarting, installing or removing an agent plugin,
   sending a message to the webhook, updating CAO, or changing a provider's
   marketplace configuration. Those are steps 3–10.
3. **User steps** are 4, 7, 8 and 9. Hand over the commands and wait for the user.
   The webhook URL, sign-in and marketplace confirmation are theirs.
4. Report environment variable names only. Keep credentials out of command output
   and reports. Use approved source paths and retain the original install recipe.
5. Ask one question at a time. Reuse approval already given for the same action.

**Check before use** marks the live Discord and marketplace steps. Check the
provider's current instructions for login and consent prompts.

## The steps at a glance

1. Record the current installation.
2. Find the server's Python and probe the build.
3. Record an event plugin and an optional extra in uv's receipt.
4. Configure the webhook.
5. Restart and check discovery.
6. Enable and install the local agent plugin.
7. Smoke test a message.
8. Update, restart and check again.
9. Optionally install from a provider marketplace.
10. Undo if needed.

## 1. Record the current installation

Record how the service starts, its launch directory and its startup log. With
the user, retain the exact original install command, including its extras and
every `--with` requirement. Have the user retain their private launcher
configuration for Undo. This guide changes the launcher and uv receipt.

```bash
cao --version
```

**What you should see** is `cao, version <version>`. Keep that version, the
original recipe and the confirmed launch directory.

## 2. Find the server's Python and probe the build

Use [Find the server's Python](snippets.md#find-the-servers-python). Keep
`CAO_PY`. Use [Check an add-on is in uv's receipt](snippets.md#check-an-add-on-is-in-uvs-receipt)
to identify the CAO source and existing requirements. Follow its stop conditions
for redacted sources or index options. If either example plugin is already in
use, review the existing configuration with the user before installing it again.

```bash
cao update --help
cao plugin --help
cao agent send-message --help
```

**What you should see** is exit 0 for all three probes. Plugin help includes
`add`, `list` and `remove`. Send-message help includes `--to`. The interpreter
check gives the same resolved CLI path twice and the receipt check prints
`uv tool venv: the receipt applies`.

## 3. Record the event plugin and optional extra

Use the [Discord event-plugin example](../../examples/integrations/plugins/cao-discord/README.md).
Set `CAO_SOURCE` to the original CAO requirement and `DISCORD_PLUGIN` to the
absolute path to `examples/integrations/plugins/cao-discord`. For Git, keep the
same URL and ref.

With the user's OK, run this from the uv tool installation found in step 2.
Append each existing `--with` or `--with-editable` argument from the original
recipe. Keep the existing extras in `CAO_SOURCE`.

```bash
uv tool install --reinstall "$CAO_SOURCE" --with "$DISCORD_PLUGIN"
```

To add the `agui` extra, include it in the CAO requirement. For a registry
install, put `[agui]` before any version constraint. For a Git install, use
`cli-agent-orchestrator[agui] @ git+<approved-repository-url>@<same-ref>`.
Keep any other extras in the bracketed list.

Repeat the shared [receipt check](snippets.md#check-an-add-on-is-in-uvs-receipt)
for `cao-discord` and, if selected, `agui`. Check the entry point in the same Python:

```bash
"$CAO_PY" -c 'from importlib.metadata import entry_points; assert any(p.name == "discord" for p in entry_points(group="cao.plugins")); print("discord entry point present")'
```

**What you should see** is `recorded` for each selected add-on and `discord entry point present`.
`NOT recorded` means the receipt cannot restore that add-on. The Discord
package has its own requirement. The extra appears on the CAO requirement.

## 4. Configure the Discord destination

> **User step.** In Discord, open the chosen channel's **Edit Channel → Integrations
> → Webhooks**, create a webhook and keep the URL private. Set
> `CAO_DISCORD_WEBHOOK_URL` in the normal server launcher. For a foreground
> server, run these commands in the shell that will start it.
>
> ```bash
> read -r -s -p 'Discord webhook URL: ' CAO_DISCORD_WEBHOOK_URL
> printf '\n'
> export CAO_DISCORD_WEBHOOK_URL
> ```
>
> Or edit the launch directory's `.env` privately with
> `${EDITOR:-vi} '<absolute server launch directory>/.env'`. Set
> `CAO_DISCORD_WEBHOOK_URL` and optionally `CAO_DISCORD_TIMEOUT_SECONDS`.
> Preserve prior entries for Undo. The plugin uses the first `.env` found
> from the server's working directory upward. Values already in the server
> process's environment take precedence.

**What you should see** is the user's confirmation. In the foreground shell,
`test -n "$CAO_DISCORD_WEBHOOK_URL"` exits 0 and prints nothing. Step 5 verifies
the running server saw it.

## 5. Restart and check the event plugin

Follow [Restart the server and wait for health](snippets.md#restart-the-server-and-wait-for-health).
Check the new process's startup log. Set `STARTUP_LOG` to its file path or
inspect the same lines in the service journal or terminal.

```bash
grep -Fq 'Loaded CAO plugin: discord' "$STARTUP_LOG" && printf '%s\n' 'Loaded CAO plugin: discord'
```

**What you should see** is `server answers`, a new process using the same
installation, and `Loaded CAO plugin: discord`. Review startup `WARNING`s
locally. Stop on `Failed to load plugin 'discord'`. If the variable is missing,
the traceback ends with
`RuntimeError: CAO_DISCORD_WEBHOOK_URL is not set. Set it in the environment or in a .env file before starting cao-server.`
An invalid entry-point class produces
`Plugin entry point 'discord' is not a CaoPlugin subclass, skipping`.
If the registry finds no usable plugins it logs
`No CAO plugins registered (cao.plugins entry point group is empty)`. Look for
the Discord line specifically because other plugins can load.

## 6. Enable and install the local agent plugin

Review the source used in the [agent-plugin dog-food example](../../examples/integrations/agent-plugins/agent-plugins-dogfood/README.md).
On a server with auth, use the operator's authenticated API client for
`GET /plugins`. With auth off on loopback, set `CAO_ORIGIN` to the confirmed
server origin. Run this check before and after enabling the gate.

```bash
curl -sS -o /dev/null -w '%{http_code}\n' "$CAO_ORIGIN/plugins"
```

With the user's OK, set `CAO_AGENT_PLUGINS_ENABLED` to a truthy value in the
server's launcher and the CLI shell. Restart using step 5 and repeat the API
check. The CLI shell and server each read their own environment. With the CLI
gate off, `cao plugin list` reports
`Error: The agent plugin surface is not released yet (pending graduation, #1244; the verb is decision M1, recorded by the issue author in #573). Set CAO_AGENT_PLUGINS_ENABLED=1 to enable it.`

Before installation, show the user the warning the CLI prints.

> Warning: Installing an agent plugin runs untrusted code and content from that source: its skills become instructions injected into your agents' prompts. CAO implements no trust model, signing, or provenance verification for agent plugins — the Agent Plugins specification defers all three.

From the checkout root, run:

```bash
cao plugin validate ./agent-plugin/cao --json
cao plugin add ./agent-plugin/cao
cao plugin list --json
```

**What you should see** is HTTP 404 with `{"detail":"agent plugin surface disabled"}`
before the server gate opens and HTTP 200 afterward. The validation report has
`"loadable": true`. On a fresh install without skill collisions, the add command
prints `Agent plugin 'cao' installed (4 skill(s) projected)` and the list names
`cao-session-management` among its projected skills. Check that the server can
read the skill. With auth off, use:

```bash
curl -fsS "$CAO_ORIGIN/skills/cao-session-management" |
  python3 -c 'import json, sys; assert "name: cao-session-management" in json.load(sys.stdin)["content"]; print("cao-session-management available")'
```

Expect `cao-session-management available`. Launch a fresh terminal with a
profile that includes the skill and ask it to load `cao-session-management`.
Expect the named skill. For `mock_cli`, check the projection in the skill store
and find the terminal ID and the skill in `affected_sessions` in `GET /plugins`.
The mock provider echoes input. CAO resolves the skill through its store.

Hermes and `mock_cli` have no plugin MCP delivery path. Codex can carry stdio
servers with names matching `^[A-Za-z0-9_-]+$`. MiniMax Code skips names outside
`^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$`. A name skip reports
`mcp.server_name_unsupported` with
`Server <name repr> has a name the target provider cannot express (must match <pattern>); entry skipped`.
A provider with no MCP path reports `mcp.provider_unsupported` per server.
See the [provider transport table](../agent-plugins.md#mcp-servers).
Provider capability and tool permission both apply to the plugin's MCP tools.

## 7. Smoke test an inter-agent message

> **User step.** Send only synthetic text. In the selected sender CAO
> terminal, run this with the exact ID of its idle receiver terminal.
> Then open the configured Discord channel.
>
> ```bash
> cao agent send-message 'CAO add-ons smoke message' --to '<receiver terminal ID>' --json
> ```

**What you should see** is `"success": true` with `"delivery": "delivered"`,
and the same `CAO add-ons smoke message` in the channel with the sender's
window name or terminal ID as username. If queued, wait for delivery before
checking the destination. Plain pane input does not trigger this hook. Look for
`Discord webhook POST failed:` or `Discord webhook POST raised:` if CAO
delivers the message but the webhook fails. The details after these prefixes
can be sensitive.

For an offline rehearsal, have a private loopback receiver return HTTP 204 for
the POST. Confirm the JSON contains the same `content` and a `username`. This
checks that the plugin loads, formats and posts the event. Verify Discord's
acceptance in the live check.

## 8. Update, restart and check again

> **User step.** The update may fetch packages or Git changes. Recheck that the
> CLI is the server's own installation and retain the receipt checks from step 3.
> Run the first command, compare its path with step 2, then run the second.
>
> ```bash
> command -v cao
> cao update
> ```

For Git, uv reuses the receipt and refreshes a moving ref. For unconstrained
PyPI, uv upgrades the tool. For constrained PyPI, CAO constructs a new install
command carrying extras and recorded requirements, or stops before uv runs.
The refusal begins
`` Error: `cao update` can't unpin CAO without losing part of the install: ``.
If a source cannot be reconstructed, follow [the install-kind table](../updating.md#why-the-command-is-source-aware).

A local directory install exits 1 and prints this for a simple path without
spaces or add-ons:

```text
Error: CAO was installed from a local directory (<path>). `cao update` can't advance a local install; update the local source, then reinstall: uv tool install <path> --reinstall (for a git checkout, first run: git -C <path> pull)
```

An editable install includes `--editable`. The hint includes reconstructable
extras and `--with` requirements. If it cannot carry them, review the receipt
with the user before reinstalling.

**What you should see** for Git is `Updating cli-agent-orchestrator from git (<source>)...`,
then `$ uv tool upgrade cli-agent-orchestrator --reinstall`, followed by
`✓ CAO is up to date. Restart any running cao-server to pick up the new version.`
The old server keeps running until restarted. Repeat the receipt and discovery
checks in steps 3 and 5, and [Reconnect your MCP connection](snippets.md#reconnect-your-mcp-connection).
Expect `recorded` for each selected add-on, `Loaded CAO plugin: discord` in
the new startup log, and `load_skill` in the reconnected CAO MCP tool list
when the profile exposes it. If you selected `agui`, check its import too:

```bash
"$CAO_PY" -c 'import ag_ui; print("agui import OK")'
cao plugin list --json
```

Expect `agui import OK`, the same agent-plugin skill in the list, HTTP 200
from `GET /plugins`, and `cao-session-management available` from step 6.
Repeat the synthetic message check if the destination is approved.

## 9. Optionally install from a provider marketplace

> **User step.** Check the [marketplace instructions](../agent-plugins.md#install-from-the-marketplace).
> Sign in using the [provider setup guide](providers.md) and choose the install
> scope yourself. From a Claude Code prompt, run:
>
> ```text
> /plugin marketplace add awslabs/cli-agent-orchestrator
> /plugin install cao@cli-agent-orchestrator
> ```
>
> For Codex, run from your shell:
>
> ```bash
> codex plugin marketplace add awslabs/cli-agent-orchestrator
> codex plugin add cao@cli-agent-orchestrator
> ```

**What you should see** is `cao@cli-agent-orchestrator` installed in the chosen
client and scope. Open the client's plugin view and verify the skill
`cao-session-management`. The GitHub marketplace tracks `main`, so its catalog
can describe unreleased behavior. The install lives in the selected client.
Step 6 puts skills in CAO's own store.

## 10. Undo

Get the user's OK before removing packages or restarting. Close demo terminals
referencing the plugin. Remove only the agent plugin installed in step 6.
Leave persistent data unless the user specifically requests a purge.

```bash
cao plugin remove cao
cao plugin list --json
```

Have the user restore the previous launcher configuration or remove the
Discord variables and gate if this guide added them. Reinstall the original
CAO recipe with `--reinstall` from the same uv tool environment, and restart
and check health. To restore an older CAO release, use the previous Git commit
or pinned registry version. The user can revoke the webhook in Discord and
uninstall a marketplace package from the chosen client's plugin view.
Already delivered messages and the remote Git ref's advancement are outside
this rollback.

**What you should see** is no `cao` record in the local plugin list, no
`cao-discord` or newly added `agui` in the restored receipt, and `server answers`
after restarting. The new startup log has no `Loaded CAO plugin: discord`.
If the gate was previously off, `GET /plugins` returns 404 again.

## Symptom → fix

| Symptom | Cause | Fix |
| --- | --- | --- |
| No `Loaded CAO plugin: discord` and entry-point check fails | Plugin is absent from the server's Python | Find its interpreter again and repeat steps 3–5 |
| `Failed to load plugin 'discord'` | Entry point load or plugin setup raised | Check the traceback locally and correct the launch configuration |
| Plugin loads but receipt says `NOT recorded` | Installed with a plain pip command | Reinstall with the complete uv recipe and check the receipt |
| `agent plugin surface disabled` | The server's gate is off | Set the gate in its launcher and restart |
| `mcp.server_name_unsupported` | Provider cannot serialize the name | Review the rule and have the plugin author rename the server |
| Startup log is unchanged after an update | Same server process is still running | Repeat the restart and health checks |

## FAQ

**Can the agent do the whole thing?** The user configures credentials, runs
the live send and update, and handles provider sign-in and marketplace prompts.

**What leaves this machine?** uv can fetch packages and Git sources. The event
plugin sends inter-agent message text and sender display names to the webhook.
A marketplace install fetches the GitHub catalog and packages.

## Report to the user

Report the CAO source, the receipt entries by package or extra name, checked
startup lines, projected skill and provider, smoke-test result, pending user
steps, and the original install recipe for Undo.
