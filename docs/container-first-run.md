# Container first-run setup

A fresh container has no warm home state for the provider CLIs CAO runs in tmux. An
unanswered first-run prompt blocks the pane: a Codex sign-in menu reports `waiting_user_answer`,
and a Claude Code dialog CAO cannot recognize, such as the onboarding theme picker, ends in an
initialization timeout. Pre-seed only what a launch needs; never bake long-lived credentials or
tokens into shared image layers.

## Claude Code (`claude_code`)

**Onboarding.** Claude Code's first run opens an onboarding theme picker that CAO's startup
handler does not answer, so a fresh container fails with `Claude Code initialization timed
out`. Pre-seed the container user's `~/.claude.json` with `hasCompletedOnboarding: true`, mode `0600`:

```dockerfile
# Run as the user that launches CAO. The EKS image user is cao; the
# devcontainer feature creates no cao user, so replace cao with the user
# that launches CAO.
USER cao
RUN if [ ! -f "$HOME/.claude.json" ]; then \
        printf '{\n  "hasCompletedOnboarding": true\n}\n' > "$HOME/.claude.json" \
        && chmod 600 "$HOME/.claude.json"; \
    fi
```

The file must be owned by the user that launches `cao`; if a build stage must stay `root`,
`chown` it to that user (e.g. `chown cao:cao /home/cao/.claude.json`). The existence guard does
not touch an existing `~/.claude.json`; if your base image already has one, add
`"hasCompletedOnboarding": true` to it with `jq`, using the same temporary-file and `mv`
pattern as the workspace-trust merge below, instead of overwriting it. `hasCompletedOnboarding`
is the whole gate; `lastOnboardingVersion` is not read back and is deliberately unset, so the
seed does not pin a CLI version. Source: `examples/deploy/eks/Dockerfile`.

**Workspace trust.** By default CAO launches Claude Code with
`--dangerously-skip-permissions`, answers the bypass-permissions and Bedrock model-upgrade
dialogs, and its startup handler also auto-accepts the workspace trust prompt:
[Set up a provider](setup/providers.md#claude-code-claude_code) and
[Claude Code](claude-code.md#how-cao-knows-claude-code-has-started). If a trust dialog still
appears, pre-trust the workspace with
`projects["/absolute/workspace"].hasTrustDialogAccepted = true` in `~/.claude.json`
(replacing `/absolute/workspace` with the workspace path).

For a fresh image, create `~/.claude.json` only when it does not exist (never overwrite it),
then merge the trust key. Run these commands as the user that launches `cao`; the merge
needs `jq`, so install it first as root if the image lacks it (on a Debian-based image:
`apt-get update && apt-get install -y jq`):

```bash
if [ ! -f ~/.claude.json ]; then
  printf '{"hasCompletedOnboarding":true}\n' > ~/.claude.json
  chmod 600 ~/.claude.json
fi

jq --arg d "/absolute/workspace" \
  '.projects[$d].hasTrustDialogAccepted = true' ~/.claude.json > ~/.claude.json.tmp \
  && chmod 600 ~/.claude.json.tmp && mv ~/.claude.json.tmp ~/.claude.json
```

Trust only the workspace you will run. The source warns that trusting `$HOME` trusts every
folder under it, so this page recommends pre-trusting the workspace path instead
(`examples/deploy/ec2/AGENT-SETUP.md`, step 8c).

**Login.** Onboarding and trust do not sign you in. Log in with `claude auth login` or the
account login in [Claude Code](claude-code.md), then check:

```bash
claude auth status --json | python3 -c 'import json, sys; d = json.load(sys.stdin); print("loggedIn:", d.get("loggedIn"), "authMethod:", d.get("authMethod"))'
```

Expect `loggedIn: True` and an `authMethod` other than `none`; see
[Set up a provider](setup/providers.md#claude-code-claude_code) for login options and
Bedrock variables. Keep tokens out of image layers.

## Codex (`codex`)

**Login.** Without a login, Codex leaves its first-run sign-in menu on screen; CAO cannot
answer it and reports `waiting_user_answer`. That live pane (OAuth device code or API-key
paste) is attachable through the Web UI and PTY WebSocket, so enable control-plane
authentication before you launch Codex without a login ([Codex CLI](codex-cli.md), security note).

Pre-seed the login in the container user's home before launch, not in a pane attached
through the Web UI. Run **one** of the login commands, then check the result:

```bash
# choose one:
codex login --device-auth    # no browser; prints a code to enter elsewhere
codex login --with-api-key   # reads the key from stdin

codex login status           # exit 0 and a line that is not "Not logged in"
```

Login files are credentials; do not bake them into a shared layer. See
[Set up a provider](setup/providers.md#codex-codex).

**Workspace trust.** Current CAO auto-dismisses Codex workspace-trust and update dialogs at
startup (`CodexProvider._handle_trust_prompt` in `src/cli_agent_orchestrator/providers/codex.py`),
so normally no seed is needed. If an older build still shows the trust dialog, or you want
Codex to trust the folder first, pre-seed Codex's own `~/.codex/config.toml` with the absolute path:

```toml
[projects."/absolute/workspace"]
trust_level = "trusted"
```

Replace `/absolute/workspace` with the folder to trust. This is the workaround from
[#152](https://github.com/awslabs/cli-agent-orchestrator/issues/152).
Add the table to an existing `~/.codex/config.toml` (merge) rather than replacing the file.

## Kiro CLI (`kiro_cli`)

**Login.** Kiro sign-in is interactive. With a person at a terminal in the container:

```bash
kiro-cli login    # --help lists --license (free or pro), --identity-provider, --region and --social
kiro-cli whoami   # exit 0 and a logged-in line; "Not logged in" (exit 1) means not done
```

CAO drives Kiro's interactive chat TUI. CAO's `pr-review` workflow runs that TUI with
`KIRO_API_KEY` set (`.github/pr-review/README.md`), but Kiro documents `KIRO_API_KEY`
only for `kiro-cli chat --no-interactive` and recommends browser sign-in for interactive
sessions, as quoted in `examples/deploy/eks/README.md` ("Provider credentials"). That
guide also reports that the credential path does not reach the interactive session CAO
runs in its pods. Use the interactive login above as the default, and test the API-key
path yourself in your setup before relying on it; this repo documents no verified silent
`kiro-cli login` pre-seed.

Persisting the login (e.g. a persistent home volume) is not documented or tested here; the
EKS guide notes that device-flow login needs a human to enter a one-time code, which is not
available to a pod that exists for one task. Do not bake login state or tokens into shared
image layers.

Kiro needs an installed agent file before launch. Install the default v2 agent with
`cao install <name> --provider kiro_cli`; for the v3 preview add `--engine v3`
([Kiro CLI](kiro-cli.md), [provider setup](setup/providers.md#kiro-cli-v2-kiro_cli)).
