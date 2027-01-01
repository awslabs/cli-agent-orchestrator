# Profiles and install

## What exists

A **profile** is one Markdown file: YAML frontmatter (`name`, `description`,
`role`, `tags`, `capabilities`, `mcpServers`, optional `provider:`) plus the
prompt body. A profile is not a running agent; an agent is a profile plus a
provider plus a model, launched. Six profiles ship built in
(`src/cli_agent_orchestrator/agent_store/`: `code_supervisor`, `developer`,
`memory_manager`, `retrospector`, `reviewer`, `workflow_scout`).

**Install** translates a profile into the form one provider CLI reads, and
records it locally. The pieces:

- CLI: `src/cli_agent_orchestrator/cli/commands/profile.py` (`list`, `show`,
  `validate`, `remove`, `templates`, `create`, `find`, `preview`) and
  `cli/commands/install.py` (`cao install`).
- Service: `install_agent()` in
  `src/cli_agent_orchestrator/services/install_service.py:2005`, plus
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

Run this from a checkout with CAO installed. It validates a built-in profile
and previews it for the mock provider without a server, provider binary or login.

```bash
(
    CAO_HOME_DIR=$(mktemp -d) || exit 1
    export CAO_HOME_DIR
    trap 'rm -r -- "$CAO_HOME_DIR"' EXIT
    cao profile validate developer
    cao profile preview --provider mock_cli -- developer
)
```

Expect `developer: valid` and JSON containing `step_args` and `allowedTools`.
From a checkout with dev dependencies, check the OpenCode installer against
scratch paths and fixture data.

```bash
CAO_API_PORT=1 CAO_TUI_AUTOBUILD=0 uv run --no-sync pytest --no-cov -q test/cli/commands/test_install_opencode.py
```

Expect the install tests to pass.
For installing and checking the real OpenCode artifact, first install the OpenCode
binary and use a disposable operating-system user or isolated machine. Follow
[the provider setup](../opencode-cli.md) and [profile installation](../agent-profile.md#installation).
Starting an actual OpenCode agent also needs a provider login.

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
  the built-in (`utils/agent_profiles.py`, `_read_installed_agent_profile_source`).
  **Fix:** edit or remove the local copy (`cao profile remove`), or
  reinstall after changing the source.
