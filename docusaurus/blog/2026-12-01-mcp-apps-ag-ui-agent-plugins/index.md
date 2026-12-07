---
title: "What an agent fleet missed while drafting two CAO posts"
authors: [plauzy]
tags: [deep-dive, mcp]
date: 2026-12-01
description: "A review of two CAO blog drafts found no blockers, but the articles were hard to follow. Here is what I changed about the review and where AG-UI, MCP Apps and Agent Plugins fit."
---

import dashboardMp4 from './ag-ui-operator-dashboard-mock-2.5.5.mp4';
import dashboardPoster from './ag-ui-operator-dashboard-mock-2.5.5-poster.jpg';

I opened the draft in a browser and counted 17 status notes with seven different dates. One paragraph said there was no conformance suite for Agent Plugins. When I went to link the specification, I found [the suite](https://github.com/agentplugins/agent-plugins-conformance). A [review on the pull request](https://github.com/awslabs/cli-agent-orchestrator/pull/1531#issuecomment-7182042443) had found no blockers. It had checked commands and technical claims, but I still couldn't tell what a reader would take away.

The drafts came from a fleet of agents I ran with CLI Agent Orchestrator (CAO), an open-source tool for coordinating coding agents from different providers. I stopped the fleet from committing or pushing and changed the brief: collect the facts once, check the draft against them, then read it without the drafting history. Here is what that changed, and what today's CAO tools can and cannot do for a person in that loop.

{/* truncate */}

## The change that helped

The dates were a clue. Each revision had checked a different part of the draft in isolation. One post counted 50 of my CAO changes, the other 56. Both numbers came from the project, but from different points in its history. Asking for another rewrite had produced more caveats without resolving the difference.

I gave the drafters one facts file. It held the release versions, issue states and run results with their sources. Drafters on two model families wrote from that file. Reviewers checked the claims and read the drafts against the earlier versions. One round preferred the new draft three to zero and still failed it on accuracy. I fixed the claims rather than treating the preference votes as approval.

![A person sets the brief and makes the publishing decision while agents draft and check against shared facts](./d1-crutch-vs-crux.svg)
*This diagram compares the two review setups. It does not show live results.*

The check I would keep is the cold read. Give a reviewer the article without the drafting conversation. Ask what it helps a reader do and where the reader has to guess. A person still decides what is worth publishing. For these posts, Claude Code drafted and reviewed, Antigravity drafted and scored, and Kiro made the commit. I wrote the brief and made the publishing decisions.

## Where CAO's three protocols fit

The fleet that drafted these posts did not use the three protocols below. I wanted to see which parts of the work they could make visible or repeatable. One useful place to start is a real permission prompt.

### AG-UI: answer a permission prompt in the browser

In a separate demo, I asked Claude Code to write a file in a scratch directory. Claude Code stopped at its permission prompt. CAO turned it into an [AG-UI](https://docs.ag-ui.com) interrupt, which the Dojo page displayed as an approval card. I clicked **Approve** in the browser. CAO sent that choice to the CLI, and the agent wrote `approved-by-dojo.txt`.

![A terminal prompt becomes an approval card; CAO sends the browser decision back to the terminal](./prompt-path.svg)
*The approval path. The CLI still owns the permission prompt.*

![A Claude Code permission request appears in the AG-UI Dojo and clears after approval](./approve.gif)
*A recording from the [AG-UI Dojo integration PR](https://github.com/ag-ui-protocol/ag-ui/pull/2216).*

CAO serves two AG-UI streams. The ambient stream shows what the fleet is doing. The run stream collects open interrupts and accepts answers. `RUN_FINISHED` after an answer means CAO ended that interaction; it does not mean the agent finished its task. In the recorded release, the browser could answer Claude Code permission prompts, not question or plan dialogs. With authentication configured, answering needs `cao:write`. Without it, anyone who can reach the local port can answer. Keep the demo on loopback.

### MCP Apps: see the fleet inside an MCP host

[MCP Apps](https://modelcontextprotocol.io/extensions/apps) lets a Model Context Protocol (MCP) host display a view from an MCP server. CAO has views for the fleet, an individual agent, the event stream and the graph. That gives a person somewhere to look for a handoff or a stalled session without switching through terminal panes.

![Fleet dashboard, agent detail and event stream running on fixture data in the CAO test host](./mcp-apps-views-main-6234f1f5.gif)
*These views were built from CAO at `6234f1f5`. The test host used fixture data, not a live fleet.*

<video width="100%" controls loop muted playsInline preload="metadata" poster={dashboardPoster} aria-label="CAO operator dashboard shows an approval injected into a mock CLI terminal.">
  <source src={dashboardMp4} type="video/mp4" />
  CAO operator dashboard shows an approval injected into a mock CLI terminal.
</video>

*This is a different demo: the operator dashboard ran against CAO 2.5.5 with `mock_cli` terminals. It showed a decision delivered to a mock terminal, not a real Claude Code write.*

### Agent Plugins: give the next reviewer the same instructions

Every seat in the writing fleet read the same skills from CAO's skill store. That included [`cao-contributing`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/agent-plugin/cao-contributor/skills/cao-contributing/SKILL.md). No plugin install was needed for those seats. [Agent Plugins](https://agent-plugins.org/specification) is a way to distribute skills and server settings to another client instead of copying them into each setup. The [companion walkthrough](../2026-12-01-agent-plugins-in-cao/index.md) shows where those files land and what happens when an existing skill has the same name.

## Try one part of the loop

Start with the [CAO Dojo walkthrough](https://github.com/awslabs/cli-agent-orchestrator/tree/main/examples/ag-ui/cao-dojo) if you want to see a person answer a real prompt. Use a CAO installation with the `[agui]` extra, tmux and a signed-in Claude Code. The walkthrough uses a temporary CAO home and a loopback port. Approve once and look for `approved-by-dojo.txt` in the agent's working directory. Try again with a fresh directory and reject; the file should not appear.

I ran the approval example on December 1, 2026 with CAO 2.5.5 and Claude Code 2.1.334. That release reported `claude-code:unknown_prompt` even though the answer reached the CLI. [PR #1515](https://github.com/awslabs/cli-agent-orchestrator/pull/1515) fixed the reason on `main`. If you want to see the fleet in an MCP host instead, follow the [MCP Apps setup](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/mcp-apps.md). The 2.5.5 wheel did not contain the built views; the examples above used a checkout.

For your next review, start with the part we missed: hand someone the rendered page without the draft history and ask what they learned. If they point to a gap, fix the page before adding another round of fact checks.

## About the author

[Pat Lauer](https://github.com/plauzy) contributed CAO's Agent Plugins client and worked on its AG-UI and MCP Apps integrations.
