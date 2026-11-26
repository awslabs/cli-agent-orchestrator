---
title: "Agent Plugins in CAO: what exists, and a worked example on two agent CLIs"
authors: [plauzy]
date: 2026-11-29
tags: [deep-dive]
description: "What Agent Plugins 1.0.0 is, what CAO has merged for it, and an attempted three-way comparison on one machine of giving two agent CLIs the same skills and MCP server, with its limits."
---

Directing a team of AI coding assistants is like coaching very bright interns who never read the same memo. A smarter model doesn't fix that; it just misreads the memo more eloquently. Honestly, that part is on me, not the interns: if I hand them a plan I haven't wrestled with myself, I can't tell their best work from confident filler. What helps is writing the playbook myself, once, and handing every assistant the same copy: a process I still think through, with guardrails I can check and results I can measure.

A shared package does that for the instructions (skills) and tool settings, in each assistant that supports it. When I tried it on CAO's own package on 2026-11-29, both its skills were skipped, because CAO's copies were already there (author-reported; Route 2 says why). Tidy, if not the demo I had planned.

For engineers: CLI Agent Orchestrator (CAO) is an open-source tool that runs a team of AI coding CLIs under a supervisor agent. Agent Plugins 1.0.0 is an open, portable package format with a published specification.

I wrote CAO's Agent Plugins client. Below: what CAO has merged, and an attempted three-way comparison on my machine, giving Claude Code and Kiro the same skills and one MCP server. It used a test package, not client work. I drafted this post with the Kiro CLI.

{/* truncate */}

At a glance:

| Question | Answer |
|---|---|
| What does `cao plugin add` do? | It puts one Agent Plugins 1.0.0 package into CAO's skill store and hands its MCP servers to the providers listed in the next section. |
| How is it gated? | Off by default behind `CAO_AGENT_PLUGINS_ENABLED`; graduation is tracked in [#1393](https://github.com/awslabs/cli-agent-orchestrator/issues/1393). |
| What did the measured run show? | Measured (author-reported): by median time, `cao plugin add` (arm c) was fastest on none of the four legs; it wrote nothing for Claude Code, and Claude Code at launch was not tested, so the result covers Kiro only. |
| What are its limits? | "Matches package" is a content-hash check of the files on disk, not proof that either CLI loaded the skills. It is a worked example, not a benchmark, and it does not measure drift itself. The measured numbers have not been independently reproduced. |
| How do I try it? | Use the Claude Code or Codex marketplace, or install and clone CAO and run `cao plugin add` with the gate on. |

## Why this matters

<video width="100%" controls loop muted playsInline preload="metadata" poster={replayPoster} aria-label="Replay of a captured terminal transcript: CAO 2.5.5 from PyPI validates, installs, lists and removes the cao-agent-plugin-lifecycle package from CAO main 6234f1f5; every command exits 0.">
  <source src={replayMp4} type="video/mp4" />
  Replay of a captured terminal transcript: CAO 2.5.5 from PyPI validates, installs, lists and removes the cao-agent-plugin-lifecycle package from CAO main 6234f1f5; every command exits 0.
</video>

*A replay of a captured transcript, recorded on 2026-11-24 (UTC): `cao` 2.5.5 from PyPI, run by its full path from a temporary install with `CAO_AGENT_PLUGINS_ENABLED=1` set, validates, adds, lists and removes the `cao-agent-plugin-lifecycle` package from CAO main 6234f1f5. Output is verbatim; only blank lines are drawn differently. `remove` printed no traceback here; on an empty CAO home it logs one (see Route 2). This is not the measured 2.5.4 run below.*

### What a team on more than one CLI can do now

Issue [#573](https://github.com/awslabs/cli-agent-orchestrator/issues/573) asked CAO to package its ecosystem as portable plugins and to add an install surface. [#584](https://github.com/awslabs/cli-agent-orchestrator/pull/584), merged on 2026-09-20, added both. As of 2026-11-23 (`79aa1a36`), the documentation says MCP servers are written at install time for Kiro CLI and OpenCode and recomputed at launch for Claude Code, Codex and eight more; Hermes and the `mock_cli` test provider get none. I measured the Kiro path only, on my machine (see the worked example below).

### Why an open format on real CLI processes

CAO runs each provider's own CLI as a full process in its own terminal session, with that CLI's native login, so a package has to reach the files that real CLI reads. The specification defines no marketplace format, so CAO's repository carries one catalog file for Claude Code and another for Codex, both generated from the same package list.

### What it unlocks for CAO

Four packages sit under `agent-plugin/`: `cao`, the operator package (four session skills and the `cao-ops` MCP server); `cao-contributor` (contributor skills); `cao-agent-plugin-lifecycle` (plugin authoring and audit skills); and `cao-ag-ui-builder`, which carries the skill agents use to send generative UI to AG-UI clients such as the AG-UI Dojo ([#1116](https://github.com/awslabs/cli-agent-orchestrator/issues/1116)). The documentation says the same directory is installable by any client that implements Agent Plugins 1.0.0, and that support in a client other than Kiro CLI and Claude Code is that client's claim to make, not something CAO verifies. The worked example does not install these four packages; it measures a separate test package.

## What a package is

![One Agent Plugins package goes through cao plugin add into CAO's skill store; from there CAO hands its MCP servers to the provider CLIs that receive them, at install time or at launch depending on the provider](./package-path.svg)
*How one package reaches several CLIs through `cao plugin add`. The diagram is drawn for this post; it is not a recording.*

A package is a directory with a required `plugin.json`, optional skills under `skills/`, and an optional `mcp.json` for MCP servers. The specification (https://agent-plugins.org/specification) marks version 1.0.0 as Published and defines no conformance suite.

CAO keeps its own record: the conformance table in `docs/agent-plugins.md` has 28 rows for the 21 checklist items: 21 are Implemented, 5 are Delegated to the provider CLI, 1 is Not implemented and 1 is Not applicable. The one Not implemented row is skipping a skill that breaks the Agent Skills limits. The table is CAO's own record, not a certification.

## What CAO has merged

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

The first five are the ones the Kiro count below covers.

### Versions, gate and status

As of 2026-11-24, each of the four packages under `agent-plugin/` declares version 2.5.5 at `main` 6234f1f5 and 2.5.3 in v2.5.5 (commit d094b4ba). CAO's v2.5.5 GitHub release was published on 2026-11-24 at 04:47 UTC, and its PyPI files were uploaded that day. [#1392](https://github.com/awslabs/cli-agent-orchestrator/pull/1392) added a test that keeps package versions in step with the release, and the release workflow advances them.

Without `CAO_AGENT_PLUGINS_ENABLED` the `cao plugin` command group errors out and the HTTP routes return 404, and the docs call the surface built but not shipped. At 79aa1a36 the `plugin` verb does not appear in `cao --help`. Graduation and required checks are maintainer decisions in issue [#1393](https://github.com/awslabs/cli-agent-orchestrator/issues/1393), which was still open on 2026-11-25.

The documentation says the clients CAO exercises end to end are Kiro CLI and Claude Code. I did not run OpenCode or Codex.

## Built with Kiro

As of 2026-11-23, 34 commits carry a Kiro co-author trailer, counted over the 35 distinct commits of the five pull requests whose commit lists follow. The one commit without it is a merge by another maintainer, and every commit authored by my GitHub account, plauzy, has it. On main at 79aa1a36, as of the same date, 44 commits carry the Kiro Agent co-author trailer. All 44 are authored by plauzy, and no other author has one. That is 44 of my 56 commits on main.

The trailer is `Co-authored-by: Kiro Agent`, which records credit and not who wrote which line, and I have not checked it against anything else. I made my contributions to CAO with the Kiro CLI. This is how the work was built, not a claim about Kiro's quality or rank. Commit lists:

- [#584](https://github.com/awslabs/cli-agent-orchestrator/pull/584): https://api.github.com/repos/awslabs/cli-agent-orchestrator/pulls/584/commits
- [#1200](https://github.com/awslabs/cli-agent-orchestrator/pull/1200): https://api.github.com/repos/awslabs/cli-agent-orchestrator/pulls/1200/commits
- [#1236](https://github.com/awslabs/cli-agent-orchestrator/pull/1236): https://api.github.com/repos/awslabs/cli-agent-orchestrator/pulls/1236/commits
- [#1253](https://github.com/awslabs/cli-agent-orchestrator/pull/1253): https://api.github.com/repos/awslabs/cli-agent-orchestrator/pulls/1253/commits
- [#1369](https://github.com/awslabs/cli-agent-orchestrator/pull/1369): https://api.github.com/repos/awslabs/cli-agent-orchestrator/pulls/1369/commits

## A worked example

The measurements in this section are author-reported: I took them on my machine, and the raw evidence is not public. The package had 39 skills and 1 MCP server, and both CLIs, Claude Code 2.1.327 and Kiro CLI 3.4.0, got it three ways. By median time, arm c, `cao plugin add`, was the fastest on none of the four legs, and Claude Code at launch was not tested for it, so its result covers Kiro only.

### Setup

Arm a follows each CLI's documented steps: for Claude Code https://code.claude.com/docs/en/skills and https://code.claude.com/docs/en/mcp, and for Kiro https://kiro.dev/docs/skills.md and https://kiro.dev/docs/mcp/configuration.md. Arm b is a 16-line shell script that installs the whole package each time. Arm c is `cao plugin add` with `CAO_AGENT_PLUGINS_ENABLED=1`, and it needs uv.

The legs were a fresh install, an update to one skill, a remove, and a conflict leg where the CLIs already held a local skill of the same name, an MCP entry pinned to an older version and a hand-written Kiro agent. Each arm ran three times per leg in rotated order (a b c c b a b a c), on my one macOS machine, whose one-minute load average was 5.41 to 5.84 at the start of each leg.

CAO was version 2.5.4 at commit 367f53f3, which is untagged and 196 commits after the v2.5.4 tag, and uv was 0.13.6. Both CLIs were real binaries with no login and no mock, and the measurement script's identity was not recorded.

### Results

|Leg|Arm|Median ms (min–max)|Commands|Failed|Files added/modified/removed|Claude Code matches|Kiro matches|
|---|---|---|---|---|---|---|---|
|fresh|a|473 (462–475)|4|0|905/0/0|3/3|3/3|
|fresh|b|750 (711–782)|1|0|904/0/0|3/3|3/3|
|fresh|c|635 (524–1048)|2|0|499/0/0|0/3|3/3|
|update|a|14 (14–16)|2|0|0/2/0|3/3|3/3|
|update|b|678 (673–687)|1|0|0/2/0|3/3|3/3|
|update|c|402 (393–431)|1|0|0/3/0|0/3|3/3|
|remove|a|614 (609–671)|4|0|0/2/902|3/3|3/3|
|remove|b|364 (346–366)|1|0|0/2/902|3/3|3/3|
|remove|c|691 (526–1600)|1|0|1/1/493|3/3|3/3|
|conflict|a|453 (442–475)|4|1|901/4/0|0/3|3/3|
|conflict|b|723 (677–745)|1|0|900/4/0|3/3|3/3|
|conflict|c|575 (569–577)|2|1|494/0/0|0/3|0/3|

### What the runs showed

These observations are also author-reported, from the same runs.

- Arm c wrote nothing for Claude Code (0 of 3 on fresh, update and conflict; 3 of 3 on remove), and Kiro's 3 of 3 (0 of 3 on conflict) holds for one agent reading CAO's store through skill globs, not for every Kiro agent. "Matches package" is a content-hash check of the files on disk, not proof that either CLI loaded the skills.
- The update arms do different work: arm a copies one skill, arm b re-runs the whole install, and arm c runs `cao plugin add --force`, so those timings compare three different operations, and the update leg was not re-run.
- In the conflict leg `cao plugin add` exited 0 while skipping one colliding skill, `cao install` refused to overwrite the hand-written agent, and arm a's MCP add exited 1 and kept the older version while its skill copy silently overwrote the local skill.
- Installing CAO took a median of 5549 ms with a cold cache and 661 ms warm over three runs each, and it is not counted in the legs. Arm c's first repetition was slow on fresh (1048 ms) and remove (1600 ms), probably a cold start that I did not isolate.
- Kiro's `mcp list` needs a login, so its MCP entries were checked in its config file, and in arms a and b Claude Code's own MCP listing showed one MCP server connected. After remove, arm a left 3 files, arm b left 2 and arm c left 7.

A fourth install path is on `main` and in v2.5.5: the repository is installable as a plugin marketplace for Claude Code and Codex. The documentation (`docs/agent-plugins.md`, "Install from the marketplace") says the four packages install with each client's own commands, without cloning anything or enabling `CAO_AGENT_PLUGINS_ENABLED`, and that it was verified against Claude Code 2.1.328 and Codex CLI 0.170.0 from a local checkout. The catalog follows `main` rather than a release tag, so it can describe behavior that has not been released. I did not measure this path, so it has no row or number here.

## Install one package first

### Route 1: a client's own marketplace

Commands as given in `docs/agent-plugins.md`: these commands install the `cao` operator package; the catalog lists `cao-contributor`, `cao-agent-plugin-lifecycle` and `cao-ag-ui-builder` separately. The `cao` package needs `uv` on PATH (its MCP server launches through `uvx`) and a running `cao-server` at `http://127.0.0.1:9889`. Installing needs no CAO install; using the operator tools does.

In Claude Code, type these at its prompt (they are slash commands, not shell commands):

```text
/plugin marketplace add awslabs/cli-agent-orchestrator
/plugin install cao@cli-agent-orchestrator
```

For Codex, in a shell:

```bash
codex plugin marketplace add awslabs/cli-agent-orchestrator
codex plugin add cao@cli-agent-orchestrator
```

### Route 2: through CAO, the route measured above

These commands install one of the four packages, `cao-agent-plugin-lifecycle`. Its two skills also ship as CAO built-ins, which `cao init` and every `cao-server` start copy into the skill store, and a skill already there wins. After either has run, `add` reports both skills `SKIPPED` and `list` shows them not projected. To see them projected, set `CAO_HOME_DIR` to a new empty directory first.

1. Install CAO: `uv tool install 'cli-agent-orchestrator[agui]==2.5.5'`.
2. Clone [awslabs/cli-agent-orchestrator](https://github.com/awslabs/cli-agent-orchestrator) and run the commands below from the repository root, so that `agent-plugin/cao-agent-plugin-lifecycle` resolves.
3. Validate, add and list, with the gate on:

```bash
env CAO_AGENT_PLUGINS_ENABLED=1 cao plugin validate agent-plugin/cao-agent-plugin-lifecycle
env CAO_AGENT_PLUGINS_ENABLED=1 cao plugin add agent-plugin/cao-agent-plugin-lifecycle
env CAO_AGENT_PLUGINS_ENABLED=1 cao plugin list
```

4. Remove the package when you are done. If a live session uses one of its skills, `remove` lists it and asks before removing:

```bash
env CAO_AGENT_PLUGINS_ENABLED=1 cao plugin remove cao-agent-plugin-lifecycle
```

What I saw (author-reported), on 2026-11-29 on macOS arm64: step 1 installed CAO 2.5.5 with uv 0.13.9 and CPython 3.15.2, and `cao --version` printed 2.5.5. I ran the four `cao plugin` commands from a checkout at `main` e4ee75c3, with the home directory, `CAO_HOME_DIR`, the XDG variables and `CLAUDE_CONFIG_DIR` pointed at temporary directories and `CAO_API_PORT` set to 9, so that no command could reach a running CAO server; no terminal was created, and `remove` read the machine's tmux session list. Without the gate, `cao plugin validate` refused and exited 1. With a new empty `CAO_HOME_DIR`:

- `validate` printed `cao-agent-plugin-lifecycle: loadable` with two skills.
- `add` printed that two skills were projected, and `list` showed version 2.5.5.
- `remove`, run with `--yes` against that isolated CAO home, exited 0 but logged a traceback because that home's database was empty.

After `cao init` in a second empty `CAO_HOME_DIR`, `add` exited 0 with both skills `SKIPPED` (`projection.preexisting_collision`).

[#1454](https://github.com/awslabs/cli-agent-orchestrator/pull/1454) (merged 2026-11-23, in v2.5.5) closed [#1244](https://github.com/awslabs/cli-agent-orchestrator/issues/1244): it renamed the event-plugin authoring skill `cao-plugin` to `cao-event-plugin`, and the `cao plugin` verb keeps its name.

## Limits and security

- An MCP server in a package is either a local server, run as a subprocess, which is third-party code on your machine, or a remote HTTP endpoint, which is a third-party service that receives your requests; assess both.
- CAO implements no trust model, signing or provenance check for plugins. Specification 1.0.0 calls `env` (9.2) and `headers` (7.2.1) values "visible package data", says plugins MUST NOT embed credentials or other secrets there, and defines no "portable credential-reference fields" (7.2.1).
- `cao plugin validate` checks the manifest and MCP files against schema bytes pinned in the repository, without using the network; each skill's whole tree, for escaping symlinks; and each MCP server entry on its own. It reports the four Agent Skills limits only as warnings and still loads the skill.
- It does not show that a CLI loaded a skill or that an MCP server started; the conformance table marks starting and connecting as Delegated to the provider CLI. A component type CAO does not read is ignored, and one invalid skill or MCP entry is skipped with a finding while its siblings still load.
- Installing a plugin configures its MCP servers into managed profiles but does not add their tools to an `allowedTools` list that did not name them, though a profile with `"*"` or a matching `@` glob grants them anyway.
- If you use one CLI on one machine, a package gives you little over copying the skills by hand.

import replayMp4 from './agent-plugins-cli-replay-2.5.5.mp4';
import replayPoster from './agent-plugins-cli-replay-2.5.5-poster.jpg';
