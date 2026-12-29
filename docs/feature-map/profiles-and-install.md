# Profiles and install

## What exists

A **profile** is one Markdown file: YAML frontmatter (`name`, `description`,
`role`, `tags`, `capabilities`, `mcpServers`, optional `provider:`, optional
`displayName:`) plus the prompt body. `displayName` is only the default
display-only instance label for terminals launched from the profile; an explicit
launch label overrides it. A profile is not a running agent; an agent is a
profile plus a provider plus a model, launched. Six profiles ship built in
(`src/cli_agent_orchestrator/agent_store/`: `code_supervisor`, `developer`,
`memory_manager`, `retrospector`, `reviewer`, `workflow_scout`).

**Install** translates a profile into the form one provider CLI reads, and
records it locally. The pieces:

- CLI: `src/cli_agent_orchestrator/cli/commands/profile.py` (`list`, `show`,
  `validate`, `remove`, `templates`, `create`, `find`, `preview`) and
  `cli/commands/install.py` (`cao install`).
- Service: `install_agent()` in
  `src/cli_agent_orchestrator/services/install_service.py:1996`, plus
  `profile_store.py`, `profile_validator.py` and `profile_search.py`.
- Local copies under the CAO home: the profile in `agent-store/` and the
  runtime context copy in `agent-context/`
  (`src/cli_agent_orchestrator/constants.py:451`, `:454`). Provider artifacts
  live in that provider's own config area; for OpenCode that is
  `~/.aws/opencode/` (`constants.py:504`), separate from a personal
  `~/.config/opencode/`.
- Depth: [Agent Profile Format](../agent-profile.md), including
  [Installation](../agent-profile.md#installation) and provider precedence.

## How a user reaches it

```bash
cao profile list            # also show, validate, remove, templates, create, find, preview
cao profile validate developer
cao install developer --provider opencode_cli
```

Four profile commands support authoring and discovery.
`cao profile templates` lists the bundled scaffolding templates (AWS task
templates such as `aws/sqs-monitor` and `aws/stepfunction`).
`cao profile create --template <name> --config <config.json>` renders one
template with values from the JSON config into a ready-to-install `.md`
profile (`cli/commands/profile.py:384`); it writes a file only, so the result
still needs `cao install <file>`. `cao profile find "<query>"` searches
installed and built-in profiles by name, description, tags and capabilities
and ranks matches by score (`--limit`, `--json` supported;
`cli/commands/profile.py:434`); it is how a supervisor finds a suitable
profile when it does not know the name.
`cao profile preview --provider mock_cli -- reviewer` reports the worker's
default tool grants and delegation ceiling as JSON. The CLI searches the
enabled profile stores in order, starting with the local `agent-store/`,
then provider directories, extra directories and finally the built-in store
(`utils/agent_profiles.py:557-574,616-673`). Run it with the server's CAO
installation, home and settings. A successful preview alone cannot confirm
that the provider has the agent installed. See the
[workflow walkthrough](workflows.md#how-to-drive-it) for the approval checks.

`cao install` takes a built-in name, a local `.md` path, or an HTTPS URL.
Provider precedence is the `--provider` flag, then the profile's frontmatter
`provider:` key, then the default, which is `kiro_cli`
(`cli/commands/install.py:65`, `constants.py:64`). Install is a file
operation: it does not call `cao-server`. Launching is the step that talks to
the server, and it needs the profile installed for the provider being
launched. `--env KEY=VALUE` (and `env_vars` over HTTP) stores values in the managed
env file. A name that could not be read back refuses the install, and none of the
values is stored (`check_env_key` in `utils/env.py`).

## How to drive it

No server and no model credentials are needed for install; this run used a
scratch home and a real OpenCode binary (1.19.6) as the provider:

```bash
export HOME="$(mktemp -d)"
export CAO_HOME_DIR="$HOME/.aws/cli-agent-orchestrator"
cao profile list
cao profile validate developer
cao install developer --provider opencode_cli
cao profile show developer
OPENCODE_CONFIG_DIR="$HOME/.aws/opencode" opencode agent list
cao profile templates
cao profile find "code review" --limit 3
find "$HOME/.aws" -type f
```

Recorded output on commit `e39ca0f3` (scratch home abbreviated as `<home>`):

```text
NAME                SOURCE    DESCRIPTION
code_supervisor     built-in  Coding Supervisor Agent in a multi-agent system
developer           built-in  Developer Agent in a multi-agent system
memory_manager      built-in  Context-Manager Agent — curates memory injection for worker agents
retrospector        built-in  Retrospective Agent — distills workflow outcomes into durable memory lessons
reviewer            built-in  Code Reviewer Agent in a multi-agent system
workflow_scout      built-in  Read-only locator for existing CAO workflow specs

6 profile(s) found.
✓ developer: valid
✓ Agent 'developer' installed successfully
✓ Context file: <home>/.aws/cli-agent-orchestrator/agent-context/developer.md
✓ opencode_cli agent: <home>/.aws/opencode/agents/developer.md

Profile: <home>/.aws/cli-agent-orchestrator/agent-store/developer.md
  name:         developer
  description:  Developer Agent in a multi-agent system
  role:         developer
  provider:     opencode_cli
  mcpServers:   cao-mcp-server
  prompt:       3052 chars

$ opencode agent list   # with OPENCODE_CONFIG_DIR=<home>/.aws/opencode
build (primary)
...
developer (all)

<home>/.aws/cli-agent-orchestrator/agent-context/developer.md
<home>/.aws/cli-agent-orchestrator/agent-store/developer.md
<home>/.aws/opencode/agents/developer.md
<home>/.aws/opencode/cao-grants.json
<home>/.aws/opencode/opencode.json

TEMPLATE                       DESCRIPTION
aws/cloudwatch-logs            Search and tail CloudWatch log groups
aws/sqs-monitor                Poll an SQS queue until all messages are consumed
aws/stepfunction               Trigger and monitor AWS Step Functions executions
…
7 template(s) available.

NAME             SCORE    DESCRIPTION
reviewer         2.8777   Code Reviewer Agent in a multi-agent system
code_supervisor  1.4736   Coding Supervisor Agent in a multi-agent system
developer        1.4134   Developer Agent in a multi-agent system

3 profile(s) matched.
```

Three things to notice: install wrote into CAO's own OpenCode config root
(`~/.aws/opencode/`, with the translated agent, `opencode.json` and
`cao-grants.json`), not a personal `~/.config/opencode/`; OpenCode itself
then lists `developer (all)` among its agents, which is what launch needs;
and after install, `profile show` resolves the local `agent-store/` copy
(not the built-in), recording `provider: opencode_cli`.

## What usually lies

- **Symptom:** launch fails with `Agent not found: "developer"` even though
  `cao profile list` shows the profile. **Cause:** listing shows profiles CAO
  knows about; the provider CLI only sees agents installed into its own
  config. Install is per profile **and** per provider, so installing for one
  provider does nothing for another. **Fix:** run
  `cao install developer --provider <the provider you launch with>` first.
- **Symptom:** a launch or install targets Kiro when the user never chose it,
  failing with a missing `kiro-cli`. **Cause:** with no `--provider` flag and
  no frontmatter `provider:`, resolution falls through to the default
  `kiro_cli` (`cli/commands/install.py:65`, `constants.py:64`). **Fix:** pass
  `--provider` explicitly, or set `provider:` in the profile.
- **Symptom:** install appears to need the server, or a running server seems
  to prove a profile is installed. **Cause:** `cao install` only writes files
  (local store, context copy, provider artifacts); `cao launch` is the
  command that calls `cao-server`. The two steps fail independently.
  **Fix:** debug them separately — check the files install wrote, then check
  server health for launch.
- **Symptom:** OpenCode is configured, but the CAO agent still has no model
  or is not found. **Cause:** CAO manages its own OpenCode config root at
  `~/.aws/opencode/` (`constants.py:504`), not the personal
  `~/.config/opencode/`. **Fix:** check the CAO-managed copy; settings in the
  personal config do not carry over.
- **Symptom:** editing the built-in profile in the repo changes nothing at
  launch. **Cause:** once installed, the local `agent-store/` copy shadows
  the built-in (see the Drive output: `profile show` resolves the local
  path). **Fix:** edit or remove the local copy (`cao profile remove`), or
  reinstall after changing the source.
