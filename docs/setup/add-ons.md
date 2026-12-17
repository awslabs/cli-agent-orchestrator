---
feature: add-ons
title: Set up server add-ons that survive CAO updates
applies_to: cao update, agent plugin add and list, and agent send-message
user_steps: [4, 7, 8, 9]
consent_before: [3, 4, 5, 6, 7, 8, 9, 10]
touches: [server Python, uv tool receipt, server launch environment, agent plugin store, temporary example package, provider marketplace, webhook destination]
undo: false
---

# Set up server add-ons that survive CAO updates

Ask your agent to “set up CAO add-ons and check that they survive an update.”

**Why a runbook.** Most failures are quiet.

- An event plugin installed outside the server's Python never appears in its
  startup log.
- A plugin added with `uv pip install` can load today and disappear during an
  upgrade. An already-running server keeps its old plugin loaded.
- The right `cao` on `PATH` can still update the wrong uv tool directory or
  install an agent plugin into a different CAO home.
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
  rehearsal, use `mock_cli` and a private loopback HTTP receiver. The Discord
  plugin forwards inter-agent messages from the whole server to the configured
  destination.

### Rules for the agent

1. **Stop at the first failed check.** Match the actual error and report the step.
2. Get the user's explicit OK before installing or reinstalling packages, changing
   launch configuration, restarting, installing or removing an agent plugin,
   sending a message to the webhook, updating CAO, or changing a provider's
   marketplace configuration. Those are steps 3–10. Before step 4, get explicit
   approval for the plugin to send the entire text and sender's window name or
   terminal ID of every inter-agent message the server emits, including ordinary
   work in other sessions, to Discord and anyone who can read the chosen channel.
3. **User steps** are 4, 7, 8 and 9. Hand over the commands and wait for the user.
   The webhook URL, sign-in and marketplace confirmation are theirs.
4. Report environment variable names only. Keep credentials out of command output
   and reports. The operator keeps the exact install recipe and private launcher
   configuration. Report source URLs only after sanitizing them, and identify
   add-ons by name.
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
9. Optionally verify a real provider or install from its marketplace.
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
original recipe and the confirmed launch directory. Also record the baseline
Discord discovery or warning in the startup log. On an auth-off loopback
server, use the step 6 `GET /plugins` request to record the gate's HTTP
status. On an authenticated server, have the operator use their authenticated
client. Keep warning details local.

## 2. Find the server's Python and probe the build

Use [Find the server's Python](snippets.md#find-the-servers-python). Keep
`CAO_PY`. Use [Check an add-on is in uv's receipt](snippets.md#check-an-add-on-is-in-uvs-receipt)
to identify the CAO source and existing requirements. Follow its stop conditions
for redacted sources or index options. If either example plugin is already in
use, review the existing configuration with the user before installing it again.
Keep the receipt's original requirements for the Undo comparison.

Before step 3, record a rollback target alongside the original recipe. For a
Git install, run the block below in the verified server interpreter. It prints
only the installed commit ID from the distribution's `direct_url.json`. A
moving ref such as `@main` can install a different commit at the same version.
For a registry install, record the version from the verified interpreter with
`"$CAO_PY" -c 'from importlib.metadata import version; print(version("cli-agent-orchestrator"))'`.

```bash
"$CAO_PY" - <<'PYTHON'
import json
import re
from importlib.metadata import PackageNotFoundError, distribution

try:
    metadata = distribution("cli-agent-orchestrator").read_text("direct_url.json")
    commit = json.loads(metadata or "{}")["vcs_info"]["commit_id"]
except (OSError, PackageNotFoundError, KeyError, TypeError, ValueError):
    commit = None
if not isinstance(commit, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
    raise SystemExit("No valid installed Git commit ID. Stop and check the installation.")
print(commit)
PYTHON
```

```bash
cao update --help
cao plugin --help
cao agent send-message --help
cao launch --help
```

**What you should see** is exit 0 for all four probes. Plugin help includes
`add`, `list` and `remove`. Send-message help includes `--to`. Launch help
includes `--agents` and `--provider`. The interpreter check gives the same
resolved CLI path twice and the receipt check prints
`uv tool venv: the receipt applies`. The Git block prints one full hexadecimal
commit ID. If it reports `No valid installed Git commit ID. Stop and check the installation.`,
resolve the rollback target with the user before proceeding.

## 3. Record the event plugin and optional extra

Use the [Discord event-plugin example](../../examples/integrations/plugins/cao-discord/README.md).
Set `CAO_SOURCE` to the original CAO requirement and `DISCORD_PLUGIN` to the
absolute path to `examples/integrations/plugins/cao-discord`. For Git, keep the
same URL and ref.

Reinstalling the same moving Git ref can advance CAO during this step, so
record the installed commit before and after the reinstall using the step 2
probe to distinguish this change from the update in step 8.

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
> → Webhooks**, create a webhook and keep the URL private.
>
> **Approve the forwarding scope before supplying the URL.** The plugin
> attempts to post the entire text and the sender's tmux window name or terminal ID
> for every inter-agent message this server emits, including direct sends,
> handoffs and assignments. This covers ordinary work in other sessions on the
> same server. Discord and anyone who can read the chosen channel can see
> accepted messages. Step 7 uses synthetic text.
>
> To stop future forwarding, remove `CAO_DISCORD_WEBHOOK_URL` from the
> launcher environment and any applicable dotenv source, then restart so the
> plugin is skipped. Or reinstall from a recipe that omits `cao-discord` so
> the package is removed from the server's Python, then restart so its entry
> point is absent. Use the step 10 uv target check before reinstalling and
> keep that requirement out of the operator's install recipe. Unsetting the
> variable in another shell or uninstalling the package leaves the running
> plugin with the URL it read at startup. It can keep forwarding until the
> process stops.
> Revoking the webhook in Discord blocks acceptance there. Existing channel
> messages may remain.
>
> Once you approve that scope, set `CAO_DISCORD_WEBHOOK_URL` in the normal
> server launcher. For a foreground server, run these commands in the shell
> that will start it.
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
Set `STARTUP_LOG` to the application log path printed after `Server logs:` on
startup. By default the log file includes the discovery line at `INFO`. The
console receives the application log's `WARNING` and higher messages.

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

Use the [agent-plugin dog-food example](../../examples/integrations/agent-plugins/agent-plugins-dogfood/README.md)
as the source for the manifest schema. A running server seeds its built-in
skills at startup. Adding the example's unmodified operator package can
report `projection.preexisting_collision` for a built-in skill, for example:
`Skill 'cao-session-management' from plugin 'cao' was not projected: a built-in or user-added skill of that name already exists and keeps resolving`.
Use a uniquely named skill for this test so a built-in cannot satisfy the check.
Use the selected server for every plugin and skill API check. With auth on,
have the operator use their authenticated client. With auth off on loopback,
set `CAO_ORIGIN` to the confirmed server origin. Run this check before and
after enabling the gate.

```bash
curl -sS -w '\nHTTP %{http_code}\n' "$CAO_ORIGIN/plugins"
```

With the user's OK, set `CAO_AGENT_PLUGINS_ENABLED=1` in the server's
launcher and export it in the CLI shell. For a foreground server this is the
same command in its launch shell:

```bash
export CAO_AGENT_PLUGINS_ENABLED=1
```

For the offline mock check, put `test/providers/fixtures/bin` from the
checkout on the scratch server's `PATH` before restarting. Restart using
step 5 and repeat the API check. The gate accepts `1`, `true`, or `yes`,
ignoring case and surrounding whitespace. The value `on` leaves it off.
With the CLI gate off, `cao plugin list` reports
`Error: The agent plugin surface is not released yet (pending graduation, #1244; the verb is decision M1, recorded by the issue author in #573). Set CAO_AGENT_PLUGINS_ENABLED=1 to enable it.`

### Confirm the plugin store

The plugin CLI writes to the CAO home selected by the CLI shell. Confirm the
chosen server's CAO home from its launcher settings and account. Resolve its
`CAO_HOME_DIR` in the server's launch directory, or use the server account's
`~/.aws/cli-agent-orchestrator` when the variable is unset or blank. Set
`SERVER_CAO_HOME` to that absolute path. Check only paths and variable names.
In the shell that will run the plugin command, run:

```bash
python3 - "$SERVER_CAO_HOME" <<'PYTHON'
import os
import sys
from pathlib import Path

server_home = Path(sys.argv[1])
override = os.environ.get("CAO_HOME_DIR", "").strip()
cli_home = Path(override).expanduser() if override else Path.home() / ".aws/cli-agent-orchestrator"
if not server_home.is_absolute() or cli_home.resolve() != server_home.resolve():
    raise SystemExit("CAO home mismatch. Stop before changing the plugin store.")
print("CAO homes match")
PYTHON
```

Proceed only on `CAO homes match`. If the paths differ or the server's home
is unknown, stop and have the operator select the correct store before
running any plugin write.

Before installation, show the user the warning the CLI prints.

> Warning: Installing an agent plugin runs untrusted code and content from that source: its skills become instructions injected into your agents' prompts. CAO implements no trust model, signing, or provenance verification for agent plugins — the Agent Plugins specification defers all three.

Hermes and `mock_cli` have no plugin MCP delivery path. Codex can carry stdio
servers with names matching `^[A-Za-z0-9_-]+$`. MiniMax Code skips names outside
`^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$`. A name skip reports
`mcp.server_name_unsupported` with
`Server <name repr> has a name the target provider cannot express (must match <pattern>); entry skipped`.
A provider with no MCP path reports `mcp.provider_unsupported` per server with
`Provider <provider repr> has no MCP delivery path in CAO; server <name repr> is not delivered. Its skills are unaffected.`
See the [provider transport table](../agent-plugins.md#mcp-servers).
Provider capability and tool permission both apply to the plugin's MCP tools.

From the checkout root, create this temporary example package and keep the
`PLUGIN_ROOT` path for Undo.

```bash
PLUGIN_ROOT="$(mktemp -d)"
python3 - "$PLUGIN_ROOT" <<'PYTHON'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
template = json.loads(Path("agent-plugin/cao/plugin.json").read_text())
name = "add-ons-rehearsal"
(root / "plugin.json").write_text(json.dumps({"$schema": template["$schema"], "name": name}))
skill = root / "skills" / name
skill.mkdir(parents=True)
(skill / "SKILL.md").write_text(
    "---\nname: add-ons-rehearsal\ndescription: Identify the add-ons rehearsal skill.\n"
    "---\n\nReturn the phrase Add-ons rehearsal skill loaded.\n"
)
PYTHON
cao plugin validate "$PLUGIN_ROOT" --json
cao plugin add "$PLUGIN_ROOT"
cao plugin list --json
```

**What you should see** is HTTP 404 with `{"detail":"agent plugin surface disabled"}`
before the server gate opens and HTTP 200 afterward. Validation reports
`"loadable": true`. The add command prints
`Agent plugin 'add-ons-rehearsal' installed (1 skill(s) projected)` and the list
includes `add-ons-rehearsal` in `projected_skill_names`. Check the same
server's `GET /plugins` response for the projection. For the skill body, use
the operator's authenticated client or this command on an auth-off loopback
server:

```bash
curl -fsS "$CAO_ORIGIN/skills/add-ons-rehearsal" |
  python3 -c 'import json, sys; assert "Add-ons rehearsal skill loaded." in json.load(sys.stdin)["content"]; print("add-ons-rehearsal available")'
```

Expect `add-ons-rehearsal available`. For the offline check, use an unused
session name and start a [mock terminal](../mock-cli-provider.md#design)
on the same auth-off scratch server. Use the built-in `developer` profile,
or a profile whose `skills` filter is absent or matches `add-ons-rehearsal`.

```bash
curl -fsS --max-time 35 -X POST -G "$CAO_ORIGIN/sessions" \
  --data-urlencode 'provider=mock_cli' \
  --data-urlencode 'agent_profile=developer' \
  --data-urlencode 'session_name=add-ons-mock'
```

Save the returned `id` as `MOCK_ID`. Expect `idle` from
`GET /terminals/<MOCK_ID>` and that ID with `add-ons-rehearsal` in
`affected_sessions` from the same server's `GET /plugins`. The mock
provider echoes input. CAO resolves the skill through its store. Step 9 has
the live provider check.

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
delivers the message but the webhook fails. Keep the warning details local.
They can include the first 200 characters of the HTTP response body or the
HTTP exception text.

For an offline rehearsal, use two idle `mock_cli` terminals and a private
loopback receiver that logs the POST body and returns HTTP 204. With auth off
on the scratch server, send the same message via the inbox API. Set
`CAO_ORIGIN`, `SENDER_ID` and `RECEIVER_ID` to the scratch origin and IDs.

```bash
curl -fsS --max-time 50 -X POST -G "$CAO_ORIGIN/terminals/$RECEIVER_ID/inbox/messages" \
  --data-urlencode "sender_id=$SENDER_ID" \
  --data-urlencode 'message=CAO add-ons smoke message' \
  --data-urlencode 'wait_for_outcome=true'
```

Expect `"delivery": "delivered"` and POST JSON with the same `content` and
a `username`. Confirm the mock terminal echoes the message. This checks
that the plugin loads, formats and posts the event. Verify Discord's
acceptance in the live check.

## 8. Update, restart and check again

> **User step.** The update may fetch packages or Git changes. Recheck that the
> CLI is the server's own installation. In the update shell, resolve the CLI:
>
> ```bash
> readlink -f "$(command -v cao)"
> ```
>
> Compare it with step 2. Record the pre-update commit or registry version
> using step 2. Keep the current receipt requirements, Discord startup outcome
> and the step 6 gate status as the pre-update baseline. Have the operator
> keep the corresponding launcher configuration. Immediately before updating, run
> [the uv tool venv check](snippets.md#check-an-add-on-is-in-uvs-receipt)
> in this same shell with the verified `CAO_PY`. Proceed only if it prints
> `uv tool venv: the receipt applies`. A different uv tool directory means
> stop, even if the CLI path matches.
>
> ```bash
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
when the profile exposes it.

Only if you selected `agui`, run the import check and expect `agui import OK`.

```bash
"$CAO_PY" -c 'import ag_ui; print("agui import OK")'
```

Repeat [Confirm the plugin store](#confirm-the-plugin-store) in the shell where
you run the agent-plugin list check.

```bash
export CAO_AGENT_PLUGINS_ENABLED=1
cao plugin list --json
```

Expect the same agent-plugin skill in the list, HTTP 200
from `GET /plugins`, and `add-ons-rehearsal available` from step 6.
Repeat the synthetic message check if the destination is approved.

## 9. Optionally verify a real provider or install from its marketplace

> **User step.** For the CAO skill smoke test in a real provider, complete
> [provider setup](providers.md) and use an installed profile that can call
> the CAO `load_skill` tool and includes `add-ons-rehearsal` in its catalog.
> Set `PROFILE` and `PROVIDER` to those names and confirm the demo session
> name is unused. Review and answer the launch confirmation yourself.
>
> ```bash
> cao launch --agents "$PROFILE" --provider "$PROVIDER" --headless --session-name add-ons-skill 'Use the CAO load_skill tool to load add-ons-rehearsal. Return the phrase it asks you to return.'
> ```
>
> For a provider-specific installation, check the [marketplace instructions](../agent-plugins.md#install-from-the-marketplace).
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

**What you should see** is `Add-ons rehearsal skill loaded.` if you ran the
CAO provider check. If you used the marketplace, look for
`cao@cli-agent-orchestrator` installed in the chosen client and scope. Open
the client's plugin view and verify the skill
`cao-session-management`. The GitHub marketplace tracks `main`, so its catalog
can describe unreleased behavior. The install lives in the selected client.
Step 6 puts skills in CAO's own store.

## 10. Undo

Get the user's OK before removing packages or restarting. To roll back only
the update, keep the local agent plugin and go straight to
[Reinstall the selected baseline](#reinstall-the-selected-baseline) using
the step 8 baseline. To undo the whole setup, use the step 2 baseline and
close demo terminals referencing the plugin. For the step 6 mock session,
use `DELETE /sessions/<session_name from launch response>` on the chosen
server. If you launched the step 9 demo, close it with
`cao shutdown --session cao-add-ons-skill`. Remove only the agent plugin
installed in step 6. Leave persistent data unless the user requests a purge.
Before removing it, repeat [Confirm the plugin store](#confirm-the-plugin-store)
in the removal shell. Proceed only on `CAO homes match` and verify through
the same server's API.

Removal can list live sessions that reference the plugin's skills and ask
`Remove it anyway? [y/N]:`. Have the user answer the prompt. In a
non-interactive shell, the agent can pass `--yes` only after the user approves
removal despite those live sessions. If removal aborts, the CLI prints
`Aborted!` and the plugin stays installed.

```bash
export CAO_AGENT_PLUGINS_ENABLED=1
cao plugin remove add-ons-rehearsal
```

After successful removal, check the plugin list.

```bash
cao plugin list --json
```

After removal, delete the temporary example folder created in step 6 if it
still matches the recorded `PLUGIN_ROOT` path.

### Reinstall the selected baseline

Have the user restore the launch configuration for the selected baseline.
Reinstall CAO with
`uv tool install --reinstall` and the operator's saved extras and
`--with` requirements for that baseline. To restore its CAO build,
get the user's OK and pin the requirement at the recorded Git commit or
registry version. In a Git recipe, replace the moving ref with the recorded
commit. In a registry recipe, use `==<saved-version>` after any extras.
Immediately before reinstalling, compare the resolved CLI path with step 2
and rerun [the uv tool venv check](snippets.md#check-an-add-on-is-in-uvs-receipt)
in the reinstall shell. Stop unless the paths match and it prints
`uv tool venv: the receipt applies`. Then restart and check health.

The user can revoke a webhook created for the guide in Discord and uninstall
a marketplace package from the chosen client's plugin view. Already delivered
messages and the remote Git ref's advancement are outside this rollback.

**What you should see** after removing the demo plugin is
`Agent plugin 'add-ons-rehearsal' removed`, no entry for it in the local
plugin list, and HTTP 404 for `GET /skills/add-ons-rehearsal` on the chosen
server. After reinstalling and restarting, expect `server answers`, the saved
Git commit or registry version, and the same Discord startup outcome and
`GET /plugins` status as the selected baseline. Compare the receipt against
that baseline's extras and other requirements. Its CAO requirement now
records the rollback pin in place of any moving ref or version range.
For example, if the baseline had a working Discord plugin, expect
`Loaded CAO plugin: discord` and `cao-discord` in the restored receipt.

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

**What leaves this machine?** uv can fetch packages and Git sources.
See step 4 for the webhook's payload and channel visibility. A marketplace
install fetches the GitHub catalog and packages.

## Report to the user

Report the sanitized CAO source, the saved Git commit or registry version,
receipt entries by package or extra name, startup outcomes, projected skill
and provider, smoke-test result, and pending user steps. The original
installation recipe and any warning details stay with the operator.
