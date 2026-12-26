# Basics

Small examples, one CAO idea each. Start here if you are new to CAO.

| Example | Shows | Needs |
|---------|-------|-------|
| [`codex-basic/`](codex-basic/README.md) | A developer, reviewer and documenter on the Codex CLI | Codex CLI, OpenAI key |
| [`assign/`](assign/README.md) | `assign` (parallel) and `handoff` (in order) in one run | Any provider CLI |
| [`worktrees/`](worktrees/README.md) | Isolated Git worktrees per worker with `assign(..., use_worktree=true)` | `git` (optional provider CLI for `--live`) |
| [`cross-provider/`](cross-provider/README.md) | A supervisor on one provider, workers on others | Two or more provider CLIs |
| [`model-mix/`](model-mix/README.md) | The same roles on different models (Sonnet, Opus, Kimi) | Claude Code, Kimi CLI |
| [`tool-restrictions/`](tool-restrictions/README.md) | What each role may run, and custom limits | Any provider CLI |
| [`skills/`](skills/README.md) | Install, find and use a reusable skill | Any provider CLI |
| [`headless-ci/`](headless-ci/README.md) | One agent in CI: no prompts, a timeout, an exit code | Any provider CLI |
| [`workflow/`](workflow/README.md) | A Python `cao workflow` with parameters and a gate | Any provider CLI |
| [`scheduled-flow/`](scheduled-flow/README.md) | A cron-scheduled prompt with `cao schedule` | Any provider CLI |

Next: [`integrations/`](../integrations/README.md) connects CAO to outside
services.
