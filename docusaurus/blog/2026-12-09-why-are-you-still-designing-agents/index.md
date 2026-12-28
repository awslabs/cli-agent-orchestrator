---
title: "Why are you still designing agents?"
authors: [fanhongy]
tags: [deep-dive, case-study]
description: "My conductor created 52 short-lived agents in about three hours, and I designed none of them. Why I stopped writing agents, and how CAO's ephemeral agents let the conductor do it inside limits I set."
---

I had a folder of agent profiles: a reviewer, a fixer, a "careful" reviewer, a fixer that was allowed to push. Each one had its own tool list, its own model, its own prompt I'd tuned by hand. Every new kind of job meant a new profile, or another flag on an old one.

On 9 December, in about three hours, my conductor created 52 agents. Builders, fixers, reviewers, re-reviewers, publishers, an analyst, an architect, the writer helping with this post. I designed none of them. Each one was written for a single job, launched once, and is meant to be gone when that job is done.

That feature is called **ephemeral agents** in [CAO](https://github.com/awslabs/cli-agent-orchestrator), the open-source CLI agent orchestrator. It's experimental and off by default, and I'll say exactly what that means at the end. But I think the idea behind it matters more than the feature, so let's start there.

{/* truncate */}

## Agents are losing their shine

A year ago an AI agent felt like magic. Now a lot of people I talk to sound tired of them, and I think I know why. Somewhere along the way we became two things we didn't sign up for: **agent designers** and **agent babysitters**.

We design agents the way we'd hire employees. Pick a role, write a job description, hand over the keys it might need someday, and keep it around. The reviewer you set up in September is still the reviewer in December. Its tool list only grows, because removing a tool breaks some job it did once. Its prompt collects one more rule after every mistake.

Then we babysit it, because an agent that can do a lot of things, for as long as it likes, is an agent you have to watch.

Both chores have the same root. We treat agents as **employees** when they should be **processes**. A process doesn't have a career. You start it with what it needs, it does one thing, and it exits. Nobody gets attached to a process, and nobody writes its job description by hand.

## Who decides what agent a job needs

Here's the question that changed my setup: if I'm not the one doing the job, why am I the one designing the worker?

I already talk to only one agent, the conductor. (I wrote about that setup in [Running my coding work as a dark factory on CAO](https://awslabs.github.io/cli-agent-orchestrator/blog/2026/11/09/dark-factory-with-cao).) The conductor reads the pull request, the review and the failing test. It knows this job needs a shell but not the network, and that this reviewer should read but never write. It knows far more about the job, right then, than I knew when I wrote a generic "reviewer" profile weeks ago.

So the conductor writes the agent. In CAO that's one MCP tool, `create_ephemeral_agent`. The conductor gives it:

- a **purpose**, like `review_auth_module`, which becomes part of the agent's name;
- a **brief**: the job, the exact starting commit, the checks that must pass, and the one line to send back;
- the **tools** this job needs, and nothing else;
- a **model tier** and an **effort**, or `auto` (more on that below).

Then it launches the agent with CAO's usual `assign` or `handoff`, the same calls it would use for any other agent. I don't install a profile, and there's nothing left to maintain afterwards.

## You trust an agent by what it can't do

"Let the conductor write agents" sounds like the opposite of safe. An agent writing agents is how you get the sprawl you were trying to escape. This is where the design does the work, because the limits are set by me, not by the conductor:

- **A subset of the conductor's own tools.** An ephemeral agent's tools come from a short list (read files, list files, write files, run a shell, fetch from the web), and only from what the conductor itself is allowed. With no tools named, it gets read and list only. Every ephemeral agent also gets CAO's own MCP server, which is how it reports back.
- **One launch per agent.** Each name launches once. You can't save it and reuse it next week. Next week's job gets its own agent.
- **No children.** An ephemeral agent can't create ephemeral agents. It can't delegate through CAO either, unless I turn that on.
- **No side quests.** On Claude Code, an ephemeral agent never gets Claude Code's own subagents, its `Monitor` watcher, its native skills, or a dialog that waits for a person. It's a one-shot worker: the end of its turn is its answer. If it has a question, it asks the conductor.
- **A checked brief.** The brief has a size limit and is checked for secrets before anything is written to disk.

That's the shift for me. With an employee-style agent, I trust it because I wrote a careful prompt. With a process-style agent, I trust it because of what it **can't** do, and because it's only around for one job.

CAO is honest about where those limits are enforced. On Claude Code (and Kiro) the tool list is **hard**: the CLI refuses tools outside it. On Codex it's **advisory**: Codex is told the list but not stopped. And none of this is an operating-system boundary. An ephemeral agent runs as the same user I do, so one with a shell or write access can call CAO's HTTP API or edit `settings.json`. CAO's create, launch and delegation rules hold only through its MCP tools; a shell can call the HTTP API directly. The docs have a plain [honesty statement](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/ephemeral-agents.md#honesty-statement) listing what is and isn't promised. I'd rather know that than guess.

## Sized to the job

An employee gets one salary. A process should get exactly the resources its job needs.

Each ephemeral agent can get a **model tier** (`small`, `medium` or `large`) and an **effort** (`low`, `medium` or `high`). The conductor can name them. If it doesn't, the defaults come from my settings (`default_tier` and `default_effort`); with none set, the CLI's own default runs. A final re-review before I'm asked to approve? Large model, high effort. A one-line comment post? There's no reason to pay for large.

Or the conductor can say `auto`, and a **decider** sizes the agent at launch. As the operator, I set the floor and the ceiling. The decider's answer is capped inside them. If it's unsure, slow, or answers something outside the set, the agent runs on my default instead. The decider sees the task, the purpose and the conductor's short description, but never the brief. And it never chooses the tools, or whether an agent gets created at all.

To be honest about my own setup: my bounds are set (small to large, low to high), but the decider is still **off**. My conductor names sizes itself (its reviewers run large with high effort), and the jobs it marks `auto` run on my default, medium. With a decider installed (CAO's built-in one always falls back for ephemeral agents), you can turn it on in shadow mode first, where it records what it would have picked without applying it. That's my next step.

## Let it go

The last part of the process model is the exit.

A created agent that never launches expires after 15 minutes by default. A sweep runs when CAO's server starts and then every five minutes. It collects expired agents, agents whose creator is gone, and agents whose terminal disappeared, and deletes their files. What stays is an **audit record** of each agent: what was asked for, and what it launched with. It's kept for 14 days by default.

A worker launched with `handoff` is removed when it succeeds; otherwise, like one launched with `assign`, it stays by default until the conductor deletes its terminal, because the sweep never touches a launched agent whose terminal still exists. I can still answer "what exactly ran yesterday, with which tools?" a week later.

## The numbers

About three hours on 9 December (UTC), all from my conductor's own log:

| Role | Agents |
| --- | ---: |
| Publisher (pushes or posts, after my tap or a standing OK) | 13 |
| Fixer | 12 |
| Independent reviewer | 8 |
| Builder | 7 |
| Re-reviewer | 6 |
| Writer | 2 |
| Analyst | 1 |
| Architect | 1 |
| Other (a researcher, a scoping job) | 2 |
| **Total** | **52** |

Every one of them was written by the conductor for one job. I designed none of them.

One pull request shows the pattern best. A change to CAO's Web UI went through **eight fresh agents**: one rebuilt the change on a fresh branch from main, an independent reviewer reviewed it, a fixer fixed what the review found, a re-reviewer checked the fix, a second fixer tidied the nits, two publishers pushed the branch and opened the pull request (each only after I tapped "yes" on my phone), and a third fixer picked up the next round. The reviewers ran on Claude Code with a large model and high effort. The fixers ran on Codex. No agent reviewed its own work, because no agent lived long enough to have "its own" work.

![You set the limits once. The conductor writes one agent per job, launches it once, checks its answer, and then a handoff worker is removed on success, an assign worker when the conductor deletes its terminal; an audit record stays](./ephemeral-lifecycle.svg)

The publishers deserve a note. The rule that nothing reaches GitHub without my yes belongs to my setup, not to CAO. Usually that's a tap on my phone; for routine fix pushes and merging main into my own pull requests, it's a standing OK I gave in advance (3 of the 13 publishers). On its own, any ephemeral agent with a shell, and every Codex one, could push with whatever GitHub credentials its user holds. So my agents only get a read-only GitHub login, and a separate account that can't act without my yes does the writing. Ephemeral agents just make the rule easy to keep: the publisher exists for one push, after one yes.

## Where it stands

Ephemeral agents are **experimental**, and `ephemeral.enabled` defaults to false. The docs say to keep it off outside testing until two pieces of work ship:

- **Cleaning up leftovers ([#1079](https://github.com/awslabs/cli-agent-orchestrator/issues/1079)).** When an agent is created but never launched, or its terminal dies, CAO should remove what it left behind. Part of this has shipped: the sweep, an optional cap on how many live agents one session can hold, and pruning old audit records. The rest hasn't, and the defaults may still change.
- **Refusing creation from workflow steps ([#1080](https://github.com/awslabs/cli-agent-orchestrator/issues/1080)).** An automated workflow step that tries to create an ephemeral agent should be refused. Today it isn't.

Other parts are marked provisional too: the effort floor and `auto` effort, letting a decider pick the provider, and the "advisory" label for Codex. I run it most days, on my own machine, as one user, with publishing behind my yes. That's a test setup, and I treat it like one.

If you want to try it, the [ephemeral-agents docs](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/ephemeral-agents.md) have every setting. There's also a [setup runbook](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/ephemeral-agents-agent-setup.md) written for an agent to follow, so your own agent can walk you through it, warnings included.

## Stop hiring, start running

I don't think agents are losing their appeal because they got worse. I think we got tired of running them like a staff: hiring, training, supervising, never letting anyone go.

Treat them like processes instead. Give the job to the agent that knows the job. Keep for yourself the one part that should stay human, which is deciding the limits.

You set the limits. The conductor starts one agent per job and lets it exit.

## Links

- [CAO on GitHub](https://github.com/awslabs/cli-agent-orchestrator)
- [Ephemeral agents docs](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/ephemeral-agents.md), including the honesty statement
- [Setup runbook for an agent](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/ephemeral-agents-agent-setup.md)
- [Running my coding work as a dark factory on CAO](https://awslabs.github.io/cli-agent-orchestrator/blog/2026/11/09/dark-factory-with-cao): the conductor setup behind these numbers

## About the author

Stan Fan (`fanhongy`) is a Solutions Architect at AWS. He works with teams on agentic
systems and developer tooling, with a particular interest in how agents accumulate and reuse
context reliably across sessions, models, and tools, without turning memory into an
unbounded transcript. He runs the conductor setup described in this post, and he opened CAO's follow-up issues for ephemeral agents (#1079, #1080).
