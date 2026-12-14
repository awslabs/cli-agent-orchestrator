# Agent Plugins install benchmark

`bench.sh` is the script behind the timing table in the blog post
[Agent Plugins in CAO](../../../../docusaurus/blog/2026-12-01-agent-plugins-in-cao/index.md).
It gives Claude Code and Kiro CLI the same Agent Plugins package three ways and times each:

- **Arm a**: each CLI's documented steps (copy the skills, `claude mcp add`, edit Kiro's `mcp.json`). The exact commands are in `arm_lines` in [`arms/lib.sh`](arms/lib.sh).
- **Arm b**: [`arms/b.sh`](arms/b.sh), an 18-line script that installs or removes the whole package.
- **Arm c**: `cao plugin add`, then `cao install developer --provider kiro_cli`.

It runs four legs (fresh install, update of one skill, remove, and a conflict with a local skill, an MCP entry pinned to 2.5.4 and a hand-written Kiro agent), each arm three times per leg in rotated order.

## Run it

From a CAO checkout:

```bash
BENCH_PKG="$PWD/agent-plugin/cao" bash examples/integrations/agent-plugins/agent-plugins-bench/bench.sh
```

It writes `results.md`, `results.jsonl`, `env.md` and a `runs/` directory next to `bench.sh`, and rewrites `SHA256SUMS`. The `.gitignore` here keeps the results out of git.

## What it isolates

Every run sets `HOME`, `CAO_HOME_DIR`, `CLAUDE_CONFIG_DIR`, the XDG directories, `UV_TOOL_DIR`, `UV_TOOL_BIN_DIR` and `TMUX_TMPDIR` under `runs/`, unsets `TMUX` and `TMUX_PANE`, and points `CAO_API_PORT` at port 9, so no command can reach a real CAO server. It checks this before each step. It fingerprints your real Claude Code, Kiro and CAO installs before and after, and if they changed it writes `INTERFERENCE.txt` and exits 3. A `cao` process already running on the machine can trip that check.

The uv cache and uv's Python directory stay shared with your machine.

## Requirements

- macOS: the scripts use `sysctl`, `sw_vers`, `stat -f` and `shasum`.
- bash (3.2 is enough), `jq`, `perl`, `git` and `uv`.
- `claude` and `kiro-cli` on `PATH`. Neither needs a login.
- `cao` 2.5.5 on `PATH`: arm c runs the `cao` it finds there.

It calls no model. It does use the network: it installs `cli-agent-orchestrator[agui]==2.5.5` from PyPI seven times (three with an empty uv cache) to time the install, and `claude mcp list` starts the package's MCP server through `uvx`.

## Limits

- This is a frozen record behind the blog post's timing table. No CI job runs it, and it is not maintained against later CAO releases. The versions are pinned: the CAO install is 2.5.5, and the conflict leg pins the MCP entry to 2.5.4.
- Known gaps, kept so the scripts match the run (sha256 starting `e258acff5f52`) and to be fixed in a follow-up: a new run does not delete an earlier run's `results.md`, `env.md` or `INTERFERENCE.txt`; the fingerprint does not cover `~/.kiro/skills`, which arms a and b write; `BENCH_UV_REPS` is unused; a timed command can read the rest of the command list from stdin (`run_lines` in `arms/lib.sh`); a failed untimed setup step is not checked before timing; `arm_lines` writes the checkout path unescaped into commands that `run_lines` evals, so a path with a double quote, `$` or backtick breaks or changes them; and `set_env` leaves the caller's `CAO_AGENTS_DIR` in effect, so with it exported arm c's `cao install` writes `developer.json` there instead of under `runs/`, and the fingerprint covers only `~/.kiro/agents`.
- "Matches" is a content-hash check of files on disk, not proof that a CLI loaded a skill. Claude Code gets arm c's skills only when CAO launches a session, so arm c shows no Claude Code match.
- `SHA256SUMS` covers `bench.sh` and everything in `arms/`. Adding a file to `arms/` changes it.

See [`docs/agent-plugins.md`](../../../../docs/agent-plugins.md) for the `cao plugin` commands.
