---
title: "Automate your software factory, but build the trust first"
authors: [fanhongy]
tags: [case-study, orchestration-patterns]
description: "What I had to build before I could let my coding agents run more by themselves: a publishing key they don't hold, a program that looks for what is missing, and permissions added one at a time. With the numbers, and what still needs me."
---

On 5 December, one of my pull requests had been waiting for 77 hours. Its checks were green. The next step was a review by the project's review bot, and my agents' notes said they were waiting for the bot. But that bot only runs when somebody starts it, and nobody had.

The day before, a second pull request had been red for 13 hours. My watcher saw it and took it for a known flaky test. On my dashboard, six of the seven rows under "waiting on you" were wrong.

I wrote to my lead agent: "automation must be real."

{/* truncate */}

If you already run a few coding agents, you may know this: they build fast, and still things stand still. Two questions come next. How do I make my software factory run more by itself? And how do I trust it enough to let it?

By *software factory* I mean a group of coding agents that turns tasks into reviewed changes. In mine, I talk to one lead agent, the conductor, and it hands the work to others. I described that setup in [Running my coding work as a dark factory on CAO](/blog/2026/11/09/dark-factory-with-cao).

:::tip[In short]
Each step of automation needed a piece of trust first, and trust that was only a written rule didn't hold. Build the trust in small pieces, and let each new automatic step watch before it acts.
:::

## Most of the delay was waiting, not building

*Before you automate anything, find out where your changes stand still.*

An agent then added up the hours that each of my pull requests waited from 28 November to 5 December. Outside review and the time spent on fixes are not in these shares.

- **24%** was a missed step: something should have happened, and nobody noticed.
- **21%** was waiting for me: a tap on my phone, the end of the night, or my laptop.
- **20%** was work standing in line for the conductor.
- **20%** was pauses, most of them ordered by my own setup.
- **5%** was waiting for a free place on the machine.

The rest was small or outside my setup.

## Compare what should be with what is

*A watcher that reacts to news can't see that something is missing.*

My watcher woke an agent when something changed: a new comment, a failed check. That works until one change is missed. After that, nothing wakes anybody.

The repair is a small program that doesn't ask "what is new?" It asks "what should be true now, and is it?" For each of my open pull requests it has a short list:

- If the checks are green, this version (the exact commit) has a review.
- If a check is red, somebody is working on it.
- If a reviewer asked for changes, a fix is on its way.

On each round, the program writes down the gaps it can see, who owns them and how long it has known them. It uses no model.

![A loop. The program reads the real state, compares it with what should be true, and writes down each gap with its owner and its age. If a missing review meets the conditions, it starts. If not, the gap is recorded.](./compare-loop.svg)
*The loop looks for what is missing.*

It has run since 6 December. Since 7 December, a missing review starts by itself if it meets the conditions. Other gaps are only recorded for follow-up. A program that acts on its own needs limits. Mine may start two reviews for each version, four for each pull request, and a fixed number each day.

## The agents don't hold the publishing key

*Most of the later steps rest on this one.*

If an agent can publish, each of its mistakes can become public. A separate publisher gives me one place to enforce the limits.

In my setup, the agents have a GitHub login that can only read. A separate user account on the machine holds the key for writing. An agent that wants to publish hands in a request: this commit, this title, this text. The separate account measures the change itself instead of believing the request. Then one of two things lets it through:

- **A tap on my phone.** The card shows the exact text or version, and my tap is good for that one only.
- **A standing permission.** This is a written record for one kind of action, with limits. One of mine covers fixes to a pull request that is already open, up to 1,500 changed lines.

A stop button takes back an approval that wasn't used yet. Whether the content may be public is still for the person who taps to judge.

![Inside, an agent builds, a second agent looks for faults and a program records the test result. At the door, a request for one exact version needs a tap or a standing permission, and a separate account measures it again and publishes it. Stop takes back a yes that wasn't used yet. Outside, the project checks and a person merges.](./trust-path.svg)
*What a larger change passes before it is public. The agents work in the first part and don't hold the key.*

This took work: about 20 setup steps that I had to run by hand, because the agents have no administrator rights. You can start smaller, with a second user account and a script that asks you "yes or no?". What matters is that your agents can't read that account's key.

## The agent that did the work doesn't judge it

*"It works" from the agent that wrote it is a claim, not a result.*

I use three checks.

**A second agent looks for faults.** It didn't write the change, and its task is to find what is wrong, not to agree. In one period of about 70 hours, all 17 local branches with a written review needed changes. One of them could have deleted a saved note.

**A program writes the test result.** For my own tooling, a script runs the tests and writes the result to a file, together with the exact version it tested. A result for another version doesn't count.

**Planted mistakes test the tests.** An agent that writes both the code and the tests can make the same mistake in both. So a script breaks the code on purpose, one place at a time, and checks that a test fails. One run in December planted 1,322 mistakes in my own tooling, and the tests caught them all. That shows that the tests notice such mistakes. It doesn't show that the design is right.

## One permission at a time

*Each automatic step rests on a piece of trust that was there first.*

| What needs less of me | Since | What had to be there first |
|---|---|---|
| Pushing fixes to my open pull requests | Permission 3 November, separate account 20 November | A written permission with limits, then an account that measures each push |
| Starting the review bot | 7 December | The comparing program, and limits per version, per pull request and per day |
| Starting builds that are ready and were approved before | 9 December | Publishing is a separate step with its own approval |
| Opening a pull request with one tap instead of two | 25 December | One card with the exact commit, title and text, and the stop button |
| Starting the next piece of work by a program | Not yet: it only watches | A test that it has to pass first |

The last row shows how to test such a step. On 23 December I wrote: "At the moment, the biggest pain point is I have to keep asking 'anything unblocked?'" An agent checked two weeks of records and found 50 pieces of work with a provable moment when they could have started. Only 24 of them, 48%, started within half an hour.

First, in a trial, the next known task is written down before the current change is merged, with the condition that will start it.

Second, a small program should start that task when the condition is true. My agents tested it on the records of those two weeks. The pass mark was set before the test: 42 of 50. It reached 34, and 29 in a stricter count.

So it doesn't start anything. In a live trial until at least 2 January, it only writes down what it *would* have started. If I had set the mark after the test, I could have set it at 34, and the program would have passed. So **watch first, act later, and set the pass mark before you look.**

## Written rules didn't hold

*When a mistake comes back, build a check instead of another rule.*

My conductor has a rulebook. On 10 November it had 2,759 words. On 23 December it had about 9,400. Five written reminders were about one thing, starting work that is ready. Only half of it started within half an hour.

An agent writes a weekly review from the logs. One of them said about the conductor: "It writes a rule and treats that as the fix."

A rule works while the agent follows it. A limit works where the action has to pass through the check. So keep rules for judgment, such as when to ask a person, and build a check for each limit.

## What still needs me

*It isn't fully automatic, and part of that is on purpose.*

From 14 to 27 December, my setup finished 1,127 writes to GitHub through the separate account. **454 of them, 40%, went out under a standing permission, without a tap.** The other 673 needed one. Some taps covered two steps, so those writes used 659 taps. In the same two weeks, 129 pull requests from my account merged.

That number looks better than it is. 208 of the 454 were pushes to my own work repository, where the notes and tools are. Without all 216 writes to it, the share was 246 of 911, or 27%. And it isn't growing: over three weeks in December, with everything counted, it fell from 49% to 38%. Writes with a tap rose from 200 to 357 a week, writes without one from 189 to 218.

From 20 November through the morning of 30 December (UTC), my phone got 1,157 requests. I approved 1,133 and refused one. The rest ran out of time or were still open. Perhaps the checks before the tap are good, or many taps decide nothing and could become permissions. The records can't tell which.

Other things are still late. Work finished at night waits for a tap in the morning. The project's review and merge have their own schedule.

Some steps stay with a person on purpose: what to build, merging, releases, anything about security, and every new permission. An agent shouldn't be able to widen its own rights.

## What CAO gives you, and what you build

*[CAO](https://github.com/awslabs/cli-agent-orchestrator) has parts for this.*

This is CAO 2.8.0, from 28 December. Task records, the backlog, its wakes and `cao act check` are off by default.

| Part | In CAO today | You build |
|---|---|---|
| A second agent that reviews | [`assign`](/docs/patterns/assign), [`handoff`](/docs/patterns/handoff) and a `reviewer` role with reading tools only. Some CLIs enforce the list, for others it is [only a prompt](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/tool-restrictions.md) | The task: what counts as a fault |
| "Done" decided by a check | [Task records](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/tasks.md): done when the named file passes the check or a person accepts, not when the worker says so | The script that runs your tests and writes the file |
| A comparing loop | [Scheduled flows](/docs/features/scheduled-flows): a script can run first, and `execute: false` skips the agent | The script, with your list |
| A list of next work | [The backlog](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/backlog.md), set up with `cao workplace init`. An item is done when its check passes, such as "this pull request is merged" | A small program that reads GitHub and passes on the facts |
| Work that starts itself | Backlog wakes. A dry run only records. When on, a hook (Claude Code) or a message (a second setting) gives the conductor the ready list, and the conductor starts the work | The decision when to leave the dry run |
| A check before publishing | [`cao act check`](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/act.md) answers allow, ask or refuse, and sends nothing | The separate account, the approval and the publishing |

`cao act check` is new in 2.8.0. Run it in your clone, with the change committed and checked out. `--branch` is the branch name on GitHub, and the two files hold the title and the text.

```bash
cao config set act.enabled true
cao act check open_pr --workplace shop --repo acme/shop --base main \
  --local-base origin/main --branch fix/login \
  --title-file title.txt --body-file body.txt
```

Without `--online`, it doesn't ask GitHub. The answer begins:

```text
Preview · acme/shop · fix/login → main
Decision: refuse · not measured: offline, base_assumed
```

It couldn't measure everything, so it refused.

Two limits matter. The decisions of `cao act` and the approvals in the backlog are advisory, as the CAO docs say: they don't stop a program that runs as your own user. That is why the key belongs in a separate account. And no single switch in CAO gives you my whole setup. The comparing program, the separate account and the phone approval are my own. They aren't in CAO or in the [published sample](https://github.com/awslabs/cli-agent-orchestrator/tree/main/examples/showcases/super-agent), which does have the written permissions, a pause switch and a mode in which an agent only proposes.

## The order I would build it in

*Two agents are enough to begin.*

1. **Take the key away.** Give publishing its own account, and approve one exact version at a time.
2. **Add a second agent** that looks for faults in what the first one made.
3. **Let a program write the test result,** with the version it tested.
4. **Write down what should be true.** Start with one line: if the checks are green, this commit has a review. Compare on a timer, and at first only report the gaps.
5. **Give one standing permission,** for a small action that you approve again and again. Set a limit.
6. **Write the next task before the current one ends.** Then let a program watch for the moment to start it, and set the pass mark before you read its log.

If you do only one thing, do the first. It gives you more control over what your agents publish. After that, read [how scheduled flows run a script before they start an agent](/docs/features/scheduled-flows): the comparing loop fits in there.

## About the author

Stan Fan (`fanhongy`) is a Solutions Architect at AWS. He works with teams on agentic
systems and developer tooling, with a particular interest in how agents accumulate and reuse
context reliably across sessions, models, and tools, without turning memory into an
unbounded transcript. He runs the setup described in this post, and the numbers come from its logs.
