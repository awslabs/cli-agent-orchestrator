# Authoring `cao workflow` scripts

This guide is for anyone writing a Python script to run under
`cao workflow run <name>` (the "script tier" — a full Python program driving
one or more agent steps, as opposed to the declarative YAML tier). Scripts
live in `~/.aws/cli-agent-orchestrator/workflows/` and are run **by their
stem**: `<name>.py` there runs as `cao workflow run <name>`. There is no
`--script` flag, and a path outside that directory is rejected.

Script runs execute in one project root: the run request's `working_directory`, defaulting
to the calling terminal's directory (MCP), the current directory (CLI), or cao-server's
directory (direct REST). The same directory is fingerprinted for approval and used for agent
steps that name no directory. Resume reuses the recorded root.

It covers the `cao_workflow` shim's contract, when to reach for a script
instead of YAML, the determinism obligation resume relies on, how to declare
a recovery policy, and the resume boundary itself.

## The contract: `step`, `run_step` and `emit_output`

Your script's entire interface to the CAO server is the `cao_workflow`
package — a thin, stdlib-only client library (`urllib` transport, zero
`cli_agent_orchestrator` imports) that runs *inside your script's own
process*, not inside the server.

```python
from cao_workflow import step, emit_output

handle = step("kiro_cli", "reviewer", "review this diff", recovery="idempotent")
print(handle.output)   # handle.terminal_id, handle.status, handle.replayed also available

emit_output({"reviewed": True})
```

- **`step(provider, agent, prompt, *, recovery, step_id=None, timeout=None, **opts) -> StepHandle`**
  runs one agent step **and declares what re-running it would mean**.
  `recovery` is keyword-only with no default, so omitting it is a plain
  `TypeError` at the call site, and `cao workflow validate` reports it as the
  blocking `missing-recovery-policy` error. See "Declaring a recovery policy"
  below — the value is a claim you are making, not a protection you are
  getting.
- **`run_step(provider, agent, prompt, *, step_id=None, timeout=None, **opts) -> StepHandle`**
  is the same call **declaring no policy**, and that is the only difference
  between the two. Both run the step through the same shared substrate the
  server's own handoff path uses: they resolve your run's identity from the
  environment, post to `/terminals/run-step`, and return a `StepHandle`.
  **A `recovery=` passed to `run_step` is validated by the server but not by the
  shim** — see the recovery section for when a bad value is caught.
- **Both step calls accept two waiting options through `**opts`:** pass
  `timeout_excludes_waiting=True` to pause the completion timeout while the agent
  awaits a user answer, and `max_waiting=<seconds>` to bound the cumulative wait.
  Reaching the cap fails the step as HTTP 504 with `kind="timeout"` ("reached its
  user-wait limit"); `max_waiting` without the flag is rejected with HTTP 422.
  The client adds the cap to its socket budget. Without a cap, user waiting and
  the socket read have no time limit — but the script runner still stops the
  whole script at `WORKFLOW_SCRIPT_TIMEOUT` (8,700 s), so a step cannot wait
  longer than what is left of that budget, and a larger `max_waiting` has no
  effect there.
- **Both step calls accept `produces=[...]` through `**opts`:** the files that the
  step has to write. See "Declaring the files a step writes" below.
- **`StepHandle` has six fields:** `.step_id`, `.terminal_id`, `.output`,
  `.status`, `.replayed`, and `.waited_seconds`. **`.replayed` qualifies
  `.terminal_id`.** When it
  is `True` the server returned a stored result and ran nothing at all, and
  `.terminal_id` is the ORIGINAL id — it names a terminal that **no longer
  exists**. That flag is the only thing standing between you and reading,
  writing to, or waiting on a dead id, so check it before you touch
  `.terminal_id`. It defaults to `False`, so a `StepHandle` you construct
  yourself in a test keeps working unchanged. A replayed `.terminal_id` is
  `None` when the stored attempt failed before its terminal existed.
  `.waited_seconds` is set only when the call passed
  `timeout_excludes_waiting=True` — the seconds the step spent awaiting user
  answers; every waiting-unaware call (and its replays) has it `None`.
- **`emit_output(value)`** prints the run-level `CAO_WORKFLOW_OUTPUT:{json}`
  sentinel line the server scans once your script exits — a one-line
  convenience so you never hand-format the prefix/JSON encoding yourself.
  It is pure `print()`; no HTTP call, no state.
- **Errors are typed and never retried:** `ShimIdentityError` (identity env
  missing — nothing was attempted), `ShimTransportError` (network failure,
  wraps the underlying `urllib` error), `ShimHTTPError` (non-2xx response,
  carries `.status`/`.body`). When the response has a non-empty string
  `detail.kind`, `str(ShimHTTPError)` prints
  `run-step returned HTTP <status> (<kind>): <message>` (omitting the message
  suffix when absent); unstructured responses keep the original
  `run-step returned HTTP <status>` text. All four (`ShimError` plus these
  three subclasses) are importable from `cao_workflow` directly:
  `from cao_workflow import run_step, ShimHTTPError`.
- **`step_id` is required for concurrent fan-out.** If you call `step` or
  `run_step` from more than one thread (e.g. via `concurrent.futures`), pass an
  explicit, stable `step_id` per call. See "Fan-out and `step_id`" below —
  this is not optional ergonomics, it is a correctness requirement.
- **`reuse_terminal_id` is not supported through either surface.** The shim
  always sends identity `env_vars`, and the server unconditionally rejects
  `env_vars` + `reuse_terminal_id` together (422) — the call fails fast
  client-side with a `ShimError` instead of round-tripping an opaque 422. If
  you genuinely need terminal reuse without the identity fence, call the
  HTTP API directly. That works only when API authentication is off: with it
  on, the script's run token is refused (403) on a request that names no run.
  See "Servers with API authentication" below.

## YAML vs. script: which tier should this workflow use?

Use the **YAML tier** (`cao workflow validate`/`list`/`get`/`run` against a
declarative spec) when your workflow is a fixed sequence or simple
branch/loop expressible in the YAML grammar — it is simpler to author,
lint, and reason about, and it is the tier most of CAO's tooling assumes by
default.

Use a **script** (this guide) when your workflow's control flow needs
something YAML can't express yet: nontrivial branching logic, real
concurrent fan-out (`concurrent.futures`/`threading`), or per-iteration
Python computation over agent output. A script is a full Python program —
more power, more responsibility (see the determinism obligation next).

If you're unsure, start with YAML. Reach for a script only when you hit a
concrete limitation.

## The determinism obligation

Neither `step` nor `run_step` retries, backs off, or reconnects. A client-side
retry after an unknown-completion-state transport failure could issue the same
agent work twice, so failures are returned to your script unchanged.

This puts an obligation on **your script**: its control flow and the
prompts it sends must be deterministic across runs of the *same* script
source. If your script's behavior can vary run-to-run — a `random()` call
that isn't seeded, a prompt that embeds `datetime.now()`, branching on
wall-clock time — then on a **resume** its step calls no longer match what
the first attempt recorded, and the run fails with
`ReplayDivergenceError` rather than quietly doing different work.

That is what the linter's `nondeterminism` warning is about, and why it is
load-bearing rather than stylistic: a resume re-executes the script from the
top, so anything computed at module level is computed again. Derive step ids
and prompts from the run's inputs, not from the clock, an RNG, or `uuid4()`.

## Fan-out and `step_id`

The step key of both `step` and `run_step` defaults to a lock-guarded
sequential counter (`call-1`, `call-2`, ...) when you omit `step_id`. That
counter is **race-free** under concurrent callers — the lock guarantees no two
calls ever get the same key — but it is **not safe for fan-out**. Thread
scheduling, not the counter's correctness, decides which call claims which
`call-N`, so two runs of the same fan-out script can assign `call-1`/
`call-2` to different logical calls depending on how the OS scheduled your
threads that run.

On resume that reassignment is a correctness failure, not just a confusing
journal: the server decides each key against what was recorded under it, so a
shard arriving at another shard's key either **diverges** (the run fails with
`ReplayDivergenceError`) or, worse, **replays the wrong shard's stored
result** — a result your script has no way to tell apart from its own.

**The rule:** any time you call `step` or `run_step` from more than one thread
(`concurrent.futures.ThreadPoolExecutor`, manual `threading.Thread`), pass
an explicit, stable `step_id` per call:

```python
def _run_shard(shard):
    return step(
        "claude_code",                    # headless: kiro_cli currently hangs a step (SKILL.md R5)
        "reviewer",
        f"review {shard}",
        step_id=f"shard-{shard}",         # explicit and stable — the rule above
        # A reviewer READS the shard and returns findings inline, so re-running it has the same
        # effect as running it once. That is what makes "idempotent" an honest claim HERE — it is
        # a statement about this step, not a default. A step that filed a ticket or sent mail
        # would need "manual", and CAO would halt and ask rather than repeat it.
        recovery="idempotent",
    )

with ThreadPoolExecutor(max_workers=3) as pool:
    futures = [pool.submit(_run_shard, s) for s in ("alpha", "beta", "gamma")]
```

The linter (`cao workflow validate`) does not infer concurrency or check this
rule. It reports syntax errors, disallowed or unverifiable dynamic imports,
imports associated with nondeterminism, the three recovery-policy rules
(see above: `missing-recovery-policy`, `unverifiable-recovery-policy`,
`unenforced-recovery-policy`), `invalid-step-id`, and `duplicate-step-id`.
The duplicate check compares only literal `step_id` values in separate
`step()`/`run_step()` calls; computed ids are not compared. Supplying stable
`step_id` values for fan-out is the author's responsibility.

## Declaring a recovery policy

`recovery=` is **your claim about the step, and nothing more.** CAO has no
mechanism to prove what a step does to the outside world, and is not required
to. **A recovery policy DECLARES what re-running this step would mean; it
never grants permission.** Nothing in CAO verifies the claim, before or after
you make it — the resume gate simply acts on your word.

Read the three values as sentences *you* are asserting:

| Value | What you are asserting |
| --- | --- |
| `"idempotent"` | re-running this step has the same effect as running it once |
| `"reconcile"` | re-running it needs a reconciliation step first (**deferred** — today the gate treats it exactly like `idempotent`) |
| `"manual"` | do not decide this one without me — halt and ask |

**`"idempotent"` grants nothing and protects nothing.** It does not make a step
safe to re-run, and it does not ask CAO to make it safe. It tells the resume
gate that *you* believe the step already is safe — and wherever the gate would
otherwise stop and ask a human, it re-executes the step on your word instead.
Declare it on a step that charges a card, sends mail, files a ticket, or
appends to a ledger and CAO will do that again, exactly as instructed. If you
cannot show the step is safe to repeat, `"manual"` is the honest declaration —
it costs you one prompt on resume and nothing else.

Omitting a policy is a **fourth, distinct state**, never silently read as
`"manual"`. Use `run_step` when you mean it: an undeclared step still replays,
because replay executes nothing, but wherever the alternative would be
re-execution it halts for a human instead.

### `recovery=` on `run_step` is checked late, not never

`run_step` has no `recovery` parameter, so a `recovery=` you pass it is
swallowed by `**opts` and forwarded to the server as an ordinary body field.
The server stores it and the resume gate honours it, and the route's request
model types that field as the closed policy enum — **so an unknown value is
rejected with a `422`.** The value is validated; what `run_step` does not do is
validate it *early*.

`step()` checks the value against the closed set **before any HTTP attempt** and
raises `ShimError` on the spot. `run_step` has no such check, so a typo survives
until the request reaches the server and then fails **that step, mid-run** — after
whatever earlier steps have already run and had their effects.

```python
step("kiro_cli", "reviewer", prompt, recovery="idempotant")      # ShimError, before any HTTP
run_step("kiro_cli", "reviewer", prompt, recovery="idempotant")  # 422 from the server, mid-run
```

Neither surface has its *value* checked by the linter — `cao workflow validate`
sees the keyword, not what is in it. It flags the `run_step` form as
`unenforced-recovery-policy` (a warning) for exactly that reason. Use `step()`
to declare a policy, and `run_step` only to declare none. For the same reason,
`step(..., **opts)` with the policy hidden inside `opts` cannot be verified
statically either, and validates as `unverifiable-recovery-policy` — pass
`recovery=` explicitly if you want it seen.

## Declaring the files a step writes

An agent can answer "I wrote the plan" without writing it, and a file from an
earlier run can hide that. Declare the files, and the server checks them before
the step counts as completed:

```python
handle = step(
    "claude_code", "planner", "Write the plan to docs/plan.md",
    recovery="idempotent",
    produces=["docs/plan.md"],
)
```

The server reads the files before it creates the terminal and again after the
answer. The step completes only if no file is empty, and each one is new or its
content changed since the step began. This is the `artifact_present@1` check of
[task records](tasks.md#check-kinds), so a `touch` or the same bytes written again do
not count. A task keeps its first baseline when it is reassigned. A step takes a new
one on every attempt.

- **Paths** are relative to the step's `working_directory`. Without one, they are relative
  to the directory of the terminal in `caller_id`, if you pass it, or else to the run's
  project root. An absolute path, or a path or symlink that leads outside, is refused.
  Give 1 to 16 paths. `produces` cannot be combined with `use_worktree=True` (HTTP 422).
- **Failure** is an HTTP 502 with `kind="produces_failed"`. The message names each file
  that failed and says whether it is missing, empty, unchanged or unreadable (for example
  a folder, or more than 64 MiB). Then it quotes the agent's answer, or the last 512
  characters of a long one, because that often says why. Secrets that CAO recognizes are
  redacted. An empty answer, for example an empty turn of Codex CLI, adds no quote. If CAO
  found no answer on the agent's screen, a line that begins with `[NO RESPONSE` or
  `[PARTIAL RESPONSE` says so instead. With some providers, for example Cursor CLI, such a
  step fails before the files are checked, as an HTTP 500 with
  `kind="extraction_failed"`. The step is stored as failed. If an agent ran, a resume
  replays it only with `--decide <step_id>=skip`, and then its `.status` is `failed`. A
  path that is refused, or a file that cannot be read before the step, fails the step
  before an agent starts, and the message names the first one. If no agent ever ran for
  the step, `skip` replays nothing: with `idempotent` or `reconcile` a resume runs the
  step again, whatever you decide, and otherwise the step needs `rerun`.
- **A rerun reads the files again.** A file that an earlier attempt finished now counts
  as an old one, so the rerun fails if the agent leaves it alone or writes the same
  bytes. This happens after an attempt that wrote only some of its files, that timed
  out or had another error after it wrote them, or whose run stopped before the step was
  stored. The same rule applies to a retry under a new `step_id`. Before you rerun the step,
  make sure the previous agent has stopped writing.

  1. Find the step in `cao workflow status <run-id> --json`. Note its `terminal_id` if present.
  2. If the step's `error_kind` is `timeout` or the step is still `running` because
     `cao-server` stopped, run `cao agent status <terminal_id>`.
  3. If `cao agent status` still finds the terminal, the agent may still be writing.
     Close the terminal with `cao agent cancel --delete <terminal_id>` in a shell outside CAO.
     Inside another agent's terminal, CAO refuses the command unless that terminal's ID
     matches the step's `caller_id`. If CAO refuses, ask the user to run the command outside CAO.
  4. Once the agent has stopped writing, delete the files the previous attempt created.
     Restore the files it only edited. Alternatively, have the agent write new content
     to each file on the rerun.
- **Limits.** The check shows that a file changed while the step ran, not which agent
  changed it: give parallel steps different files. The files are read one by one,
  so background writers have to finish before the agent answers. The reads are not part of
  `timeout`. They share the 30 seconds that the client adds to its own time limit, if any.
- **A replay needs the same list.** A replayed step returns its stored result and does not
  read the files again. The order of the list does not matter. With another list a
  completed step diverges, as it does with another prompt.
- **After an upgrade, restart `cao-server`.** A server from before this option ignores it
  without an error and stores the step without a check. When you resume such a run, a
  completed step diverges although the script is the same. Prepare the files as for any
  rerun, then run `cao workflow resume <run-id> --decide <step_id>=rerun`.
- **YAML steps** have no `produces`: the spec is refused as invalid.

## Resume re-executes the script, and the server decides each step

`step()` and `run_step()` behave **identically** whether the surrounding script
is a fresh run or a resume drive. There is no `if resuming:` branch inside the
shim, and you must not write one. `cao workflow resume` re-executes the frozen
source snapshot **from the top** with a new generation token, and every step
call makes a real HTTP request; what changes is what the *server* does with
that request. Each call lands on one of three outcomes:

| Outcome | What happens |
| --- | --- |
| **replayed** | the journaled result is returned and **nothing runs**. `StepHandle.replayed` is `True`, and its `.terminal_id` names a terminal that no longer exists, or is `None` if the stored attempt failed before its terminal existed |
| **executed** | the step runs again for real |
| **halted** | the server will not decide alone: the run stops at that step and waits for a human |

A fourth outcome ends the run rather than one step: if the script changed at a
step's key, that step **diverges** and the run fails with
`ReplayDivergenceError`.

Replay is decided from the step's *execution-affecting* inputs — the provider,
the agent profile name, the prompt, the files in `produces`, and the other
fields that determine what actually runs. Change one of them at the same step
key and the step diverges rather than replaying. Only the agent profile's
**name** counts, not its contents: edit the profile and the step still replays
under its old definition.

So a resume no longer repeats completed work by default, and the old advice to
"design for repeated steps" is now a fallback rather than the rule. What you
still owe: determinism (above), a truthful `recovery=` on anything with an
external effect, and a `replayed` check before you touch `terminal_id`.
`CAO_WORKFLOW_RESUME=1` is present in the resumed subprocess environment for
code that must distinguish the drive, but the `cao_workflow` shim itself does
not branch on it.

### Resolving a halt

A step halts when its outcome is genuinely unknown or unverifiable: it was
dispatched and never settled and no declared policy permits re-execution; its
stored result is unreadable; its recorded provenance cannot be verified under
the current scheme; or its author declared `recovery="manual"` and asked to see
it.

Inside your script a halt arrives as a `ShimHTTPError` with `.status == 409`,
whose `.body` names `kind: "decision_required"`, the `step_id`, and which
condition fired; `str(exc)` now shows `(decision_required)` and the message too.
Resolve it by naming a decision per halted step and resuming again:

```bash
cao workflow resume <run-id> --decide <step_id>=rerun   # re-execute that step
cao workflow resume <run-id> --decide <step_id>=skip    # accept its stored result
```

`--decide` is repeatable, one per halted step. Over MCP, `workflow_resume`
takes the same thing as a `decisions` map, `{step_id: "rerun"|"skip"}`.

**A decision authorises exactly ONE attempt.** If that attempt crashes before
it settles, the next resume asks again rather than re-executing on the old
consent. **Consent does not persist across resumes** — one `rerun` is never
standing authorisation for a later one, and must never be presented to a user
as though it were.

A divergence arrives the same way, as a `409` with `kind: "diverged"`, and
`str(exc)` shows `(diverged)` too, but it has a different remedy: look at what
changed in the script at that step key. There is no decision to make, with one
exception: a step with `produces` that an older server stored needs
`--decide <step_id>=rerun` (see
[Declaring the files a step writes](#declaring-the-files-a-step-writes)).

**Do not let a blanket `except ShimError` swallow either one.**
`ShimHTTPError` is a `ShimError`, so a catch-all written for per-unit timeout
tolerance also absorbs a `409` — and the run then finishes with a sentinel
standing in for a result a human was supposed to decide on. Re-raise when
`.status == 409`:

```python
try:
    handle = step("kiro_cli", "reviewer", prompt, recovery="idempotent")
except ShimHTTPError as exc:
    if exc.status == 409:
        raise                      # a halt or a divergence — never absorb it
    return f"ERROR: {exc}"
except ShimError as exc:
    return f"ERROR: {exc}"         # timeout/transport — degrade to a survivor
```

## Stopping for a person with `gate()`

`gate(name, *, summary=None, artifacts=None)` stops a run until a person approves:

```python
from cao_workflow import gate, step

plan = step("claude_code", "developer", "write plan.md", step_id="plan", recovery="idempotent")
gate("plan-approved", summary="plan is ready", artifacts=["plan.md"])
step("claude_code", "developer", "apply plan.md", step_id="apply", recovery="manual")
```

At a gate that nobody has approved, the script exits and the run's state becomes
`awaiting_approval`. That is neither `completed` nor `failed`, and `cao workflow run`
exits 0. No process waits, so the run survives a restart of `cao-server`, and the retention
sweep leaves it alone.

There is no command or route for the approval yet. It is a Python call on the machine of the
server:

1. If the server runs with `CAO_HOME_DIR` set, set it to the same value in your shell.
2. Start the Python that CAO is installed in. After `uv tool install`, this starts it:

   ```bash
   "$(uv tool dir)/cli-agent-orchestrator/bin/python"
   ```

   If CAO is installed in a virtual environment, start the `python` of that environment.
3. Look at the last gate that the run stopped at:

   ```python
   from cli_agent_orchestrator.services import gate_store

   gate_store.get_gates("my-run")[-1]  # its name, summary and artifacts
   ```

4. Approve it by its name:

   ```python
   gate_store.approve("my-run", "plan-approved")  # True if the gate is approved now
   ```

   `approve()` returns `False` if the run does not wait at that gate. For a gate that was approved
   earlier it returns `True`, even if the run was cancelled since.
5. Leave Python and run `cao workflow resume my-run`. The script starts from the top, finished
   steps are replayed, and the approved `gate()` returns.

A resume without the approval stops at the same gate again. `cao workflow cancel my-run` ends the
wait instead.

- **Other code before the gate runs again.** Only `step()` and `run_step()` calls are replayed.
- **Give each gate its own name**, with the characters that a `step_id` allows. The approval is
  for the name, so passing the same name twice in one script raises an error.
- **Call it from the script's main thread and process, and do not catch `SystemExit`.** `gate()`
  prints a line to stdout and exits with code 75. The server does not refuse later steps, so a bare
  `except` around it runs past the gate. If the line and the exit code do not agree at the end, the
  run is `failed`. If a script runs past a gate and its line is also lost, the server
  cannot notice it.
- **Do not print a line that starts with `CAO_WORKFLOW_GATE:::`,** for example in the output of an
  agent. The server takes it for a gate that the script ran past, so the run is `failed`.
- **A misused `gate()` raises `RuntimeError`, not `ShimError`,** so the `except ShimError` around a
  fan-out unit does not skip it.
- **Once the run waits, the server refuses steps** from processes that the script left running.
- **Do not change the run's agent profiles or memory setting while it waits.** If approval
  enforcement is on, the next agent step after the resume is refused with `plan_inputs_changed`.
- `approved_by` is the local account that made the call. It is a note, not a checked identity.

## Servers with API authentication

When the server has API authentication on (see
[Configuration](configuration.md#auth-auth--env-var-only)), every call to
`/terminals/run-step` needs a credential. Your script does not get the
operator's token. The server gives each script run its own **run token**
instead, in the environment variable `CAO_WORKFLOW_RUN_TOKEN`.

With `step` and `run_step` there is nothing to do: the shim reads the variable
and sends the token. A script that calls the HTTP API directly must send it
itself, as `Authorization: Bearer <token>`, when the variable is set
([`loop_raw_http_example.py`](examples/loop_raw_http_example.py) shows how).
When authentication is off, which is the default, the variable is not set and
no header is needed.

What the run token allows:

- It works on `POST /terminals/run-step` only. Every other route that needs a
  credential answers it with `401`, so a script cannot use it to read state or
  to approve a plan.
- It works for its own run and generation only. A request that names another
  run, or no run, is refused with `403`.
- It stops working when the script exits or reaches its time limit, when the
  run is cancelled and when the run is resumed (the resumed script gets a new
  one). On a timeout it stops before the script is signalled. It also stops working
  if the server restarts. A call with a token that is no longer valid gets
  `401`; `cao workflow resume` starts the run again with a new token. A call
  the server had already accepted when the token stopped working still runs.
- It cannot change who the step runs as. `caller_id` may only repeat the
  terminal that started the run, `caller_ceiling` is refused when a terminal
  started the run, and the fields a handoff uses (`orchestration_type`,
  `delegation_message`, `claim_id`, `job_id`) are refused, all with `403`.

The token is a credential. Do not print it, write it to a file or pass it to an
agent in a prompt. Processes your script starts inherit its environment, so they
can read the token for as long as the script runs. CAO redacts a run token from
the error output it stores and returns for a failed run, but do not rely on
that: it does not cover your own files or an agent's transcript.

What the run token does not do: it is not a sandbox. It limits what the server
gives a script, not what a script can take. A script runs as the same OS user as
`cao-server`, so it can still read the server's own environment, including
`CAO_AUTH_LOCAL_TOKEN` when that is set (from `/proc/<pid>/environ` on Linux, or
with `ps` on macOS), and it can write CAO's files directly. Treat a script you
approve as code that runs with your rights.

## The `reuse_terminal_id` 422 trap

If you pass `reuse_terminal_id` through `run_step(..., reuse_terminal_id=...)`,
you'll get a `ShimError` immediately, before any network call:

```
ShimError: reuse_terminal_id is not supported by run_step() — the shim
always sends env_vars (RUN_ID/GENERATION/STEP_ID), and the server rejects
env_vars + reuse_terminal_id together (422). Omit reuse_terminal_id, or
call the HTTP API directly if you need to reuse a terminal without the
identity fence.
```

The restriction is identical on `step()`, and the message names whichever
function you actually called.

This isn't a shim bug or an arbitrary restriction: both surfaces **always**
populate the identity `env_vars` fence (`CAO_WORKFLOW_RUN_ID`/
`GENERATION`/`STEP_ID`), and the server's own request validator
unconditionally rejects any request carrying both `env_vars` and
`reuse_terminal_id` — the combination can never legitimately round-trip.
Passing it through `**opts` would always produce an opaque 422; the shim
fails fast instead so the mutual exclusivity is visible immediately. If you
need terminal reuse without the identity fence, that's a case for calling
`/terminals/run-step` directly over HTTP, outside the shim.

That direct call works only when API authentication is off. With it on, the
only credential a script has is its run token, and the server refuses a
run-token request that names no run with `403` (see
[Servers with API authentication](#servers-with-api-authentication)). So with
authentication on, a script cannot reuse a terminal with its run token.

## Examples

Each example under [`docs/examples/`](examples/) demonstrates one of these
patterns end-to-end, with a matching e2e test proving it runs:

- [`loop_example.py`](examples/loop_example.py) — sequential loop, default
  `step_id` counter.
- [`conditional_example.py`](examples/conditional_example.py) — branching
  control flow, explicit `step_id` per branch.
- [`fanout_example.py`](examples/fanout_example.py) — concurrent fan-out via
  `ThreadPoolExecutor`, explicit `step_id` per shard (the fan-out rule
  above, applied).
- [`loop_raw_http_example.py`](examples/loop_raw_http_example.py) — the
  SAME loop shape with **no** `cao_workflow` import at all, using raw
  `urllib` directly against the identity env vars `cao workflow run`
  injects. Proves the shim is a convenience, not a requirement — a script
  is free to skip it entirely and talk to `/terminals/run-step` on its own.
