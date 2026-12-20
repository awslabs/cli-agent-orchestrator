# Evolution agent: safety core

The core of an evolution agent: a loop that proposes code changes, scores them,
and keeps only real improvements. This part has no agents yet. It holds the
guards that keep such a loop honest, and tests that drive real git repos,
files and subprocesses.

| Module | What it guarantees |
|--------|--------------------|
| `state.py` | Run state with a schema version, written atomically; a budget ledger with an eval-call cap, a USD cap, holds for running attempts, and billing for failed or cancelled ones |
| `worktree.py` | Each candidate gets a detached git worktree inside one base folder, removed on every exit path; the source repo's branch, `HEAD` and remotes must not change |
| `integrity.py` | SHA-256 digests of the evaluator files, taken before a candidate changes anything and checked before it is scored |
| `evaluator.py` | The evaluator runs in its own session without provider credentials, with a time limit, an optional memory limit and a strict JSON result; a hidden holdout gate accepts only a gain larger than noise |

`tests/fixture_target/` is a synthetic target. A candidate that memorises the
public answers scores 1.0 on the public evaluator but fails the hidden holdout;
a real fix passes both.

The folder name has a hyphen, so it is not a Python package: put the folder on
`sys.path` and import the modules by name (`from state import BudgetLedger`).

## What it needs

- Python 3.11 or later, and git
- Linux or macOS (the memory-limit test runs on Linux only)

## How to run it

From the repository root:

```bash
uv run pytest examples/showcases/evolution-agent/tests -q --no-cov
```

## Clean up

Nothing to clean up. The tests work in pytest's temporary folders and remove
each worktree they create.
