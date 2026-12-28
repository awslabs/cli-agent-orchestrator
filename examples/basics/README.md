# Basics

Small examples, one CAO idea each. Start here if you are new to CAO.

| Example | Shows | Needs |
|---------|-------|-------|
| [`codex-basic/`](codex-basic/README.md) | A developer, reviewer and documenter on the Codex CLI | Codex CLI, OpenAI key |
| [`assign/`](assign/README.md) | `assign` (parallel) and `handoff` (in order) in one run | Any provider CLI |
| [`worktree/`](worktree/README.md) | Parallel workers, each in its own Git worktree | `git`, `tmux` |
| [`cross-provider/`](cross-provider/README.md) | A supervisor on one provider, workers on others | Two or more provider CLIs |
| [`model-mix/`](model-mix/README.md) | The same roles on different models (Sonnet, Opus, Kimi) | Claude Code, Kimi CLI |
| [`tool-restrictions/`](tool-restrictions/README.md) | What each role may run, and custom limits | Any provider CLI |
| [`skills/`](skills/README.md) | Install, find and use a reusable skill | Any provider CLI |
| [`comprehension-gate/`](comprehension-gate/README.md) | A coach helps you understand a slice after its first review | Claude Code |
| [`headless-ci/`](headless-ci/README.md) | One agent in CI: no prompts, a timeout, an exit code | Any provider CLI |
| [`workflow/`](workflow/README.md) | A Python `cao workflow` with parameters and a gate | Any provider CLI |
| [`scheduled-flow/`](scheduled-flow/README.md) | A cron-scheduled prompt with `cao schedule` | Any provider CLI |

Next: [`integrations/`](../integrations/README.md) connects CAO to outside
services.
