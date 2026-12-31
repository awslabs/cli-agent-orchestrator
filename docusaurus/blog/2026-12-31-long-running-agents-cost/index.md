---
title: "What happened when we tried to lower the cost of our long-running agents"
authors: [fanhongy]
tags: [case-study]
description: "Three standing agents made more than half of our agents' cost. What we changed, what an Opus call cost in four periods before and after, and why the drop doesn't prove that our changes caused it."
---

From 22 to 28 December, three of our agents made more than half of our agents' cost, with 39% of the calls. They are the ones we keep running: a lead, a watcher and a dashboard keeper. After a pause, a wake could have to store much of a long conversation again.

We changed five things on 29 and 30 December. This post gives you those changes, the cost per call before and after them, and a list of what the numbers don't prove. You also get three steps to try first.

{/* truncate */}

These are results from our own software factory: a customized conductor mode that
we built on top of CAO. **Installing CAO doesn't give you this setup.** CAO provides
the orchestration. The conductor's rules, the pull request watcher, the dashboard
and the cost count are ours.

:::tip[In short]
After our changes, an Opus call cost about 44% less than in the
week before. With that week as 100, it cost 86 from 29 November to 11 December,
48 in the next ten days, and 56 after our changes. Writes that looked like
storing the conversation again went from about half of our cost to about 3%.
We have only 22 hours of data after the changes.
:::

## What we run

A person sets goals and approves. A lead agent, the conductor, splits the work.
Standing agents watch pull requests and keep a dashboard. Short-lived workers
build, review and test. A separate account publishes after the person's approval.
A person always merges. CAO provides terminals, agent profiles, messages and
scheduled flows. [An earlier post](/blog/2026/12/30/software-factory-trust)
says more about this setup, which runs on one machine.

Claude Code (Opus, Sonnet, Haiku) and Codex run on Amazon Bedrock with
usage-based billing. A subscription bills differently.

## What was expensive

From 22 to 28 December, the three standing agents (lead, watcher, dashboard)
made 54% of the cost with 39% of the calls. Claude's cache kept their long
conversations for five minutes. After a longer pause, a wake could have to write
much of the conversation to the cache again.

## What we changed

- **29 December, 10:53 UTC: a one-hour cache** through Claude Code's own
  setting. CAO added this to main on 31 December, after release 2.8.0.
- **10:54: a fresh start with a handover file** for the watcher and dashboard
  agent. We reset both again on 30 December at 05:53, along with the publishing agent.
- **10:54: wake the dashboard agent only with news.** Our own script. A CAO
  flow can [do the same check](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/flows.md#run-only-when-there-is-news).
- **14:00: a 300,000-token compaction setting** for Claude agents. We set it for
  the lead agent on 30 December at 00:38. CAO's main branch offers this too.
- **30 December, 05:59: a small keep-warm call** for the lead agent after 55
  quiet minutes in the day. Our own script.

## What happened

“After” is 30 December 06:00 to 31 December 04:00 UTC. The base week is 22 to 28 December.

![Cost per Opus call, base week = 100. 29 Nov–11 Dec 86, 12–21 Dec 48, 22–28 Dec 100, after 56. Writes that looked like storing the conversation again contributed 32, 15, 46, and under 1 index point.](./cost-periods.svg)

| Base week = 100, unless in % | 29 Nov–11 Dec | 12–21 Dec | 22–28 Dec | After |
|---|---:|---:|---:|---:|
| One Opus call | 86 | 48 | 100 | 56 |
| One call, all models | 65 | 52 | 100 | 43 |
| One call, standing agents | 112 | 63 | 100 | 27 |
| One call, workers | 31 | 40 | 100 | 61 |
| One call, workers on Opus | 48 | 49 | 100 | 75 |
| 1,000 tokens written, all models | 117 | 79 | 100 | 36 |
| Calls that looked like storing the conversation again | 3.3% | 3.5% | 6.6% | 0.4% |
| Writes that looked like storing the conversation again, share of total cost | 49% | 45% | 52% | 3% |
| Codex, share of calls | 48% | 34% | 17% | 39% |

We flagged calls with more than 20,000 tokens of context when over half was written to
the cache and the context was at least 80% as large as in the previous call. We
compared sizes and counted only the cost of the cache writes on flagged calls.

Standing agents improved against every earlier period. Workers improved only
against the base week. Older records are incomplete, so we start at 29 November.

## What we have not proven

**The cost moved before our changes.**

![Cost per Opus call by UTC day, base-week cost per call = 100. 29 Nov–11 Dec ranged from 60 to 166, 12–21 Dec from 42 to 61, and the base week from 79 to 144. 29 Dec was 107. 30 Dec was 55 for the full day and 31 Dec was 55 for its first four hours.](./cost-days.svg)

Claude Code 2.1.334 lowered the usual summary limit to near 400,000 tokens for
most models with a million-token window at the time. On 12 December, our lead
went from summarizing near 967,000 tokens to near 367,000 on Claude Code
2.1.346. It began using Opus 5.6 on 22 December in the same logged session and
CLI version. Its summaries went back to about 967,000 tokens. Opus 5.6 came
out in a later CLI release. We suspect the old CLI used a different default
for that model. We did not test that.

The lead's cheaper calls account for most of the earlier drop. Workers' observed
summaries stayed near the lower limit. Their Opus calls used longer contexts and cost
twice as much in the base week. They still cost over 50% more than in either
earlier period. We don't know what drove the change in their work or context.

**The time is short.** We compare 22 hours with seven uneven holiday days. Two
standing agents had just started fresh. Their conversations may still grow.
Resampling whole sessions gave a central 95% range of 19% to 56% lower cost
per Opus call. That covers variation across sessions within the two windows.

**We can't say which change did what.** There was no control group, and the
changes came within a day, some within minutes.

**The mix moved.** Codex calls are cheaper, and their share more than doubled.
Cost per call fell 57% across all models. Comparing only Opus 5.6, a call cost
47% less than in the base week. We counted 136 distinct agents across the worker and
publishing roles in the base week and 10 after. The worker cost rows also include
calls we couldn't assign to an agent.

**The daily total proves nothing by itself.** The estimated daily rate fell by
62% after scaling the 22-hour sample to 24 hours. Four of those hours cost more
than an average hour in the base week.

![Total cost by hour after the changes, average base-week hour = 100. Four hours are above 100, the highest 148. Hourly cost was close to zero from 15:00 through 00:59 UTC.](./cost-hours.svg)

**Pull request activity was lower.** We opened 9.7 pull requests a day in the
base week and 7.6 after. We merged 11.0 a day before and 5.5 after. Pull requests
vary in size, and merging waits for people. We saw no sign of more finished work.

**We didn't measure quality.** The lead agent's conversation was summarized 11
times in the 22 hours. After one summary, it told the person that a test run
covered the final commit. The run covered one two commits older, and the agent
that ran the tests noticed. We don't know if more context would have helped.

**The wake check is only half good.** 17 of 36 dashboard wakes found no change.

**Tokens written measure activity.** Longer answers improve that number.

**The cost is our own count.** Our estimate was 0.6% to 1.3% below the AWS bill
when totaled by period for the three earlier periods. We derive prices from the
bill. The bill for the after period was still incomplete. We estimated some
one-hour cache-write prices for Sonnet and Haiku.

## What to try first

1. Give a one-hour cache to agents that wake with a long conversation after 5
   to 60 quiet minutes.
2. Check for news before you wake them.
3. Set a summary limit. Restart long-running agents after an update or a model
   change, and check that the limit still holds.

A one-hour cache costs more to write. It won't help short-lived workers, or
turns less than five minutes or more than an hour apart.

To measure your own, read the token counts in the session files of Claude Code
and Codex. Compare cost per call for one model, and count the calls that look
like storing a long conversation again. Use more than one earlier period.

The settings are on CAO's main branch and in no release yet. On such a build, you can ask
your agent to run `cao setup show lower-cost` and follow it. It asks before each change. The
[guide for people](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/long-running-agents.md)
explains the settings and how to start a fresh conversation safely.

## About the author

Stan Fan (`fanhongy`) is a Solutions Architect at AWS. He works with teams on agentic
systems and developer tooling, with a particular interest in how agents accumulate and reuse
context reliably across sessions, models, and tools, without turning memory into an
unbounded transcript. He runs the setup described in this post, and the numbers come from its own records.
