# Setup guides an agent can follow

Some CAO features take many careful steps to set up by hand, and most of the ways they go wrong
are silent. A setup guide is a runbook for that case: you ask your agent to "set up X for me",
and it follows the guide step by step. Every step ends with a check, so a failure shows up at
the step that caused it. The guide names the steps that need your OK (including anything that
costs money) and the steps only you may do (logins, keys, consent prompts). Each guide is
plain enough for you to read along.

A guide covers setup only. For what a feature is and how it behaves, it links the feature's own
doc.

- **Writing a guide?** Start from the [template](TEMPLATE.md), and add a row below.
- **In the CLI?** Use `cao setup list` and `cao setup show <feature>` for the guides
  shipped from this folder. Read `ephemeral-agents` and `remote-ec2` from their repository
  links below. Run `cao setup show snippets` to read the shared steps in the CLI.
  These commands are read-only.
- **Steps every guide shares** (back up settings, find the server's Python, check an add-on is
  in uv's receipt, restart and wait for health, reconnect MCP) are on one page:
  [Shared setup snippets](snippets.md).

The plan for the whole set is in issue
[#1516](https://github.com/awslabs/cli-agent-orchestrator/issues/1516).

## Status

- **Available**: the guide exists and is ready to follow.
- **Rehearsed**: the guide exists, and an agent followed it on Linux up to the provider
  login. The run with a logged-in provider is still to do, so expect fixes.
- **Planned**: on the roadmap; the guide doesn't exist yet.

New guides are each followed end to end once, on Linux, before they're listed as available.
macOS is best effort unless a guide says otherwise.

## Available guides

The first two predate this folder. The EC2 guide now lives in `examples/deploy/ec2/`, after the examples were regrouped, so update any old link to it.

| Guide | Feature | What it sets up | Status |
| --- | --- | --- | --- |
| [Set up ephemeral agents and a decider](../ephemeral-agents-agent-setup.md) | `ephemeral-agents` | Single-use helper agents, and a decider that picks their model size | Available |
| [Set up a fresh CAO box on EC2](../../examples/deploy/ec2/AGENT-SETUP.md) | `remote-ec2` | One always-on CAO box in AWS, reached from your laptop over SSM. The optional Telegram relay has its own [manual guide](../../examples/deploy/ec2/telegram/README.md) | Available |
| [Install CAO and launch a first supervisor](install.md) | `install` | Python, uv and tmux 3.3+; `uv tool install`; start `cao-server` and check `/health`; the `cao` on `PATH` belongs to that server; `code_supervisor` launched with an explicit `--provider`, attached and answering | Rehearsed |
| [Set up a provider for CAO](providers.md) | `providers` | Claude Code, Codex, Kiro CLI v2, Hermes, Kimi Code, OpenCode, Copilot, Cursor, Antigravity, Qwen, MiniMax, OMP and Grok | Rehearsed. The second and third waves (every provider listed here except Claude Code, Codex and Kiro CLI v2) used stubs and `mock_cli`. Signed-in round trips pending |
| [Set up self-learning](self-learning.md) | `self-learning` | Outcome reporting and retrospection, profile SOP approval, and an itemized, non-mutating promotion preview | Rehearsed with `mock_cli`; promotion apply remains a user decision |
| [Set up control-plane authentication](auth.md) | `auth` | Local-token and IdP modes, authenticated CLI and in-pane MCP, Web UI token, and narrow network allowlists | Rehearsed with `mock_cli`; browser tab and WebSocket pending a user run |
| [Set up a first workflow and approve its plan](workflows.md) | `workflows` | Create a two-step draft, discover its plan, hand approval to the user, run and inspect the retained result | Rehearsed with mock_cli; real provider pending |
| [Set up agent profiles and tool restrictions](profiles.md) | `profiles` | Discover and install a profile per provider, verify restrictions and settings, and hand key entry to the user | Rehearsed with mock_cli; hard enforcement pending |
| [Set up MCP Apps and AG-UI in outside hosts](mcp-apps.md) | `mcp-apps` | MCP Apps and outside stdio hosts, AG-UI streams, CORS and the server's `agui` extra | Rehearsed on scratch API; host rendering and bundle build pending |
| [Set up the Kiro CLI v3 engine](kiro-v3.md) | `kiro-v3` | Version admission, workspace checks, a restricted profile, and the signed-in preview smoke test | Rehearsed offline. Signed-in Kiro launch pending |
| [Set up server add-ons that survive CAO updates](add-ons.md) | `add-ons` | Event plugins and extras in uv's receipt, projected agent-plugin skills, and restart and delivery checks after an update | Rehearsed on a local Git scratch install with mock_cli and a loopback webhook. Discord, a live `cao update` on the user's installation, live provider checks, and the Claude Code and Codex marketplace installations are pending |
| [Set up an Obsidian vault for CAO memory](obsidian-vault.md) | `obsidian-vault` | Map vault folders to memory scopes, review and apply reconciliation, verify vault recall, restore native recall | Rehearsed on Linux in scratch; macOS, an authenticated server and agent-scope recall pending |
| [Set up a Herdr terminal backend](herdr.md) | `herdr` | Pinned binaries, TUI and herdr-core sessions, health and inbox checks, and switching back to tmux | Rehearsed with mock_cli on TUI and headless core; release verification, desktop app, managed services and macOS pending |
| [Set up the fleet coordinator](fleet.md) | `fleet` | Two or more CAO nodes on a private network, a `fleet.json` registry and the per-node `bin/fleet` helper, the panel with `CAO_PANEL_TOKEN`, launch, reply and removal on the intended node, the optional Claude Code conductor, and one teardown | Rehearsed on one Linux host with two scratch nodes, mock_cli and the panel. The two-machine run, bootstrap on Linux and macOS, the panel service and the AI conductor are pending |
| [Set up OpenTelemetry for CAO](otel.md) | `otel` | The server's `otel` extra, OTLP export, and a dispatch span and counter in a local Collector | Rehearsed with mock_cli and a loopback OTLP/HTTP receiver; Collector pending |
| [Run a CAO agent in headless CI](headless-ci.md) | `headless-ci` | Runner setup, a credential-free smoke test, status and cleanup checks, and a GitHub Actions workflow | Rehearsed with mock_cli locally; GitHub Actions pending |
| [Set up the Rust TUI](tui.md) | `tui` | Check for the bundled binary, rebuild from source with Cargo, open the TUI and recheck after upgrades | Rehearsed on Linux with existing toolchains |

## Planned guides

Listed in roadmap order. File names are the planned ones, so they aren't links yet.

| Planned guide | File | What it will cover | Status |
| --- | --- | --- | --- |
| Kiro CLI v3 engine | `kiro-v3.md` | The supported `kiro-cli` versions, workspace `.kiro/` checks, `cao install --engine v3`, and each refusal with its fix | Planned |
| Agent profiles, tool restrictions and settings | `profiles.md` | Install and verify a profile per provider, `role` or `allowedTools`, which providers enforce, writing settings safely | Planned |
| Workflows: first run and plan approval | `workflows.md` | A headless provider, create from a draft, the discovery run, your approval, the real run, the result | Planned |
| MCP Apps, AG-UI and outside MCP hosts | `mcp-apps.md` | Turning the surfaces on, host config for `cao-mcp-server` and `cao-ops-mcp-server`, the AG-UI flag, CORS and the `agui` extra | Planned |
| Server add-ons and surviving `cao update` | `add-ons.md` | Event plugins and extras in the server's Python, recorded in uv's receipt; agent plugins; re-checking after `cao update` | Planned |
| Agent profiles, tool restrictions and settings | `profiles.md` | Install and verify a profile per provider, `role` or `allowedTools`, which providers enforce, writing settings safely | Planned |
| Control-plane auth and network | `auth.md` | Local-token and IdP modes, the web UI token, widening the allowed hosts and origins only as needed | Planned |
| Multi-machine setups | to be named | EKS elastic workers, the self-hosted decision model and the super-agent kit, each with a cost OK and a teardown | Planned |

## Front matter

Every guide starts with YAML front matter, so tools can list guides and check them:

```yaml
---
feature: <short-id>          # the Feature column above
title: Set up <feature>
applies_to: <the commands and keys the guide's preflight probes for>
user_steps: [<step numbers containing a user step>]
consent_before: [<step numbers that need the user's OK first>]
touches: [<what it changes: settings.json, the server's Python, provider config, cloud>]
undo: true               # the Undo step reverses every write
---
```

The [template](TEMPLATE.md) explains each key.
