# Build Queue Example

Workers run in parallel, but their builds and test suites take turns. The
worker profile puts each heavy command in the queue of
[loadcap](https://github.com/Ibrahem-al/loadcap), a free local tool.

Use this when several workers make the computer slow or run it out of memory
because they all build at once. CAO starts the workers but does not see which
commands they run.

## Is a lock enough?

If only one heavy command should ever run, you do not need loadcap. Write this
into your worker profile instead:

```bash
flock /tmp/heavy.lock npm test       # Linux
lockf -k /tmp/heavy.lock npm test    # macOS
```

loadcap helps when small jobs may run side by side and only large ones should
wait. It starts a command when enough CPU cores and memory are left over from the
jobs that already run in its queue.

## Setup

You need a CLI that CAO supports, signed in, and loadcap 0.8.0 or later on
macOS or Linux:

```bash
uv tool install git+https://github.com/Ibrahem-al/loadcap
```

Then, from the root of a clone of this repository, with `cao-server` running:

```bash
PROVIDER=claude_code
cao install examples/integrations/loadcap-build-queue/queued_developer.md --provider $PROVIDER &&
cd <your-project> &&
cao launch --agents code_supervisor --provider $PROVIDER
```

Ask for two independent changes and name the worker:

> Assign two queued_developer workers with use_worktree=true. One fixes the
> date parser, the other adds CSV export. Each runs the whole test suite before
> it reports.

`use_worktree=true` gives each worker its own checkout. See
[`worktree/`](../../basics/worktree/README.md).

## What you see

Run `loadcap status` in another terminal. It lists the running commands and the
waiting ones, each with its worktree and the reason why it waits. Shortened:

```text
running  ./suite.sh in 1cb1c991
queued   ./suite.sh in 76d722e9 [number 1 in the queue, waiting for CPU cores (12 of 18 asked for)]
```

After 90 seconds of waiting, the command gives up with exit code 75, and the
profile tells the worker to run it again. Many agent CLIs end a command after a
time, and this way the wait alone does not use that time up. The worker keeps
its place in the queue for 10 minutes.

## Set the size

loadcap knows common tools and learns from earlier runs. A command that it does
not know counts as 2 cores and 2 GB at first, so several of them may start
together. If your test suite needs more, put the size into the profile. This one
asks for 6 cores and 8 GB:

```bash
loadcap run --cpu 6 --ram 8 --max-wait 90 -- npm test
```

To run only one queued command at a time, whatever its size, use
`loadcap limits --jobs 1`.

## Limits

- **The profile asks, nothing enforces it.** A worker can forget the prefix, and
  loadcap does not count commands that were started without it.
- **One computer, one user.** Workers on other machines or in containers have
  queues of their own.
- **Waiting takes time.** CAO shows a worker as `processing` while its command
  waits. `handoff` gives up after 600 seconds by default, waiting included, so
  raise its `timeout` or use `assign`.

`loadcap run` starts a background process that listens on `127.0.0.1:7777`. It
needs no account and sends no telemetry.

## Clean up

```bash
cao profile remove queued_developer
loadcap shutdown
uv tool uninstall loadcap
```

`cao profile remove` leaves the context copy that `cao install` printed
(`Context file: ...`). Remove that file by hand. loadcap keeps its settings and
history in `~/.loadcap`.
