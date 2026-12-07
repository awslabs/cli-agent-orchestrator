---
title: "One Agent Plugin, two coding CLIs: what CAO installs"
authors: [plauzy]
date: 2026-12-01
tags: [deep-dive]
description: "Install a package with CAO, see where its skills and MCP settings go, and find out what happened when a local skill had the same name."
---

import replayMp4 from './agent-plugins-cli-replay-2.5.5.mp4';
import replayPoster from './agent-plugins-cli-replay-2.5.5-poster.jpg';

I tried to give Claude Code and Kiro CLI the same four skills and the same tool server. The fresh install went through. Then I tried it with a local skill that already had the same name. The manual copy overwrote its `SKILL.md` but left another local file beside it. CLI Agent Orchestrator (CAO) reported the collision and left the local skill alone.

CAO runs coding agents from different providers. If you maintain skills for a fleet like that, [Agent Plugins 1.0.0](https://agent-plugins.org/specification) gives you one versioned package to review. Here is how to install one, see what CAO put on disk, and tell what still needs a check in the CLI.

{/* truncate */}

## What a package is

Open the package directory. [`plugin.json`](https://agent-plugins.org/plugin-authors/manifest) names the package and its version. The optional `skills/` directory contains instructions agents can load to perform a task. The optional `mcp.json` tells a client how to connect to [Model Context Protocol (MCP)](https://modelcontextprotocol.io) servers, which provide tools. A package can also have [client extensions](https://agent-plugins.org/plugin-authors/client-extensions) for settings that don't transfer between clients.

The format is shared, but delivery depends on the CLI. `cao plugin add` makes the skills available in CAO's skill store. CAO writes package MCP settings into a Kiro agent when you install the agent profile. For Claude Code, CAO supplies those settings at launch. The [Agent Plugins reference](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/agent-plugins.md) lists delivery and conformance by provider. The [project's conformance suite](https://github.com/agentplugins/agent-plugins-conformance) is not a certification that every client behaves the same way.

![A package enters the CAO skill store; settings reach provider CLIs at install or launch](./package-path.svg)
*The route through CAO. The diagram shows how settings reach the CLI, not what the CLI does with them.*

## Install one package first

### Try a local package with CAO

The [`cao-agent-plugin-lifecycle` package](https://github.com/awslabs/cli-agent-orchestrator/tree/main/agent-plugin/cao-agent-plugin-lifecycle) has two skills for writing and checking packages. You need Git and [uv](https://docs.astral.sh/uv/), but no agent login.

Use a scratch CAO home and a virtual environment, so you don't replace an existing CAO installation. `cao init` and `cao-server` already copy these two skills into the store. In an initialized home, `add` keeps the existing copies and reports both as `SKIPPED`.

In a new shell:

```bash
export CAO_HOME_DIR="$(mktemp -d)"
uv venv --python 3.12 "$CAO_HOME_DIR/venv"
uv pip install --python "$CAO_HOME_DIR/venv/bin/python" 'cli-agent-orchestrator[agui]==2.5.5'
export PATH="$CAO_HOME_DIR/venv/bin:$PATH"

git clone https://github.com/awslabs/cli-agent-orchestrator.git
cd cli-agent-orchestrator
git switch --detach 6234f1f5a91092f582425047f192a9106ea039d9
export CAO_AGENT_PLUGINS_ENABLED=1
cao plugin validate agent-plugin/cao-agent-plugin-lifecycle
cao plugin add agent-plugin/cao-agent-plugin-lifecycle
cao plugin list
```

The feature is off unless you set `CAO_AGENT_PLUGINS_ENABLED`. With the flag on and an empty store, expect `validate` to report two loadable skills, `add` to link or copy both into the store, and `list` to show the installed package. When you're done, remove it:

```bash
cao plugin remove cao-agent-plugin-lifecycle
```

In a 2.5.5 run on macOS arm64, `remove --yes` exited 0 but logged a traceback from the empty database. In a working home, if a live session uses a package skill, `remove` lists the session and asks before removing it. After the experiment, remove the scratch directory you created and close the shell.

<video width="100%" controls loop muted playsInline preload="metadata" poster={replayPoster} aria-label="Terminal replay: CAO 2.5.5 validates, adds, lists and removes the lifecycle package.">
  <source src={replayMp4} type="video/mp4" />
  Terminal replay: CAO 2.5.5 validates, adds, lists and removes the lifecycle package.
</video>

*A replay of the terminal output from November 24, 2026: CAO 2.5.5 from PyPI and the package at `6234f1f5`. The replay does not start an agent.*

### Install from a CLI's marketplace instead

If you already work in Claude Code or Codex and want CAO's operator tools, install the [`cao` package](https://github.com/awslabs/cli-agent-orchestrator/tree/main/agent-plugin/cao) from the client's marketplace. You do not need CAO to install it. To use its tools, you need `uv` on your path and a running `cao-server` at `http://127.0.0.1:9889`. If the server uses authentication, follow the [package setup](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/agent-plugins.md) to provide `CAO_AUTH_LOCAL_TOKEN` to the client.

At the Claude Code prompt, enter these slash commands. In the December 3 retest with Claude Code 2.1.335, I chose user scope when it asked:

```text
/plugin marketplace add awslabs/cli-agent-orchestrator
/plugin install cao@cli-agent-orchestrator
```

For Codex, run these in a shell:

```bash
codex plugin marketplace add awslabs/cli-agent-orchestrator
codex plugin add cao@cli-agent-orchestrator
```

## Limits and security

`cao plugin validate` checks the package without using the network. It checks the manifest and MCP entries against the pinned schemas, and it checks skill directories for symlinks that escape them. A skill that exceeds an [Agent Skills limit](https://agentskills.io/specification) gets a warning, not a refusal. A valid package does not prove a CLI loaded the skills or connected to a server. If you need that assurance, check a running session separately.

CAO does not check signatures or provenance. Read the package before you install it: a local MCP server runs code on your machine, and a remote one receives requests. The specification treats `env` and `headers` as visible package data. Do not put credentials there. Configuring a server also does not add it to a profile's `allowedTools` list; check whether the list already grants it, including through a wildcard.

## A worked example

For the comparison, I used the `cao` package at `c9f2d25b`, with four skills and the `cao-ops` MCP server. I compared manual setup in both CLIs, a shell script that installed the whole package in both, and CAO's commands. The CAO route ran `cao plugin add` and then `cao install developer --provider kiro_cli` for the fresh install and conflict tests. It used `cao plugin add --force` for the update and `cao plugin remove` for removal.

| Task | Manual (ms) | Shell script (ms) | CAO (ms) |
| --- | ---: | ---: | ---: |
| Fresh install | 277 | 537 | 441 |
| Update one skill | 10 | 533 | 186 |
| Remove | 253 | 258 | 457 |
| Install with conflicts | 307 | 533 | 369 |

These are medians of three runs per route on one busy macOS machine (Apple M5), on December 1, 2026. I used CAO 2.5.5, Claude Code 2.1.333 and Kiro CLI 3.8.0 in scratch homes, without signing in or launching an agent. The routes did different work. The manual update copied one skill; the shell script reinstalled the package. Neither the timings nor the file hashes tell us how long an agent takes to load a package. I did not time the marketplaces. The [benchmark files](https://github.com/awslabs/cli-agent-orchestrator/tree/main/examples/agent-plugins/agent-plugins-bench) show which commands ran.

CAO was not the fastest route in any row. The useful result was what stayed intact. The shell script deleted the old skill directory, including its `notes.md`, before copying the new version. CAO reported `projection.preexisting_collision` and kept the existing skill. The next command then failed because `cao install` would not replace the hand-written Kiro agent. An exit code of 0 from `cao plugin add` did not mean every skill landed in the store.

If you're trying this for a team, start with a package in a scratch home. Check both a fresh install and a name collision before asking anyone to use it on their own setup. [The companion post](../2026-12-01-mcp-apps-ag-ui-agent-plugins/index.md) describes how I used a fleet to draft and check these articles.

## About the author

[Pat Lauer](https://github.com/plauzy) contributed CAO's Agent Plugins client and worked on its AG-UI and MCP Apps integrations.
