# Worktree Example

Two workers change the same repository at the same time, each in its own Git
worktree. This is what `assign(..., use_worktree=true)` does.

## Files

- [`run.py`](run.py): runs the whole flow in a temporary repository and checks
  each step. It needs no provider login.
- [`worktree_lead.md`](worktree_lead.md): a supervisor that assigns workers with
  `use_worktree=true`.
- [`worktree_worker.md`](worktree_worker.md): a worker that commits its work and
  reports its terminal ID, worktree, branch and commit.

## Run it

You need `git` 2.22 or later, `tmux`, `uv` and a clone of this repository. Run
both commands from the root of the clone.

Use a separate CAO home and port, so your normal CAO setup is not touched. Set
them in **both** terminals:

```bash
export CAO_HOME_DIR=/tmp/cao-worktree-example CAO_API_PORT=9899
```

In the first, start the server. The `PATH` entry is for
[`mock_cli`](../../../docs/mock-cli-provider.md), the test provider:

```bash
PATH="$PWD/test/providers/fixtures/bin:$PATH" uv run cao-server
```

In the second, run the example:

```bash
uv run python examples/basics/worktree/run.py
```

It ends with `All checks passed.`, or exits 1 at the first check that fails. It
removes its session and temporary repository either way. To clean up the rest,
stop the server and delete `/tmp/cao-worktree-example`.

`mock_cli` only echoes its input, so the script stands in for the agents. It
runs `cao agent assign --use-worktree`, the CLI form of the `assign` tool, as the
lead. It then commits and reports as each worker.

## What it shows

1. Each worker gets a checkout in `.cao/worktrees/<terminal-id>` on a new branch,
   `cao/<terminal-id>`.
2. Workers do not see each other's files, and the main checkout stays unchanged.
3. A worker's commit reaches the main branch only when you merge it.
4. Deleting a worker removes its worktree. Its branch is deleted only if it has
   no unmerged commits.
5. Outside a Git repository, `assign` fails and creates no worker. The CLI and
   the MCP tool show only `400 Client Error`; the reason, `... is not inside a git
   repository`, is in the API response.

## Before you use it

- **Workers start from the last commit.** They do not get your uncommitted
  changes, so commit what they need first.
- **Uncommitted work is lost.** Deleting a worker discards every modified or
  untracked file in its worktree.
- **CAO does not integrate the work.** It never merges, cherry-picks, pushes or
  opens a pull request.
- **Kept branches are yours to delete.** After you merge or drop one, run
  `git branch -d cao/<terminal-id>` (`-D` if you did not merge it).

## With real agents

This uses your normal CAO setup, so run it in terminals without the two variables
above, with `cao-server` running. Set `PROVIDER` to a
CLI that you are logged in to, and start in the root of the clone:

```bash
PROVIDER=claude_code
cao install examples/basics/worktree/worktree_lead.md --provider $PROVIDER &&
cao install examples/basics/worktree/worktree_worker.md --provider $PROVIDER &&
cd <your-project> &&
cao launch --agents worktree_lead --provider $PROVIDER
```

Then ask for two independent changes, for example:

> Use one worker to add a CONTRIBUTING.md and another to add an .editorconfig.

The lead reports each worker's branch and commit. Merge what you want, then tell
the lead to delete the workers.

## Tests

```bash
uv run pytest --no-cov test/examples/test_worktree_example.py
```

They run `run.py` against a real `cao-server` and tmux with `mock_cli`, so they
need no login.
