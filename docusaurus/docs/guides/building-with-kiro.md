---
sidebar_position: 2
---

# Building with Kiro CLI

This guide covers how to use CAO with Kiro CLI, the default provider. Kiro CLI is an AI-powered coding assistant that operates through agent-based conversations with customizable profiles.

## Prerequisites

1. **AWS Credentials** -- Kiro CLI authenticates via AWS:
   ```bash
   aws configure
   # Or use SSO, IAM Identity Center, environment variables, etc.
   ```
2. **Kiro CLI** installed -- follow the official installation instructions at [kiro.dev](https://kiro.dev):
   ```bash
   kiro-cli --version
   ```
3. **CAO** installed with `cao-server` running.

## Launching a Kiro CLI Session

Kiro CLI is the default provider, so no `--provider` flag is needed:

```bash
# Start the server
cao-server

# Launch (kiro_cli is the default)
cao launch --agents code_supervisor
```

Explicitly specifying the provider:

```bash
cao launch --agents code_supervisor --provider kiro_cli
```

:::note
Kiro CLI **requires** an agent profile -- it cannot be launched without one. Always use `--agents <profile>`.
:::

CAO always passes `--trust-all-tools` to Kiro CLI so agents don't block on tool permission prompts. CAO never passes `--legacy-ui`: it can't be combined with the engine CAO selects, and on its own it drops Kiro to an engine that serves no MCP tools. On the v2 engine, if kiro-cli shows its one-time `--trust-all-tools` consent dialog at startup, CAO accepts it for that session only. On v3, CAO answers no dialog and refuses the launch instead.

:::note[Kiro v3 (preview)]
`cao launch ... --engine v3` runs Kiro's v3 engine. It is opt-in and still in preview: CAO checks the agent's limits before any task is typed, and refuses kiro-cli versions it hasn't verified. Kiro can also run ephemeral helpers, on v3 only. See [Kiro v3 (preview)](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/kiro-cli.md#kiro-v3-preview) and [Ephemeral helpers on v3](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/kiro-cli.md#ephemeral-helpers-on-v3).
:::

## Dual UI Mode

Kiro CLI supports two UI modes, and CAO auto-detects which is active:

### New TUI (default)

The latest Kiro CLI uses a rich terminal UI with:
- Agent name and model displayed in a header bar
- `ask a question, or describe a task` idle prompt
- A credits line that ends each turn: `▸ Credits: …` before 3.10.3, `turn N credits · session N credits · Ns` from 3.10.3
- Progress indicators and credit tracking

### Legacy UI

Older versions or `--legacy-ui` flag show:
- `[profile_name] >` prompt format
- Green arrow (`>`) response markers
- ANSI-colored output

CAO's status detection and message extraction work with both modes seamlessly. The provider tries legacy extraction first; if no green arrows are found, it falls back to TUI extraction.

## Profile Requirement

Unlike Claude Code (which can run without a profile), Kiro CLI always needs a profile. CAO sends the profile name to Kiro CLI's `--agent` flag, which resolves to a file in `~/.kiro/agents/`.

When you `cao install developer`, CAO converts the agent profile to Kiro's native JSON format and places the `.json` file in the configured Kiro agents directory (default `~/.kiro/agents/`). The JSON includes the system prompt, model, MCP servers, and skill resources.

## Custom Agent Directory

Change where Kiro CLI agent profiles are stored:

```bash
# Via settings.json
cao config set agents.dirs.kiro_cli /path/to/my/agents

# Via environment variable
export CAO_AGENTS_DIR=/path/to/my/agents
```

On the v3 engine, Kiro loads agents only from `~/.kiro/agents`, so a v3 launch with `CAO_AGENTS_DIR` set elsewhere is refused (`kiro_v3_agents_dir_unsupported`). Use the default directory for v3 agents.

## Skill Delivery

CAO skills are delivered to Kiro CLI via native `skill://` resources registered in the agent JSON. When you `cao install` a profile, skill URIs pointing to `~/.aws/cli-agent-orchestrator/skills/` are embedded in the agent config. Kiro CLI loads skill metadata automatically from these URIs; full skill content is fetched via the `load_skill` MCP tool at runtime when the agent needs it.

## Cross-Provider Supervisor on Kiro

A common pattern: use Kiro CLI as the supervisor (leveraging its AWS integration) while delegating to Claude Code or Codex workers for implementation:

```markdown
---
name: aws_supervisor
description: AWS-aware orchestrator
provider: kiro_cli
role: supervisor
---

You are a supervisor agent with AWS expertise. Delegate coding tasks to the
`developer` agent (runs on Claude Code) and review tasks to `reviewer`.
```

## Status Detection

The Kiro CLI provider detects terminal states:

| Status | Indicator |
|--------|-----------|
| IDLE | Agent prompt visible (`ask a question, or describe a task` or `[profile] >`) |
| PROCESSING | No idle prompt found (agent is generating) |
| COMPLETED | Response marker present + idle prompt after it |
| WAITING_USER_ANSWER | Permission prompt (`Allow this action? [y/n/t]:`) |
| ERROR | Known error indicators (e.g., "Kiro is having trouble responding") |

## Troubleshooting

| Issue | Solution |
|-------|----------|
| "No agent profile" error | Kiro CLI requires a profile. Ensure you use `--agents <name>` and the profile is installed in `~/.kiro/agents/`. |
| AWS auth failure | Verify credentials: `aws sts get-caller-identity`. Check that your session/role is valid. |
| Status stuck on PROCESSING | The TUI may have changed format. Update Kiro CLI and CAO to latest versions. Attach to tmux to inspect output. |
| Profile not found | Run `cao profile list` to see available profiles. Check `cao config get agents.dirs.kiro_cli` for the scan directory. |
| Permission prompt blocking | Attach to tmux (`tmux attach -t cao-<session>`) and respond to the prompt manually, or use `--yolo` mode. |
