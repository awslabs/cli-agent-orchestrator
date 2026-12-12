# Model Mix Example

Four worker profiles that run the same roles on different models, so a
supervisor can send easy work to a cheaper model and hard work to a stronger
one.

## What it shows

- The `provider` and `model` keys in a profile's frontmatter pick the CLI and
  the model a worker runs on.
- One team can mix providers (Claude Code and Kimi CLI here) and models
  (Sonnet and Opus).
- A read-only reviewer on a stronger model can judge work done by a cheaper
  one.

## Profiles

| Profile | Provider | Model | Role | Use it for |
|---------|----------|-------|------|------------|
| `dev-sonnet.md` | `claude_code` | `sonnet` | developer | everyday features and tests |
| `dev-kimi.md` | `kimi_cli` | default | developer | features and tests on Kimi |
| `dev-opus.md` | `claude_code` | `opus` | developer | harder implementation and refactors |
| `reviewer-opus.md` | `claude_code` | `opus` | reviewer | an independent, read-only review |

## Needs

- Claude Code, signed in, for the three `claude_code` profiles.
- Kimi CLI, signed in, for `dev-kimi`.

## Run

```bash
# 1. Install the profiles you want
cao install examples/basics/model-mix/dev-sonnet.md
cao install examples/basics/model-mix/dev-opus.md
cao install examples/basics/model-mix/dev-kimi.md
cao install examples/basics/model-mix/reviewer-opus.md
cao install code_supervisor

# 2. Start the server
cao-server

# 3. Launch a supervisor and ask it to hand work to these workers by name,
#    for example: "assign the refactor to dev-opus and the tests to dev-sonnet,
#    then ask reviewer-opus to review both"
cao launch --agents code_supervisor --provider claude_code
```

## Clean up

```bash
cao shutdown --session <session-name>
```

## See also

- [`cross-provider/`](../cross-provider/README.md): a supervisor that sends
  the same task to workers on different providers.
- [`docs/agent-profile.md`](../../../docs/agent-profile.md): every frontmatter
  key, including `provider` and `model`.
