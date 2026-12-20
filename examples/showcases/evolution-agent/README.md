# Evolution agent: safety core

The core of an evolution agent: a loop that proposes code changes, scores them,
and keeps only real improvements. This part has no agents yet. It holds the
guards that keep such a loop honest, and tests that drive real git repos,
files and subprocesses.

| Module | What it guarantees |
|--------|--------------------|
| `state.py` | Run state with a schema version and exactly its fields, written atomically; a budget ledger in exact decimal USD (at most 12 decimal places) with an eval-call cap, a USD cap, holds for running attempts, and billing for failed, cancelled or misreported ones |
| `worktree.py` | Each candidate gets a detached, locked git worktree inside one base folder. The manager makes and removes it only while that folder is still the one it opened, and it never deletes a folder that took a checkout's place. Git runs with a time limit, without hooks or filter drivers, and with only `PATH`, `HOME`, `LANG` and `LC_ALL` from your environment, so each checkout holds its files as git stores them |
| `integrity.py` | SHA-256 digests of the evaluator files, taken from a trusted tree such as the source repo and checked in each candidate's checkout, without following any symlink |
| `evaluator.py` | The evaluator runs in its own session without the listed credential variables, with a time limit, an output cap, an optional memory limit and a strict JSON result. A hidden holdout gate accepts a candidate only if every run passed and the gain is larger than noise |
| `strict_json.py` | Strict JSON for the state file and evaluator results: no repeated keys, no NaN or infinities |

`tests/fixture_target/` is a synthetic target. Its judges send only the inputs,
through a pipe, to the candidate's code, which runs in a child process and
returns answers. The judges compute the verdict themselves, so candidate code
cannot print it. Whether candidate code can read the judge files, and so the
expected answers, depends on your isolation: run as your user, it can (see
Limits). A candidate that memorises the public answers scores 1.0 on the public
evaluator but fails the hidden holdout. A real fix passes both. A candidate
that prints its own verdict scores 0.

The folder name has a hyphen, so it is not a Python package: put the folder on
`sys.path` and import the modules by name (`from state import BudgetLedger`).

## What it needs

- Python 3.11 or later, Git 2.36 or later (for `git worktree list --porcelain -z`), and [uv](https://docs.astral.sh/uv/) (set up as in [DEVELOPMENT.md](../../../DEVELOPMENT.md))
- Linux or macOS (the memory-limit test runs on Linux only)

## How to run it

From the repository root:

```bash
uv run pytest examples/showcases/evolution-agent/tests -q --no-cov
```

A passing run ends with `N passed` and no failures or errors. Among the tests:

- the overfit candidate scores 1.0 on the public evaluator, and the holdout gate rejects it
- a candidate that prints a verdict of its own and exits scores 0
- a folder that takes a candidate's place is left in place, not deleted

## What the caller must do

- Take an `EvaluatorManifest` from the source repo before any candidate runs, and
  call `verify(checkout)` right before each run that scores a candidate.
- Use `WorktreeManager` in a `with` block, or call `close()` once every candidate
  is removed. The manager holds its base folder open until then.
- Write each evaluator as the fixture judges are written: the verdict comes from
  the evaluator's own process, never from candidate code.
- Give candidate code no storage that outlives a run. It sees the holdout inputs
  while it is judged, and could fit later answers to them.
- Treat a `WorktreeError` from `candidate()` as a failed candidate. The check of
  the source repo's branch, `HEAD` and remotes reports a change. It does not undo
  it: refs and config are shared with every candidate.

## Limits

- This is not a sandbox. Candidate code runs as your user, so it can read your
  files, the hidden holdout's answers included, and signal your processes. For
  real isolation, run candidates as another user or in a container.
- The evaluator's environment drops the listed credential variables only. Other
  secrets in the environment or in files stay readable.
- Candidates share the source repo's `.git` folder, and a candidate can add hooks
  or config there. The manager's git commands run no hooks, fsmonitor, pager, ssh
  command or filter driver, and get only `PATH`, `HOME`, `LANG` and `LC_ALL` from
  your environment. Git commands that you run in that repo yourself run all of it,
  with your whole environment.
- Filter drivers of your own, such as Git LFS, do not run in candidate checkouts
  either. Such files stay as git stores them, for example as LFS pointer files.

## Clean up

Nothing to clean up. The tests work in pytest's temporary folders.
