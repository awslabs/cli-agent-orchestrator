---
title: "Agent Plugins in CAO: what exists, and a worked example on two agent CLIs"
authors: [plauzy]
date: 2026-12-01
tags: [deep-dive]
description: "What Agent Plugins 1.0.0 is, what CAO has merged for it, and an attempted three-way comparison on one machine of giving two agent CLIs the same skills and MCP server, with its limits."
---

CLI Agent Orchestrator (CAO) is an open-source tool for engineers who run several AI coding CLIs as a team. Every agent CLI has its own plugin format, skills layout, hooks and MCP settings, and each one changes on its own release schedule. Before agents from two vendors can work together, someone has to bridge that gap by hand, and redo it whenever a CLI changes.

I work on CAO because I expect agents from different vendors to check each other and reach answers that no single vendor's agents reach alone. A model grading its own output [rates it too well](https://arxiv.org/abs/2410.21819); while I wrote these posts, reviewers on another model family caught claims the drafting model had stated with confidence.

That needs three things at once: diversity, real CLIs from different vendors; capability, each CLI at full strength with its own login and tools; and standardization, the same skills and MCP servers reaching all of them. CAO supplies the first two. [Agent Plugins 1.0.0](https://agent-plugins.org/specification) is the third: one open package of skills and MCP server settings that every CLI supporting it installs the same way, with [client extensions](https://agent-plugins.org/plugin-authors/client-extensions) for whatever stays vendor-specific. CAO has a [client](https://agent-plugins.org/client-implementers/implement-an-agent-plugins-client) for it, which I wrote. [The companion post](../2026-12-01-mcp-apps-ag-ui-agent-plugins/index.md) tells what went wrong while writing about it; this one is the how-to.

{/* truncate */}

![CAO as the harness between a person and real provider CLIs, with Agent Plugins highlighted among its three protocols](./d2-building-blocks-agent-plugins.svg)
*Where Agent Plugins sits. The diagrams in this post are drawn for it; they are not recordings.*

:::tip[TL;DR]

- What it is: one package of skills and MCP server settings, installed the same way on every agent CLI that supports the format.
- Why it matters: CAO runs real CLIs from different vendors, each at full strength; a package gives supported CLIs the same skills.
- Try it: install CAO's `cao` package from the Claude Code or Codex marketplace, or run `cao plugin add` with `CAO_AGENT_PLUGINS_ENABLED=1`.
- Limits: off by default. CAO checks the files on disk, not that a CLI loaded them. In my one-machine timing test, the CAO route was fastest in none of the four tests.

:::

## Why this matters

### Infrastructure as code, for agents

Before Agent Plugins, CAO could already orchestrate agents across providers: a supervisor and workers on different CLIs, each with its own login. What it lacked was a unit for what those agents know. A package is that unit. It composes skills and MCP servers into one versioned directory you can review, the way an [AWS CDK construct](https://docs.aws.amazon.com/cdk/v2/guide/constructs.html) composes cloud resources into one reusable component. Write a skill once, review it like code, and every agent on every CLI that supports the format starts its next run with it. When a person fixes a mistake, the fix belongs in the package, so every agent that installs it starts with the fix. Two packages I want to build next: a profile plugin that sets up a whole fleet's agent profiles in one install, and an A/B plugin that packages the blind head-to-head behind these posts, so a team can score drafts, prompts or workflows against each other.

### Why an open format on real CLI processes

CAO runs each provider's real CLI with its own login, so a package has to land in the files that CLI reads. The specification defines no marketplace format, so CAO generates one catalog for Claude Code and one for Codex from the same package list.

### What CAO has today

[#584](https://github.com/awslabs/cli-agent-orchestrator/pull/584) (merged 2026-09-20, for issue [#573](https://github.com/awslabs/cli-agent-orchestrator/issues/573)) added `cao plugin add`. Per the documentation, Kiro CLI and OpenCode get a package's MCP servers at install time, Claude Code, Codex and eight more get them at each launch, and Hermes and the `mock_cli` test provider get none. I measured only the Kiro path.

The documentation says [CAO's own packages](#caos-own-packages) install in any client that implements Agent Plugins 1.0.0; support outside Kiro CLI and Claude Code is that client's claim, not something CAO verifies.

### See it run

<video width="100%" controls loop muted playsInline preload="metadata" poster={replayPoster} aria-label="Replay of a captured terminal transcript: CAO 2.5.5 from PyPI validates, installs, lists and removes the cao-agent-plugin-lifecycle package from CAO main 6234f1f5; every command exits 0.">
  <source src={replayMp4} type="video/mp4" />
  Replay of a captured terminal transcript: CAO 2.5.5 from PyPI validates, installs, lists and removes the cao-agent-plugin-lifecycle package from CAO main 6234f1f5; every command exits 0.
</video>

*A replay of a real terminal session (CAO 2.5.5, recorded 2026-11-24): validate, add, list and remove one package. The output is verbatim.*


## What a package is

![One Agent Plugins package goes through cao plugin add into CAO's skill store; from there CAO hands its MCP servers to the provider CLIs that receive them, at install time or at launch depending on the provider](./package-path.svg)
*How one package reaches several CLIs through `cao plugin add`.*

A package is a directory with a required [`plugin.json`](https://agent-plugins.org/plugin-authors/manifest), optional [skills under `skills/`](https://agent-plugins.org/plugin-authors/skills), and an optional [`mcp.json` for MCP servers](https://agent-plugins.org/plugin-authors/mcp-servers). Client-specific data goes in [client extensions](https://agent-plugins.org/plugin-authors/client-extensions), which other clients must ignore; the specification's source is on [GitHub](https://github.com/agentplugins/agent-plugins-spec). The [specification](https://agent-plugins.org/specification) marks version 1.0.0 as Published; its [client checklist](https://agent-plugins.org/client-implementers/conformance) is non-normative, and the project's [conformance suite](https://github.com/agentplugins/agent-plugins-conformance) collects evidence about client support, not whole-client certification.

CAO keeps its own record, not a certification. The conformance table in [`docs/agent-plugins.md`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/agent-plugins.md) has 28 rows for the 21 checklist items: 21 Implemented, 5 Delegated to the provider CLI, 1 Not implemented and 1 Not applicable. The one Not implemented row is skipping a skill that breaks the [Agent Skills](https://agentskills.io/specification) limits.

## CAO's own packages

CAO ships four packages from its own repository, including the skills the fleet that wrote these posts used:

| Package | Skills | Evals |
|---|---|---|
| [`cao`](https://github.com/awslabs/cli-agent-orchestrator/tree/main/agent-plugin/cao): operate a fleet | [`cao-session-management`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao/skills/cao-session-management/SKILL.md), [`cao-supervisor-protocols`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao/skills/cao-supervisor-protocols/SKILL.md), [`cao-worker-protocols`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao/skills/cao-worker-protocols/SKILL.md), [`cao-agent-routing`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao/skills/cao-agent-routing/SKILL.md); plus the `cao-ops` MCP server in [`mcp.json`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao/mcp.json) | none |
| [`cao-contributor`](https://github.com/awslabs/cli-agent-orchestrator/tree/main/agent-plugin/cao-contributor): work on CAO itself | [`cao-contributing`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-contributor/skills/cao-contributing/SKILL.md), [`cao-provider`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-contributor/skills/cao-provider/SKILL.md), [`cao-event-plugin`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-contributor/skills/cao-event-plugin/SKILL.md) | none |
| [`cao-agent-plugin-lifecycle`](https://github.com/awslabs/cli-agent-orchestrator/tree/main/agent-plugin/cao-agent-plugin-lifecycle): make and check packages | [`cao-agent-plugin-creator`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-agent-plugin-lifecycle/skills/cao-agent-plugin-creator/SKILL.md), [`cao-agent-plugin-audit`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-agent-plugin-lifecycle/skills/cao-agent-plugin-audit/SKILL.md) | [creator](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-agent-plugin-lifecycle/skills/cao-agent-plugin-creator/evals/evals.json), [audit](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-agent-plugin-lifecycle/skills/cao-agent-plugin-audit/evals/evals.json) |
| [`cao-ag-ui-builder`](https://github.com/awslabs/cli-agent-orchestrator/tree/main/agent-plugin/cao-ag-ui-builder): build [AG-UI](https://docs.ag-ui.com) views on CAO | [`agui-author`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-ag-ui-builder/skills/agui-author/SKILL.md) | [agui-author](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-ag-ui-builder/skills/agui-author/evals/evals.json) |

CAO tests the install path on itself: the CI job "Agent Plugins dog-food (shift-left recording)" ([`ci.yml`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/.github/workflows/ci.yml)) installs the `cao` package through CAO's own commands, asserts each step, and records only when every assertion passes.

![CAO installing its own cao package through its own cao plugin commands, asserting each step](https://raw.githubusercontent.com/awslabs/cli-agent-orchestrator/main/docs/media/agent-plugins-dogfood-demo.gif)
*The dog-food recording committed on `main` ([`docs/media/agent-plugins-dogfood-demo.gif`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/media/agent-plugins-dogfood-demo.gif)), as described in [`docs/agent-plugins.md`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/agent-plugins.md); CI re-runs the recorder and uploads an artifact without updating this file.*

## Install one package first

### Route 1: a client's own marketplace

Commands as given in [`docs/agent-plugins.md`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/agent-plugins.md): these commands install the `cao` operator package; the catalog lists `cao-contributor`, `cao-agent-plugin-lifecycle` and `cao-ag-ui-builder` separately. The `cao` package needs `uv` on PATH (its MCP server launches through `uvx`) and a running `cao-server` at `http://127.0.0.1:9889`. If the CAO API has authentication enabled, the client that launches the package must also export `CAO_AUTH_LOCAL_TOKEN`; with authentication off, no variable is needed. Installing needs no CAO install; using the operator tools does.

In Claude Code, type these at its prompt (they are slash commands, not shell commands; updated 2026-12-03: I ran them with Claude Code 2.1.335, and the install asks for a scope; I chose user scope):

```text
/plugin marketplace add awslabs/cli-agent-orchestrator
/plugin install cao@cli-agent-orchestrator
```

For Codex, in a shell:

```bash
codex plugin marketplace add awslabs/cli-agent-orchestrator
codex plugin add cao@cli-agent-orchestrator
```

### Route 2: through CAO, the route measured in the worked example

These commands install `cao-agent-plugin-lifecycle`. `add` projects each package skill into CAO's skill store, by symlink or copy. This package's two skills also ship as CAO built-ins, which `cao init` and every `cao-server` start copy into the skill store, and a skill already there wins. After either has run, `add` reports both skills `SKIPPED` and `list` shows them not projected.

1. Install CAO: `uv tool install 'cli-agent-orchestrator[agui]==2.5.5'`.
2. Clone CAO and give it a new, empty home, so that `add` projects both skills. Then validate, add and list with the gate on:

```bash
git clone https://github.com/awslabs/cli-agent-orchestrator.git && cd cli-agent-orchestrator
export CAO_HOME_DIR="$(mktemp -d)"
env CAO_AGENT_PLUGINS_ENABLED=1 cao plugin validate agent-plugin/cao-agent-plugin-lifecycle
env CAO_AGENT_PLUGINS_ENABLED=1 cao plugin add agent-plugin/cao-agent-plugin-lifecycle
env CAO_AGENT_PLUGINS_ENABLED=1 cao plugin list
```

3. Remove the package when you are done. If a live session uses one of its skills, `remove` lists it and asks before removing:

```bash
env CAO_AGENT_PLUGINS_ENABLED=1 cao plugin remove cao-agent-plugin-lifecycle
```

What I saw on macOS arm64 on 2026-11-29 (author-reported), with CAO 2.5.5 and every home and config directory pointed at a temporary folder, so no command could reach a real CAO server: without the gate, `validate` refused. With it, `validate` reported the package loadable with two skills, `add` projected both, `list` showed version 2.5.5, and `remove` (run with `--yes`; with no live session it does not prompt) exited 0 but logged a traceback on the empty database. After `cao init`, `add` reported both skills `SKIPPED`.


## Limits and security

- An MCP server in a package is either a local server, run as a subprocess, which is third-party code on your machine, or a remote HTTP endpoint, which is a third-party service that receives your requests; assess both.
- CAO implements no trust model, signing or provenance check for plugins. Specification 1.0.0 calls `env` (9.2) and `headers` (7.2.1) values "visible package data", says plugins MUST NOT embed credentials or other secrets there, and defines no "portable credential-reference fields" (7.2.1).
- `cao plugin validate` checks the manifest and MCP files against schema bytes pinned in the repository, without using the network; each skill's whole tree, for escaping symlinks; and each MCP server entry on its own. It reports the four Agent Skills limits only as warnings and still loads the skill.
- It does not show that a CLI loaded a skill or that an MCP server started; the conformance table marks starting and connecting as Delegated to the provider CLI. A component type CAO does not read is ignored, and one invalid skill or MCP entry is skipped with a finding while its siblings still load.
- Installing a plugin configures its MCP servers into managed profiles but does not add their tools to an `allowedTools` list that did not name them, though a profile with `"*"` or a matching `@` glob grants them anyway.
- If you use one CLI on one machine, a package gives you little over copying the skills by hand.

## A worked example

These measurements are author-reported, from one run on my machine on 2026-12-01 (UTC). The package is CAO's own public `cao` package (4 skills and the `cao-ops` MCP server) at `main` c9f2d25b, so anyone can test the same package. Both CLIs, Claude Code 2.1.333 and Kiro CLI 3.8.0, got it three ways. By median time, the CAO route was the fastest in none of the four tests (fresh install, update, remove and conflict). Per CAO's documentation, Claude Code gets a package's skills injected into its prompt and its MCP servers at launch, not as files on disk; no session was launched, so that result is untested.

### Setup

Arm a follows each CLI's documented steps: [skills](https://code.claude.com/docs/en/skills) and [MCP](https://code.claude.com/docs/en/mcp) for Claude Code, and [skills](https://kiro.dev/docs/skills.md) and [MCP configuration](https://kiro.dev/docs/mcp/configuration.md) for Kiro. Kiro's `mcp add` needs a login, so arm a edits Kiro's `mcp.json` file, as its documentation describes. Arm b is an 18-line shell script that installs or removes the whole package. Arm c is `cao plugin add` and then `cao install developer --provider kiro_cli`, with `CAO_AGENT_PLUGINS_ENABLED=1`.

The legs were a fresh install, an update to one skill, a remove, and a conflict leg where the CLIs already held a local skill with a package skill's name, an MCP entry pinned to 2.5.4 and a hand-written Kiro agent. Each arm ran three times per leg in rotated order (a b c c b a b a c), with CAO 2.5.5 and uv 0.13.9, on one macOS machine (Apple M5, 10 cores) whose one-minute load average was 11.4 to 14.2 at the start of each leg. The CLIs were real binaries with no login. Every run used temporary home, config and CAO directories, and the real installs that the script fingerprints were identical before and after. The script is public: [`bench.sh`](https://github.com/awslabs/cli-agent-orchestrator/tree/main/examples/integrations/agent-plugins/agent-plugins-bench), sha256 starting `e258acff5f52`.

### Results

| Leg | Arm | Median ms (min–max) | Commands | Failed | Files added/modified/removed | Claude Code matches | Kiro matches |
|---|---|---|---|---|---|---|---|
| fresh | a | 277 (226–285) | 4 | 0 | 11/0/0 | 3/3 | 3/3 |
| fresh | b | 537 (471–568) | 1 | 0 | 11/0/0 | 3/3 | 3/3 |
| fresh | c | 441 (310–525) | 2 | 0 | 22/0/0 | 0/3 | 3/3 |
| update | a | 10 (9–17) | 2 | 0 | 0/2/0 | 3/3 | 3/3 |
| update | b | 533 (484–925) | 1 | 0 | 0/2/0 | 3/3 | 3/3 |
| update | c | 186 (182–939) | 1 | 0 | 0/3/0 | 0/3 | 3/3 |
| remove | a | 253 (243–253) | 4 | 0 | 0/2/8 | 3/3 | 3/3 |
| remove | b | 258 (239–278) | 1 | 0 | 0/2/8 | 3/3 | 3/3 |
| remove | c | 457 (405–477) | 1 | 0 | 0/2/16 | 3/3 | 3/3 |
| conflict | a | 307 (209–316) | 4 | 1 | 6/3/0 | 0/3 | 0/3 |
| conflict | b | 533 (462–585) | 1 | 0 | 6/4/2 | 3/3 | 3/3 |
| conflict | c | 369 (320–415) | 2 | 1 | 17/0/0 | 0/3 | 0/3 |

### What the runs showed

- "Matches package" is a content-hash check of the files on disk, not proof that a CLI loaded the skills; on remove, a match means no package skill is left. Kiro's 3 of 3 for arm c comes from the `skill://` glob in the `developer` agent that `cao install` writes.
- The update arms do different work: arm a copies one skill, arm b re-runs the whole install, and arm c runs `cao plugin add --force`.
- In the conflict leg, `cao plugin add` exited 0 and skipped the colliding skill (`projection.preexisting_collision`), and `cao install` refused to overwrite the hand-written Kiro agent. Arm a's `claude mcp add` exited 1 and kept the 2.5.4 entry, and its copy overwrote the local skill's `SKILL.md` but left the local skill's other file, so neither CLI matches. Arm b matches because it deletes the local skill, `notes.md` included.
- After remove, arms a and b each left 3 files (MCP settings) and arm c left 6 (the Kiro agent, its copies and lock files).
- An earlier run (CAO 2.5.4, a private 39-skill package, a less busy machine) showed the same arm c results and conflict-leg refusals; its times do not compare.

The marketplace route (Route 1) is a fourth install path; I did not measure it, so it has no row here.

## The record

I build CAO with the Kiro CLI and its spec-driven workflow. For these posts I ran a CAO fleet: Claude Code ran the session and drafted and reviewed, the Antigravity CLI drafted and scored, and Kiro made the commit. I wrote the brief, made the final calls and approved every change.

Issue and pull request states in this post are as of 2026-12-01 and will change.

### What CAO has merged

Eight of the Agent Plugins pull requests, the ones this post follows, are merged:

| PR | Merged | Commit |
|---|---|---|
| [#584](https://github.com/awslabs/cli-agent-orchestrator/pull/584) | 2026-09-20 | 156cf1ed |
| [#1200](https://github.com/awslabs/cli-agent-orchestrator/pull/1200) | 2026-11-04 | 012d7d5e |
| [#1236](https://github.com/awslabs/cli-agent-orchestrator/pull/1236) | 2026-11-06 | cba4f89c |
| [#1253](https://github.com/awslabs/cli-agent-orchestrator/pull/1253) | 2026-11-09 | dd91e8a2 |
| [#1369](https://github.com/awslabs/cli-agent-orchestrator/pull/1369) | 2026-11-17 | 58aea18b |
| [#1392](https://github.com/awslabs/cli-agent-orchestrator/pull/1392) | 2026-11-20 | 40f31ef0 |
| [#1428](https://github.com/awslabs/cli-agent-orchestrator/pull/1428) ([#1409](https://github.com/awslabs/cli-agent-orchestrator/issues/1409)) | 2026-11-20 | 73012bbe |
| [#1454](https://github.com/awslabs/cli-agent-orchestrator/pull/1454) | 2026-11-23 | 73253e38 |

#### Versions, gate and status

Each of the four packages under [`agent-plugin/`](https://github.com/awslabs/cli-agent-orchestrator/tree/main/agent-plugin) declares version 2.5.5 at `main` c9f2d25b and 2.5.3 in v2.5.5 (commit d094b4ba). CAO's v2.5.5 GitHub release was published on 2026-11-24 at 04:47 UTC, and its PyPI files were uploaded that day. [#1392](https://github.com/awslabs/cli-agent-orchestrator/pull/1392) added a test that keeps package versions in step with the release, and the release workflow advances them.

Without `CAO_AGENT_PLUGINS_ENABLED` the `cao plugin` command group errors out and the HTTP routes return 404, and the docs call the surface built but not shipped. At c9f2d25b the `plugin` verb does not appear in `cao --help`. Graduation and required checks are maintainer decisions in issue [#1393](https://github.com/awslabs/cli-agent-orchestrator/issues/1393), which is open; they moved there from [#1244](https://github.com/awslabs/cli-agent-orchestrator/issues/1244), which the CLI error still names.

The documentation says the clients CAO exercises end to end are Kiro CLI and Claude Code. I did not run OpenCode or Codex.

My pull requests to CAO were made with the Kiro CLI; at `main` c9f2d25b, 50 of my 62 commits carry a `Co-authored-by: Kiro Agent` trailer.

import replayMp4 from './agent-plugins-cli-replay-2.5.5.mp4';
import replayPoster from './agent-plugins-cli-replay-2.5.5-poster.jpg';
